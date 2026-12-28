"""Exercise the viewer CLI up to the socket, then make requests in process."""

from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from airsweeper import cli
from airsweeper.viewer.files import Audio, Files, Space
from tests.viewer.test_app import NOWHERE, extra

__all__ = ["extra"]

TOKEN = """
[viewer.auth]
mode = 'token'
reader_token_file = 'read.key'
owner_token_file = 'edit.key'
"""
PROXY = """
[viewer.auth]
mode = 'proxy'
identity_header = 'X-Viewer'
trusted_proxy = '127.0.0.1/32'
[viewer.auth.identities]
guest = 'reader'
operator = 'owner'
"""
ORIGIN = {"Origin": "http://localhost"}


def _start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str) -> ASGIApp:
    for name, value in (("read.dsn", NOWHERE), ("read.key", "r" * 40), ("edit.key", "o" * 40)):
        path = tmp_path / name
        path.touch(mode=0o600)
        path.write_text(value)
    path = tmp_path / "settings.toml"
    path.write_text("[viewer]\nread_dsn_file = 'read.dsn'\n" + table)
    apps = []

    def run(app: ASGIApp, **options: object) -> None:
        if table == PROXY:
            assert options.get("proxy_headers") is False
        apps.append(app)

    monkeypatch.setattr(uvicorn, "run", run)
    assert cli.main(["viewer", "--config", str(path)]) == cli.OK
    return apps[0]


def _client(app: ASGIApp, peer: str = "127.0.0.1") -> TestClient:
    return TestClient(app, "http://localhost", client=(peer, 5000))


@pytest.mark.parametrize("table", [TOKEN, PROXY])
def test_cli_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: None, table: str):
    async def audio(self, key, recording, *, cleaned):
        return Audio(4, "example", True, bytearray(b"data"), Space(4))

    monkeypatch.setattr(Files, "audio", audio)
    app = _start(tmp_path, monkeypatch, table)
    with _client(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 401
        assert client.get("/").status_code == 401
        assert client.get("/api/v1/openapi.json").status_code == 401
        assert client.post("/api/v1/invented").status_code == 401
        if table == TOKEN:
            client.cookies.set("viewer_token", "r" * 40)
        else:
            client.headers["X-Viewer"] = "guest"
        assert client.get("/api/v1/openapi.json").status_code == 200
        assert client.get("/api/v1/items/example/audio").content == b"data"
        for route in ("invented", "live/radios/example/tune", "meaning/query"):
            reply = client.post("/api/v1/" + route, headers=ORIGIN, json={})
            assert reply.status_code == 403
            assert reply.json()["error"]["code"] == "owner_required"
        assert client.get("/api/v1/live/radios/example/sound").status_code == 403
        if table == TOKEN:
            client.headers["Authorization"] = "Bearer " + "o" * 40
            assert client.get("/").status_code == 401  # two credentials
            client.cookies.clear()
        else:
            client.headers["X-Viewer"] = "operator"
        assert client.get("/api/v1/live").status_code == 200
        assert client.post("/api/v1/invented", json={}).status_code == 403
        reply = client.post("/api/v1/invented", json={"ok": True}, headers=ORIGIN)
        assert reply.json() == {"ok": True}
    if table == PROXY:
        with _client(app, "127.0.0.2") as other:
            assert other.get("/", headers={"X-Viewer": "operator"}).status_code == 401


def test_local_maintenance_checks_database_settings_with_auth(tmp_path: Path, capsys):
    path = tmp_path / "settings.toml"
    path.write_text("[viewer]\nread_dsn_file = 'read.dsn'\n" + PROXY)
    (tmp_path / "read.dsn").touch(mode=0o600)
    assert cli.main(["viewer", "migrate", "--config", str(path)]) == cli.USAGE
    assert "needs edit_dsn_file" in capsys.readouterr().err


def test_cli_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _start(tmp_path, monkeypatch, "[viewer.rate_limits]\nlive = 1\n" + PROXY)
    with _client(app) as client:
        client.headers["X-Viewer"] = "operator"
        assert client.get("/api/v1/live").status_code == 200
        reply = client.get("/api/v1/live/radios/example/events")
        assert reply.status_code == 429
        assert reply.json()["error"]["code"] == "rate_limited"
        assert 1 <= int(reply.headers["Retry-After"]) <= 60
        assert client.get("/api/v1/openapi.json").status_code == 200


def test_clients_have_separate_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _start(tmp_path, monkeypatch, "[viewer.rate_limits]\nlive = 1")
    for peer in ("127.0.0.1", "127.0.0.2"):
        with _client(app, peer) as client:
            assert client.get("/api/v1/live").status_code == 200
            assert client.get("/api/v1/live").status_code == 429
