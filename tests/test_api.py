"""HTTP smoke tests via FastAPI TestClient (lifespan included)."""
import pytest
from fastapi.testclient import TestClient

import app.main as m


@pytest.fixture(scope="module")
def client():
    # Pre-fill the version cache so no test shells out to a real rclone binary.
    m._RCLONE_VERSION_CACHE = "v1.75.2"
    with TestClient(m.app) as c:
        yield c


def test_pages_render(client):
    for path in ("/", "/connect", "/status"):
        assert client.get(path).status_code == 200


def test_healthz_ok(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["rclone"] == "v1.75.2"
    assert set(body["providers"]) == {"gdrive", "dropbox", "onedrive"}


def test_settings_get(client):
    r = client.get("/api/settings")
    assert r.status_code == 200
    assert "providers" in r.json()


def test_invalid_json_returns_400(client):
    r = client.post("/api/settings", content="not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_unknown_provider_400(client):
    assert client.post("/api/settings", json={"provider": "box"}).status_code == 400


def test_mirror_requires_confirmation(client):
    r = client.post("/api/settings", json={"provider": "gdrive", "mirror": True})
    assert r.status_code == 400
    assert r.json()["error"] == "confirm_required"


def test_enable_without_auth_rejected(client):
    assert client.post("/api/settings", json={"provider": "gdrive", "enabled": True}).status_code == 400


def test_browse_page_renders(client):
    assert client.get("/browse", params={"provider": "gdrive"}).status_code == 200


def test_connect_status_post_alias(client):
    r = client.post("/api/connect/status", params={"provider": "gdrive"})
    assert r.status_code == 200
    assert r.json()["status"] in ("waiting", "authorized")


def test_run_now_without_auth_rejected(client):
    r = client.post("/api/run-now", json={"provider": "gdrive"})
    assert r.status_code == 400
    assert r.json()["error"] == "not_connected"


def test_preview_mirror_bisync_rejected(client):
    r = client.post("/api/preview",
                    json={"provider": "gdrive", "direction": "bisync", "mirror": True})
    assert r.status_code == 400
    assert r.json()["error"] == "mirror_not_allowed_for_bisync"


def test_preview_mirror_root_rejected(client):
    r = client.post("/api/preview",
                    json={"provider": "gdrive", "direction": "upload",
                          "remote": "gdrive:", "mirror": True})
    assert r.status_code == 400
    assert r.json()["error"] == "mirror_root_not_allowed"


def test_use_dedicated_requires_connection(client):
    r = client.post("/api/use-dedicated", json={"provider": "gdrive"})
    assert r.status_code == 400
    assert r.json()["error"] == "not_connected"


def test_cross_origin_post_blocked(client):
    r = client.post("/api/settings", json={"provider": "gdrive"},
                    headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert r.json()["error"] == "cross_origin_blocked"


def test_same_origin_post_allowed(client):
    r = client.post("/api/settings", json={"provider": "gdrive"},
                    headers={"Origin": "http://testserver"})
    assert r.status_code != 403
