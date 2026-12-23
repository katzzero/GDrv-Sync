"""Input validation helpers in app/main.py."""
import pytest
from fastapi import HTTPException

from app.main import (
    normalize_remote,
    parse_direction,
    parse_interval,
    parse_local_sub,
    validate_provider,
)


def test_normalize_remote():
    assert normalize_remote("gdrive", None) == "gdrive:"
    assert normalize_remote("gdrive", "   ") == "gdrive:"
    assert normalize_remote("gdrive", "gdrive:Backup/2026") == "gdrive:Backup/2026"


@pytest.mark.parametrize("bad", ["dropbox:x", "/etc/passwd", "../x", "C:\\x", "gdriveX:y"])
def test_normalize_remote_rejects_foreign_or_local(bad):
    with pytest.raises(HTTPException) as exc:
        normalize_remote("gdrive", bad)
    assert exc.value.status_code == 400


def test_parse_interval():
    assert parse_interval("5") == 5
    assert parse_interval(30) == 30
    for bad in (4, "abc", None):
        with pytest.raises(HTTPException):
            parse_interval(bad)


def test_parse_direction_allowlist():
    assert parse_direction("upload") == "upload"
    # Missing direction must NEVER default to destructive bisync.
    assert parse_direction(None) == "upload"
    with pytest.raises(HTTPException):
        parse_direction("sync")


def test_parse_local_sub():
    assert parse_local_sub(None, "gdrive") == "Gdrive"
    assert parse_local_sub("Shared Hub", "gdrive") == "Shared Hub"
    for bad in ("../x", ".hidden", "a/b", "x" * 65, " lead", "trail "):
        with pytest.raises(HTTPException):
            parse_local_sub(bad, "gdrive")


def test_validate_provider():
    assert validate_provider("gdrive") == "gdrive"
    with pytest.raises(HTTPException):
        validate_provider("box")
