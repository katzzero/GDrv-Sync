"""Scheduler daemon thread for sync operations.

Thread-safety:
  * ``self.lock`` guards the shared state dict (``self.state``,
    ``self.run_now_queue``, ``self.settings``).  Readers
    (get_state/get_history/get_settings/enqueue_run_now) never block on the
    rclone subprocess.
  * ``self._exec_lock`` serializes the actual subprocess execution so only
    one rclone command runs at a time, but it is held only around the
    subprocess call (not the whole state mutation).

The long blocking rclone subprocess is executed OUTSIDE ``self.lock`` so
/healthz, /status and the compose healthcheck (5s timeout) never freeze for
the duration of a sync (up to 3600s).
"""

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .rclone_ops import (
    sync, copy, bisync, ensure_dirs,
    LOGS_DIR, SYNC_DIR, RCLONE_STATE_DIR, DATA_DIR,
    bisync_first_run, section_present, backup_dir_for,
)
from .providers import PROVIDERS, MAX_LOG_ENTRIES, DEFAULT_INTERVAL_MIN

SETTINGS_PATH = DATA_DIR / "settings.json"
log = logging.getLogger("gdrv-sync")


class RunRecord:
    """Record of a single sync run."""

    def __init__(self, provider: str, direction: str, mode: str, returncode: int,
                 start: float, end: float, files_up=None, files_down=None):
        self.provider = provider
        self.direction = direction
        self.mode = mode  # "copy" | "sync+backup" | "bisync"
        self.returncode = returncode
        self.start_ts = datetime.fromtimestamp(start).strftime("%H:%M:%S")
        self.duration = round(end - start, 1)
        self.files_up = files_up
        self.files_down = files_down

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "direction": self.direction,
            "mode": self.mode,
            "status": "ok" if self.returncode == 0 else f"exit {self.returncode}",
            "start": self.start_ts,
            "duration": self.duration,
            "files_up": self.files_up,
            "files_down": self.files_down,
        }


class ProviderState:
    """State for a single provider."""

    def __init__(self):
        self.running = False
        self.last_ok: Optional[bool] = None
        self.consecutive_failures = 0
        self.next_due: float = 0.0
        self.last_runs: deque = deque(maxlen=MAX_LOG_ENTRIES)

    def to_dict(self, connected: bool = False, enabled: bool = False) -> Dict[str, Any]:
        """PLANO §8 shape: includes connected + enabled."""
        return {
            "running": self.running,
            "last_ok": self.last_ok,
            "consecutive_failures": self.consecutive_failures,
            "next_due": self.next_due,
            "connected": connected,
            "enabled": enabled,
        }


class SyncScheduler:
    """Multi-provider sync scheduler (one task per provider, global state lock)."""

    def __init__(self):
        self.lock = threading.Lock()          # guards shared state
        self._exec_lock = threading.Lock()    # serializes the rclone subprocess only
        self.running_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.state: Dict[str, ProviderState] = {}
        self.settings: Dict[str, Any] = {}
        # -1.0 (not 0.0) so the first reload always happens, even when the
        # settings file does not exist yet.
        self.settings_mtime: float = -1.0
        self.run_now_queue: deque = deque()
        self._init_state()
        # Load settings once here: /api/settings and /healthz must never see a
        # transient {} while waiting for the scheduler thread's first tick.
        self._reload_settings_if_changed()

    def _init_state(self):
        for provider in PROVIDERS:
            self.state[provider] = ProviderState()

    # ------------------------------------------------------------------ settings

    def _load_settings(self) -> Dict[str, Any]:
        if not SETTINGS_PATH.exists():
            return self._defaults()
        try:
            with open(SETTINGS_PATH) as f:
                return json.load(f)
        except Exception:
            return self._defaults()

    @staticmethod
    def _defaults() -> Dict[str, Any]:
        return {
            "providers": {
                "gdrive":  {"enabled": False, "direction": "upload",  "interval_min": 5, "remote": "gdrive:",  "local_sub": "Gdrive"},
                "dropbox": {"enabled": False, "direction": "upload",  "interval_min": 5, "remote": "dropbox:", "local_sub": "Dropbox"},
                "onedrive":{"enabled": False, "direction": "download","interval_min": 10,"remote": "onedrive:", "local_sub": "Onedrive"},
            },
            "extra_flags": [],
        }

    def _reload_settings_if_changed(self) -> bool:
        """Re-read settings.json by mtime (caller must NOT hold self.lock).

        On enable transitions (false->true) reset consecutive_failures and
        next_due so a previously-failing task isn't stuck at 503.
        """
        try:
            mtime = SETTINGS_PATH.stat().st_mtime if SETTINGS_PATH.exists() else 0.0
        except OSError:
            mtime = 0.0
        if mtime != self.settings_mtime:
            settings = self._load_settings()
            with self.lock:
                prev = self.settings.get("providers", {})
                self.settings = settings
                self.settings_mtime = mtime
                for provider in PROVIDERS:
                    ps = settings.get("providers", {}).get(provider, {})
                    was_enabled = bool(prev.get(provider, {}).get("enabled", False))
                    now_enabled = bool(ps.get("enabled", False))
                    if now_enabled and not was_enabled:
                        # Re-enable: clear failure backoff and schedule now.
                        self.state[provider].consecutive_failures = 0
                        self.state[provider].next_due = time.time()
                    elif now_enabled and self.state[provider].next_due == 0.0:
                        self.state[provider].next_due = time.time()
            return True
        return False

    def get_settings(self) -> Dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.settings))  # deep copy

    # ------------------------------------------------------------------ state access (thread-safe, never blocks on subprocess)

    def get_state(self) -> Dict[str, Any]:
        settings = self.get_settings()
        # section_present does file I/O (cached): compute it OUTSIDE the lock so
        # /healthz and page renders never serialize behind it.
        connected = {p: section_present(p) for p in PROVIDERS}
        with self.lock:
            return {
                p: self.state[p].to_dict(
                    connected=connected[p],
                    enabled=bool(settings.get("providers", {}).get(p, {}).get("enabled", False)),
                )
                for p in PROVIDERS
            }

    def get_history(self) -> Dict[str, list]:
        with self.lock:
            return {
                p: [r.to_dict() for r in self.state[p].last_runs]
                for p in PROVIDERS
            }

    # ------------------------------------------------------------------ scheduling

    def _should_run_locked(self, provider: str) -> bool:
        """Caller must hold self.lock.

        Only CHEAP checks here: a live connectivity probe (rclone lsd, up to
        300s) must never run under the state lock or every page/healthz would
        freeze behind it.  A stale token simply makes the run fail and feed
        the exponential backoff.
        """
        ps = self.settings.get("providers", {}).get(provider, {})
        if not ps.get("enabled", False):
            return False
        if not section_present(provider):
            return False
        if self.state[provider].running:
            return False
        if time.time() < self.state[provider].next_due:
            return False
        return True

    def _run_sync(self, provider: str) -> int:
        """Execute one sync for ``provider``.

        Runs the blocking rclone subprocess OUTSIDE self.lock (only inside
        _exec_lock). Returns the returncode; caller updates state.
        Guarantees running=False and a history entry on EVERY path (including
        early mkdir failures) so a provider is never permanently skipped.
        """
        with self.lock:
            ps = self.settings.get("providers", {}).get(provider, {})
            direction = ps.get("direction", "upload")
            remote = ps.get("remote") or f"{provider}:"
            local_sub = ps.get("local_sub", provider.capitalize())
            local_path = str(Path(SYNC_DIR) / local_sub)
            interval = max(DEFAULT_INTERVAL_MIN, int(ps.get("interval_min", DEFAULT_INTERVAL_MIN))) * 60
            mirror = bool(ps.get("mirror", False))

        ts = datetime.now()
        log_file = str(Path(LOGS_DIR) / f"sync-{provider}-{ts.strftime('%Y%m%d-%H%M%S')}.log")
        first_run = bisync_first_run(provider) if direction == "bisync" else False

        # Mirror backup-dir: fresh timestamp per run, computed here so the
        # scheduler (not the UI) owns the runtime value. Shared helper with the
        # API preview so both always describe the same command.
        backup_dir = backup_dir_for(provider, direction) if mirror else None

        start = time.time()
        returncode = -1
        mode = "copy"  # default non-destructive mode

        # Ensure local dir exists (runtime creation). Failure -> record a failed run.
        try:
            Path(local_path).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            log.error("scheduler: cannot create local dir %s for %s: %s", local_path, provider, exc)
        else:
            # Ensure provider state dir exists (for bisync marker persistence).
            try:
                (RCLONE_STATE_DIR / provider).mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                log.error("scheduler: cannot create state dir for %s: %s", provider, exc)
            else:
                # --- run the blocking subprocess outside self-lock, inside _exec_lock ---
                with self._exec_lock:
                    with self.lock:
                        self.state[provider].running = True
                    try:
                        if direction == "upload":
                            if mirror:
                                mode = "sync+backup"
                                returncode = sync(local_path, remote, provider, log_file,
                                                  mirror=True, backup_dir=backup_dir)
                            else:
                                returncode = copy(local_path, remote, provider, log_file)
                        elif direction == "download":
                            if mirror:
                                mode = "sync+backup"
                                returncode = sync(remote, local_path, provider, log_file,
                                                  mirror=True, backup_dir=backup_dir)
                            else:
                                returncode = copy(remote, local_path, provider, log_file)
                        else:  # bisync
                            mode = "bisync"
                            returncode = bisync(local_path, remote, provider, log_file,
                                                first_run=first_run)
                    except Exception:
                        returncode = -1
                    with self.lock:
                        self.state[provider].running = False

        end = time.time()
        # Honest transfer counts from the run's own rclone log (M-review: no
        # more hardcoded 0↑·0↓). bisync -> (None, None) -> UI shows "—".
        from .rclone_ops import count_transfers
        files_up, files_down = count_transfers(log_file, direction)
        # Guarantee running=False on every path (incl. early mkdir failures).
        with self.lock:
            self.state[provider].running = False
            record = RunRecord(provider, direction, mode, returncode, start, end,
                               files_up, files_down)
            self.state[provider].last_runs.appendleft(record)

            if returncode == 0:
                self.state[provider].last_ok = True
                self.state[provider].consecutive_failures = 0
                self.state[provider].next_due = end + interval
            else:
                self.state[provider].last_ok = False
                self.state[provider].consecutive_failures += 1
                # Exponential backoff, capped at 1 hour (M15).
                backoff = interval * (2 ** min(self.state[provider].consecutive_failures, 4))
                self.state[provider].next_due = end + min(backoff, 3600)
        return returncode

    def _tick(self) -> None:
        self._reload_settings_if_changed()
        with self.lock:
            # Run-now (priority) first.
            if self.run_now_queue:
                provider = self.run_now_queue.popleft()
                if provider in PROVIDERS:
                    if not section_present(provider):
                        # Disconnected since enqueue: drop instead of running
                        # against a stale/broken remote.
                        log.warning("scheduler: run-now for %s skipped (not connected)", provider)
                        provider_to_run = None
                    elif self.state[provider].running:
                        # Keep the request: retry on a later tick instead of
                        # silently dropping a user-initiated run.
                        self.run_now_queue.appendleft(provider)
                        provider_to_run = None
                    else:
                        # Select under lock, run outside lock.
                        provider_to_run = provider
                else:
                    provider_to_run = None
            else:
                provider_to_run = None
                for provider in PROVIDERS:
                    if self._should_run_locked(provider):
                        provider_to_run = provider
                        break
            if provider_to_run is None:
                return
            # Mark running so no other tick picks it while we execute.
            self.state[provider_to_run].running = True

        # Run the subprocess OUTSIDE self.lock (C1). State is updated inside.
        self._run_sync(provider_to_run)

    def _loop(self) -> None:
        try:
            ensure_dirs()
        except RuntimeError as exc:
            log.error("scheduler: ensure_dirs failed: %s", exc)
        self._reload_settings_if_changed()
        while not self.stop_event.is_set():
            self._tick()
            time.sleep(2)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        # On startup, force --resync for any bisync that was interrupted.
        from .rclone_ops import bisync_was_interrupted
        for provider in PROVIDERS:
            if bisync_was_interrupted(provider):
                log.warning("scheduler: previous bisync for %s was interrupted; forcing --resync", provider)
        if self.running_thread is None or not self.running_thread.is_alive():
            self.stop_event.clear()
            self.running_thread = threading.Thread(target=self._loop, daemon=True)
            self.running_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.running_thread is not None:
            self.running_thread.join(timeout=5)

    def enqueue_run_now(self, provider: str) -> None:
        with self.lock:
            # Dedupe: run-now is a single pending request per provider.
            if provider in PROVIDERS and provider not in self.run_now_queue:
                self.run_now_queue.append(provider)


# Global scheduler instance
scheduler = SyncScheduler()
