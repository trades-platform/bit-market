"""SPA catch-all behaviour.

The catch-all exists to serve the built frontend, but it must not swallow the
/api namespace: scanner probes (/api/.env, /api/config) and mistyped API calls
that fall through to the index.html shell come back 200-with-HTML, burying
real signal in the access log and confusing clients that expect JSON.

The app is built here against a throwaway dist directory instead of the repo's
frontend/dist, which is a gitignored build artifact and may not exist on a
fresh checkout. create_app only reads app_name/cors_origins/api_prefix/
static_dir from settings, so a stub namespace is enough; the module-level app
under test elsewhere is untouched, and the fresh app's lifespan never runs
(TestClient without a context manager), so no database is involved.
"""

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.main
from app.main import create_app


def _client(tmp_path: Path, monkeypatch) -> TestClient:
    (tmp_path / "index.html").write_text("<!doctype html><title>spa-shell</title>")
    (tmp_path / "assets").mkdir()
    monkeypatch.setattr(
        app.main,
        "get_settings",
        lambda: SimpleNamespace(
            app_name="test",
            cors_origins=[],
            api_prefix="/api/v1",
            static_dir=str(tmp_path),
        ),
    )
    return TestClient(create_app())


def test_unknown_api_path_returns_404(tmp_path, monkeypatch):
    # The exact probe paths from the 2026-09-09 access log.
    client = _client(tmp_path, monkeypatch)
    for path in ("/api/.env", "/api/.aws/credentials", "/api/config"):
        assert client.get(path).status_code == 404, path


def test_encoded_prefix_does_not_bypass_the_404(tmp_path, monkeypatch):
    # The path is percent-decoded before routing, so /api%2f and /%61pi
    # cannot dodge the prefix check by encoding.
    client = _client(tmp_path, monkeypatch)
    assert client.get("/api%2f.env").status_code == 404
    assert client.get("/%61pi/.env").status_code == 404


def test_unknown_api_v1_path_returns_404(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.get("/api/v1/no-such-endpoint")
    assert response.status_code == 404


def test_real_api_route_still_wins(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.get("/api/v1/health").status_code == 200


def test_frontend_route_falls_back_to_index_html(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.get("/watchlists")
    assert response.status_code == 200
    assert "spa-shell" in response.text


def test_dist_file_is_served(tmp_path, monkeypatch):
    (tmp_path / "favicon.svg").write_text("<svg></svg>")
    client = _client(tmp_path, monkeypatch)
    response = client.get("/favicon.svg")
    assert response.status_code == 200
    assert response.text == "<svg></svg>"


def test_traversal_stays_inside_dist(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.get("/..%2f..%2f..%2fetc%2fpasswd")
    # Contained: falls back to the shell instead of serving /etc/passwd.
    assert response.status_code == 200
    assert "spa-shell" in response.text


def test_null_byte_path_gets_shell_not_500(tmp_path, monkeypatch):
    # resolve() raises ValueError on embedded null bytes; the handler must
    # fall back to the shell rather than crash (scanner-triggerable 500).
    client = _client(tmp_path, monkeypatch)
    for path in ("/foo%00bar", "/..%2fetc%2fpasswd%00"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "spa-shell" in response.text


def test_overlong_path_gets_shell_not_500(tmp_path, monkeypatch):
    # resolve() raises OSError (ENAMETOOLONG) past one path component's
    # 255-byte / the full 4096-byte limit.
    client = _client(tmp_path, monkeypatch)
    response = client.get("/" + "a" * 5000)
    assert response.status_code == 200
    assert "spa-shell" in response.text
