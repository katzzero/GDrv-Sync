"""Pure helpers in app/rclone_ops.py (no rclone subprocess needed)."""
from app import rclone_ops as ro


def test_redact_drops_tokens_and_section():
    lines = [
        "NOTICE: before",
        'token = {"access_token": "secret"}',
        "client_secret = abc",
        "[gdrive]",
        "type = drive",
    ]
    assert ro._redact(lines) == ["NOTICE: before"]


def test_redact_drops_raw_json_blob():
    lines = ['{"access_token":"x","refresh_token":"y","expiry":"z"}', "keep me"]
    assert ro._redact(lines) == ["keep me"]


def test_has_provider_section_requires_token():
    text = "[gdrive]\ntype = drive\ntoken = {}\n[dropbox]\ntype = dropbox\n"
    assert ro._has_provider_section(text, "gdrive")
    assert not ro._has_provider_section(text, "dropbox")


def test_remove_section_keeps_others():
    text = "[a]\nx = 1\n[b]\ny = 2\n"
    out = ro._remove_section(text, "a")
    assert "[a]" not in out
    assert "[b]" in out and "y = 2" in out


def test_backup_dir_for(monkeypatch, tmp_path):
    monkeypatch.setattr(ro, "DATA_DIR", tmp_path)
    assert ro.backup_dir_for("gdrive", "upload").startswith("gdrive:.gdrv-deleted/")
    assert ro.backup_dir_for("gdrive", "download").startswith(str(tmp_path / "deleted" / "gdrive"))
    assert ro.backup_dir_for("gdrive", "bisync") is None


def test_count_transfers(tmp_path):
    log = tmp_path / "run.log"
    log.write_text(
        "INFO  : a: Copied (new)\nINFO  : b: Copied (new)\nINFO  : c: Deleted\n",
        encoding="utf-8",
    )
    assert ro.count_transfers(str(log), "upload") == (2, 0)
    assert ro.count_transfers(str(log), "download") == (0, 2)
    assert ro.count_transfers(str(log), "bisync") == (None, None)
    assert ro.count_transfers(str(tmp_path / "missing.log"), "upload") == (0, 0)


def test_bisync_markers(monkeypatch, tmp_path):
    monkeypatch.setattr(ro, "RCLONE_STATE_DIR", tmp_path)
    assert ro.bisync_first_run("gdrive")
    ro.bisync_mark_run("gdrive")
    assert not ro.bisync_first_run("gdrive")
    assert not ro.bisync_was_interrupted("gdrive")
    ro.bisync_mark_running("gdrive")
    assert ro.bisync_was_interrupted("gdrive")
    ro.bisync_clear_running("gdrive")
    assert not ro.bisync_was_interrupted("gdrive")


def test_bisync_resync_only_on_first_run_or_interruption(monkeypatch, tmp_path):
    """Regression: mark_running() must not force --resync on every run."""
    monkeypatch.setattr(ro, "RCLONE_STATE_DIR", tmp_path)
    calls = []

    def fake_cmd(args, timeout=300):
        calls.append(args)
        return 0, "", ""

    monkeypatch.setattr(ro, "rclone_cmd", fake_cmd)

    def run():
        ro.bisync("local", "gdrive:", "gdrive", "log",
                  first_run=ro.bisync_first_run("gdrive"))

    run()  # first run (no state marker)
    assert "--resync" in calls[-1]
    run()  # previous run succeeded: state exists, no resync
    assert "--resync" not in calls[-1]

    monkeypatch.setattr(ro, "rclone_cmd", lambda args, timeout=300: (1, "", ""))
    run()  # failure keeps the in-progress marker
    assert ro.bisync_was_interrupted("gdrive")

    monkeypatch.setattr(ro, "rclone_cmd", fake_cmd)
    run()  # interrupted -> resync again
    assert "--resync" in calls[-1]
