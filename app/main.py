"""Main FastAPI application."""

import asyncio
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request, HTTPException, status
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from urllib.parse import urlparse

from .providers import PROVIDERS, DEDICATED_FOLDER, DEFAULT_INTERVAL_MIN
from .rclone_ops import (
    version as rclone_version,
    lsd, ensure_dirs, section_present, invalidate_section_cache,
    DATA_DIR, SYNC_DIR,
    authorize_start, authorize_finish, authorize_cancel, authorize_remove,
    get_authorize_session,
    preview, mkdir_remote, remote_is_empty,
    bisync_first_run, bisync_was_interrupted, backup_dir_for, _redact,
)
from .callback_proxy import start_callback_proxy
from .scheduler import scheduler, SETTINGS_PATH
from .i18n import LANGS, get_lang, t


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown (replaces deprecated @app.on_event handlers)."""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ensure_dirs()  # fail fast if /data or /sync are not writable
    start_callback_proxy()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(lifespan=lifespan)
log = logging.getLogger("gdrv-sync")


@app.middleware("http")
async def same_origin_guard(request: Request, call_next):
    """Reject cross-origin state-changing requests (CSRF hardening).

    The UI has no auth, so a malicious site the user visits could otherwise
    POST to localhost.  Browsers always send Origin (or at least Referer) on
    cross-origin POSTs; non-browser clients (curl, tests) send neither and are
    allowed.  Safe methods pass through untouched.
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin:
            host = request.headers.get("host", "")
            if urlparse(origin).netloc != host:
                return JSONResponse({"ok": False, "error": "cross_origin_blocked"},
                                    status_code=403)
    return await call_next(request)

# Templates path relative to this module file (works in-container /app/app and
# locally when running from the repo root).
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Cached rclone version (computed once at startup; avoids a subprocess on every
# /healthz and page render) (M5).
_RCLONE_VERSION_CACHE: Optional[str] = None

# Serializes load-modify-save of settings.json between concurrent requests
# (e.g. /api/settings racing /api/use-dedicated, which awaits rclone in between).
_settings_lock = threading.Lock()


def load_settings() -> Dict[str, Any]:
    """Load /data/settings.json (honors DATA_DIR via SETTINGS_PATH)."""
    if not SETTINGS_PATH.exists():
        return scheduler.get_settings()
    try:
        with open(SETTINGS_PATH) as f:
            return json.load(f)
    except Exception:
        return scheduler.get_settings()


def save_settings_atomic(settings: Dict[str, Any]) -> None:
    """Atomically write settings.json (tmp + rename) and refresh scheduler cache."""
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = SETTINGS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.replace(tmp_path, SETTINGS_PATH)
    # Signal scheduler to reload on next tick (mtime will differ).
    scheduler._reload_settings_if_changed()


def validate_provider(provider: Optional[str], lang: str = "pt") -> str:
    """Validate provider against the 3 allowed values; raise 400 otherwise."""
    if provider not in PROVIDERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_invalid_provider", lang).format(
                provider=provider, allowed=", ".join(PROVIDERS)),
        )
    return provider


def normalize_remote(provider: str, remote: Optional[str], lang: str = "pt") -> str:
    """Normalize a remote value: empty -> provider root; must start with f'{provider}:'.

    Returns the normalized value, or raises HTTPException(400) for unsafe values
    (H2: colon-less or absolute-path-looking remotes would be treated as local
    paths by rclone).
    """
    if remote is None:
        remote = ""
    remote = remote.strip()
    if remote == "":
        return f"{provider}:"
    prefix = f"{provider}:"
    if remote.startswith(prefix):
        return remote
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=t("api_invalid_remote", lang).format(provider=provider, remote=remote),
    )


def parse_interval(value: Any, lang: str = "pt") -> int:
    """Parse interval_min; raise HTTPException(400) on non-int (L2)."""
    try:
        iv = int(value)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_interval_not_int", lang).format(value=value),
        )
    if iv < DEFAULT_INTERVAL_MIN:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_interval_too_low", lang).format(value=iv),
        )
    return iv


def parse_local_sub(value: Any, provider: str, lang: str = "pt") -> str:
    """Validate a configurable per-provider local folder name (hub/independent).

    Safe ASCII names only: no '/', no '..', cannot start with '.', max 64 chars.
    Default = the provider's fixed subfolder (independent per provider).
    """
    if value is None or str(value).strip() == "":
        return PROVIDERS[provider]["local_sub"]
    name = str(value)
    if name != name.strip() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _\-]{0,63}", name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_invalid_local_sub", lang),
        )
    return name

def parse_direction(value: Any, lang: str = "pt") -> str:
    """Allow-list direction (L2).

    Missing/empty defaults to "upload" (non-destructive) to match the UI and
    the scheduler default. Never default to bisync: it propagates deletions on
    BOTH sides, so an API caller that omits the field would silently create a
    destructive task.
    """
    d = str(value or "upload")
    if d not in ("upload", "download", "bisync"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_invalid_direction", lang).format(value=d),
        )
    return d


async def read_json_body(request: Request, lang: str = "pt") -> Dict[str, Any]:
    """Parse the request body as a JSON object; 400 (not 500) on bad input."""
    try:
        data = await request.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("api_invalid_json", lang),
        )
    return data


def get_rclone_version() -> Optional[str]:
    """Cached rclone version (computed once at startup)."""
    global _RCLONE_VERSION_CACHE
    if _RCLONE_VERSION_CACHE is None:
        _RCLONE_VERSION_CACHE = rclone_version()
    return _RCLONE_VERSION_CACHE


def sanitize_rclone_output(text: str, max_lines: int = 10) -> str:
    """Redact token-bearing content from rclone output before surfacing to
    browser (M12). Delegates to rclone_ops._redact — ONE central redaction
    implementation, covering 'token =' lines, raw JSON blobs
    (access_token/refresh_token/expiry) and everything from a '[provider]'
    header onward; returns at most max_lines lines.
    """
    return "\n".join(_redact(text.splitlines())[:max_lines])


def _template_ctx(request: Request, extra: Dict[str, Any]) -> Dict[str, Any]:
    """Common template context for every HTML page: language + translate
    helper + the i18n dictionary and provider metadata (embedded for the JS
    side).  Injected here so templates never hardcode the provider list."""
    lang = get_lang(request)
    return {
        "request": request,
        "lang": lang,
        "t": lambda k: t(k, lang),
        "i18n": {"pt": LANGS["pt"], "en": LANGS["en"], "lang": lang},
        "provider_ids": list(PROVIDERS),
        "provider_subs": {p: PROVIDERS[p]["local_sub"] for p in PROVIDERS},
        **extra,
    }


def health_snapshot():
    """(ok, rclone_version, providers_state, error) shared by /healthz and pages.

    Degraded when the rclone binary is missing OR any enabled provider has
    3+ consecutive failures.
    """
    rclone_ver = get_rclone_version()
    providers_state = scheduler.get_state()
    if rclone_ver is None:
        return False, None, providers_state, "rclone binary not found"
    settings = load_settings()
    for provider, prov_settings in settings.get("providers", {}).items():
        if provider not in PROVIDERS:
            continue
        if prov_settings.get("enabled", False) and \
                providers_state.get(provider, {}).get("consecutive_failures", 0) >= 3:
            return False, rclone_ver, providers_state, f"{provider} has 3+ consecutive failures"
    return True, rclone_ver, providers_state, None


# --------------------------------------------------------------------------- HTML pages

@app.get("/", response_class=HTMLResponse)
async def settings_page(request: Request):
    settings = load_settings()
    healthz_ok, rclone_ver, providers_state, _ = health_snapshot()
    return templates.TemplateResponse(request, "settings.html", _template_ctx(request, {
        "providers": PROVIDERS,
        "settings": settings,
        "state": providers_state,
        "rclone_version": rclone_ver,
        "healthz_ok": healthz_ok,
    }))


@app.get("/connect", response_class=HTMLResponse)
async def connect_page(request: Request):
    settings = load_settings()
    healthz_ok, rclone_ver, providers_state, _ = health_snapshot()
    return templates.TemplateResponse(request, "connect.html", _template_ctx(request, {
        "providers": PROVIDERS,
        "settings": settings,
        "state": providers_state,
        "rclone_version": rclone_ver,
        "healthz_ok": healthz_ok,
    }))


@app.get("/status", response_class=HTMLResponse)
async def status_page(request: Request):
    history = scheduler.get_history()
    healthz_ok, rclone_ver, providers_state, _ = health_snapshot()
    return templates.TemplateResponse(request, "status.html", _template_ctx(request, {
        "providers": PROVIDERS,
        "history": history,
        "state": providers_state,
        "rclone_version": rclone_ver,
        "healthz_ok": healthz_ok,
    }))


@app.get("/browse", response_class=HTMLResponse)
async def browse_page(request: Request, provider: str = "", path: str = ""):
    """Browse picker page (rendered via Jinja2, not generated in Python)."""
    validate_provider(provider, get_lang(request))
    connected = section_present(provider)
    folders = []
    error = None
    if connected:
        # lsd hits the provider API (1-3s+); run it off the event loop,
        # otherwise every popup navigation freezes ALL pages/tabs.
        rc, dirs, err = await asyncio.to_thread(lsd, provider, path)
        if rc != 0:
            error = err
        else:
            folders = dirs
    healthz_ok, rclone_ver, _, _ = health_snapshot()
    return templates.TemplateResponse(request, "browse.html", _template_ctx(request, {
        "provider": provider,
        "path": path,
        "connected": connected,
        "folders": folders,
        "error": error,
        "rclone_version": rclone_ver,
        "healthz_ok": healthz_ok,
    }))


# --------------------------------------------------------------------------- /healthz

@app.get("/healthz")
async def healthz():
    """Liveness + aggregated per-provider state (PLANO §8 shape).

    Returns 503 when:
      - rclone binary is missing/invalid, OR
      - consecutive_failures >= 3 in any provider with enabled=true.
    """
    ok, rclone_ver, providers_state, error = health_snapshot()
    body: Dict[str, Any] = {"ok": ok, "providers": providers_state}
    if rclone_ver is not None:
        body["rclone"] = rclone_ver
    if error:
        body["error"] = error
    return JSONResponse(
        body,
        status_code=status.HTTP_200_OK if ok else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


# --------------------------------------------------------------------------- API

@app.post("/api/settings")
async def api_save_settings(request: Request):
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)

    enabled = bool(data.get("enabled", False))
    direction = parse_direction(data.get("direction"), lang)
    interval_min = parse_interval(data.get("interval_min", 5), lang)
    remote = normalize_remote(provider, data.get("remote"), lang)

    mirror = bool(data.get("mirror", False))
    confirm_mirror = bool(data.get("confirm_mirror", False))

    # Mirror guard: mirror=true requires confirm_mirror=true.
    if mirror and not confirm_mirror:
        return JSONResponse(
            {"ok": False, "error": "confirm_required",
             "detail": t("api_confirm_required", get_lang(request))},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # Mirror is not allowed for bisync (bidirectional already; mirror adds risk).
    if mirror and direction == "bisync":
        return JSONResponse(
            {"ok": False, "error": "mirror_not_allowed_for_bisync",
             "detail": t("api_mirror_not_allowed_bisync", get_lang(request))},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # Mirror + upload to the provider ROOT is rejected outright: the backup-dir
    # would necessarily overlap the destination (whole drive), and a root mirror
    # would make the entire cloud the sync target.
    if mirror and direction == "upload" and remote == f"{provider}:":
        return JSONResponse(
            {"ok": False, "error": "mirror_root_not_allowed",
             "detail": t("api_mirror_root_not_allowed", get_lang(request))},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    config = {
        "enabled": enabled,
        "direction": direction,
        "interval_min": interval_min,
        "remote": remote,
        "local_sub": parse_local_sub(data.get("local_sub"), provider, lang),
        "mirror": mirror,
    }

    # Reject enabled=true when the provider remote is not authenticated.
    if enabled and not section_present(provider):
        return JSONResponse(
            {"ok": False,
             "error": t("api_not_authenticated", lang).format(provider=provider)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    with _settings_lock:
        # Re-read inside the lock: another request may have saved meanwhile.
        settings = load_settings()
        if "providers" not in settings:
            settings["providers"] = {}
        settings["providers"][provider] = config
        save_settings_atomic(settings)
    return {"ok": True}


@app.post("/api/preview")
async def api_preview(request: Request):
    """Dry-run preview: builds the EXACT effective command + --dry-run, runs it
    via rclone (120s timeout), returns counts + tail lines. Never mutates."""
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)
    # Fall back to the SAVED settings for any field the caller omits — never
    # silently preview "upload from provider root" (footgun: targets whole drive).
    saved = scheduler.get_settings().get("providers", {}).get(provider, {})
    direction = parse_direction(data.get("direction") or saved.get("direction", "upload"), lang)
    remote_input = data.get("remote")
    if remote_input is None or remote_input == "":
        remote_input = saved.get("remote", "")
    remote = normalize_remote(provider, remote_input, lang)
    mirror = bool(data.get("mirror", saved.get("mirror", False)))
    # local_sub: the preview must reflect the field as typed in the UI (unsaved
    # edits included). An explicit "" means the provider default, exactly like
    # POST /api/settings (parse_local_sub); an absent key falls back to saved.
    local_sub = parse_local_sub(
        data.get("local_sub") if data.get("local_sub") is not None else saved.get("local_sub"),
        provider, lang)
    local_path = str(Path(SYNC_DIR) / local_sub)

    # Mirror validity must match api_save_settings, so the preview never shows a
    # command the real save would reject (and avoids a 500 from preview()).
    if mirror and direction == "bisync":
        return JSONResponse(
            {"ok": False, "error": "mirror_not_allowed_for_bisync"},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if mirror and direction == "upload" and remote == f"{provider}:":
        return JSONResponse(
            {"ok": False, "error": "mirror_root_not_allowed"},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # Backup-dir must NOT overlap the destination (rclone rejects it) — the
    # exact same helper is used by the scheduler for real runs.
    backup_dir = backup_dir_for(provider, direction) if mirror else None

    first_run = False
    if direction == "bisync":
        # Must match the scheduler: --resync runs on first-run OR after an
        # interrupted (killed) bisync, else the preview under-reports.
        first_run = bisync_first_run(provider) or bisync_was_interrupted(provider)

    # rclone writes its dry-run INFO lines directly into this log file.
    log_path = None
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
        log_path = str(DATA_DIR / "logs" / f"preview-{provider}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log")
    except Exception:
        pass

    def _run():
        return preview(direction, local_path, remote, provider,
                       mirror=mirror, backup_dir=backup_dir,
                       first_run=first_run,
                       log_file=log_path or "/tmp/preview.log")

    result = await asyncio.to_thread(_run)

    resp = {"ok": result["ok"], "rc": result["rc"],
            "transfers": result["transfers"], "deletions": result["deletions"],
            "lines": result["lines"], "cmd": result["cmd"]}
    return resp


@app.post("/api/use-dedicated")
async def api_use_dedicated(request: Request):
    """Create the dedicated cloud folder and adopt it as the task's remote.

    Advisor-approved conservative rule: only acts when the task's remote is
    still empty/root AND the task is NOT enabled (never retargets a live task,
    never runs silently on reconnect). mkdir is idempotent; if the folder
    already existed we warn (it may contain real data — review before
    enabling bisync/mirror).
    """
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)

    settings = load_settings()
    saved = settings.get("providers", {}).get(provider, {})
    remote = (saved.get("remote") or "").strip()
    if remote not in ("", f"{provider}:"):
        return JSONResponse(
            {"ok": False, "error": "remote_already_set",
             "detail": t("api_ded_remote_set", lang).format(remote=remote)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if saved.get("enabled"):
        return JSONResponse(
            {"ok": False, "error": "task_enabled",
             "detail": t("api_ded_task_enabled", lang)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not section_present(provider):
        return JSONResponse(
            {"ok": False, "error": "not_connected",
             "detail": t("api_ded_not_connected", lang)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    existed = await asyncio.to_thread(remote_is_empty, provider, DEDICATED_FOLDER)
    rc, err = await asyncio.to_thread(mkdir_remote, provider, DEDICATED_FOLDER)
    if rc != 0:
        return JSONResponse(
            {"ok": False, "error": "mkdir_failed",
             "detail": err or t("api_ded_mkdir_failed", lang)},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    with _settings_lock:
        # Fresh snapshot inside the lock: do not clobber a concurrent save, and
        # re-check the guards in case the task changed during the rclone calls.
        settings = load_settings()
        fresh = settings.get("providers", {}).get(provider, {})
        fresh_remote = (fresh.get("remote") or "").strip()
        if fresh.get("enabled"):
            return JSONResponse(
                {"ok": False, "error": "settings_changed",
                 "detail": t("api_ded_task_enabled", lang)},
                status_code=status.HTTP_409_CONFLICT,
            )
        if fresh_remote not in ("", f"{provider}:"):
            return JSONResponse(
                {"ok": False, "error": "settings_changed",
                 "detail": t("api_ded_remote_set", lang).format(remote=fresh_remote)},
                status_code=status.HTTP_409_CONFLICT,
            )
        saved_dir = settings.setdefault("providers", {}).setdefault(provider, {})
        saved_dir["remote"] = f"{provider}:{DEDICATED_FOLDER}"
        save_settings_atomic(settings)
    invalidate_section_cache()  # cheap consistency; remote display refresh

    warning = None
    if existed[0] is False:
        warning = t("api_ded_exists", lang).format(dedicated=DEDICATED_FOLDER)
    elif existed[0] is None and existed[1] not in ("missing",):
        warning = t("api_ded_unchecked", lang).format(dedicated=DEDICATED_FOLDER)

    return {"ok": True,
            "remote": f"{provider}:{DEDICATED_FOLDER}",
            # True only when the folder did not exist before (mkdir created it).
            "created_new": existed[0] is None and existed[1] == "missing",
            "warning": warning}


@app.get("/api/settings")
async def api_get_settings():
    return load_settings()


@app.post("/api/connect/start")
async def connect_start(request: Request):
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)

    # Optional client_id/client_secret (bring-your-own OAuth app credentials).
    # If one is given without the other -> 400.  Never log them.
    client_id = data.get("client_id")
    client_secret = data.get("client_secret")
    has_cid = client_id is not None and str(client_id).strip() != ""
    has_csec = client_secret is not None and str(client_secret).strip() != ""
    if has_cid != has_csec:
        return JSONResponse(
            {"ok": False, "error": "both_required",
             "detail": t("api_both_required", lang)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # rclone authorize listens ONLY on 53682 (no --port flag); keep constant.
    port = 53682
    sess = authorize_start(provider, port,
                           client_id=(str(client_id).strip() if has_cid else None),
                           client_secret=(str(client_secret).strip() if has_csec else None))
    # Run the blocking wait in a threadpool so the event loop isn't blocked up to 60s (M11).
    await asyncio.to_thread(sess.wait_for_url, 60)

    if sess.auth_url:
        return {"auth_url": sess.auth_url, "status": "waiting"}
    return JSONResponse(
        {"error": t("api_auth_url_fail", lang), "status": "error",
         "stdout": sanitize_rclone_output(sess.full_output())},
        status_code=status.HTTP_502_BAD_GATEWAY,
    )


@app.get("/api/connect/status")
@app.post("/api/connect/status")
async def connect_status(request: Request, provider: str):
    """Check OAuth connection status.

    Uses the file-based section_present (cached, no subprocess per poll) as the
    fast-path and for the already-connected case (M6).  When there is an active
    AuthorizeSession, poll it: token captured -> persist via authorize_finish()
    and return authorized (+ remove session); still running -> waiting; terminal
    without token -> error (+ cleanup session).
    """
    lang = get_lang(request)
    validate_provider(provider, lang)
    sess = get_authorize_session(provider)
    connected = section_present(provider)
    # Fast path ONLY when no authorize session is in flight: a deliberate
    # re-auth (Reconnect with a stale/revoked token still in rclone.conf) must
    # not be cancelled by the old token being present.
    if connected and sess is None:
        return {"status": "authorized", "connected": True, "token_section": provider}

    if sess is None:
        return {"status": "waiting", "connected": connected}

    if sess.is_finished():
        if sess.has_token():
            ok, message, _ = authorize_finish(provider)
            if ok:
                authorize_remove(provider)  # M3: remove after successful persist
                return {"status": "authorized", "connected": True, "token_section": provider}
            # Race: another tab's poll may have persisted the token and removed
            # the session between our lookup and finish -> success.
            if "no authorize session" in message and section_present(provider):
                return {"status": "authorized", "connected": True, "token_section": provider}
            # Persistence failed: surface as error and clean up.
            detail = sanitize_rclone_output(sess.last_lines(20))
            authorize_remove(provider)
            return {"status": "error", "connected": False, "detail": message, "stdout": detail}
        # Terminal without token (subprocess exit / error / cancelled).
        detail = sanitize_rclone_output(sess.last_lines(20))
        authorize_remove(provider)
        return {"status": "error", "connected": False,
                "detail": t("api_auth_no_token", lang), "stdout": detail}

    # Authorize still in flight: report the REAL connection state (the old
    # token may still be valid during a re-auth) instead of forcing "off".
    return {"status": "waiting", "connected": connected}


@app.post("/api/connect/cancel")
async def connect_cancel(request: Request):
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)
    authorize_cancel(provider)
    return {"ok": True, "message": t("api_cancelled", lang)}


@app.post("/api/connect/complete")
async def connect_complete(request: Request):
    """Server-side completion: persist captured token to rclone.conf (idempotent)."""
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)
    ok, message, _ = authorize_finish(provider)
    if not ok:
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return {"ok": True, "message": message}


@app.post("/api/run-now")
async def run_now(request: Request):
    lang = get_lang(request)
    data = await read_json_body(request, lang)
    provider = validate_provider(data.get("provider"), lang)
    # Never enqueue a run against an unauthenticated provider: rclone would
    # fail anyway, and a bisync with a stale config could propagate deletions.
    if not section_present(provider):
        return JSONResponse(
            {"ok": False, "error": "not_connected",
             "detail": t("api_run_not_connected", lang).format(provider=provider)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    scheduler.enqueue_run_now(provider)
    return {"ok": True, "message": t("api_run_now", lang).format(provider=provider)}

