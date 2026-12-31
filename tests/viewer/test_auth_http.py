"""Exercise the viewer CLI up to the socket, then make requests in process."""

from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from airsweeper import cli
from airsweeper.viewer import files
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
    path.write_text(
        "[viewer]\nread_dsn_file = 'read.dsn'\n"
        "[viewer.roots.audio]\nprefix = '/example'\nfolder = 'audio'\n" + table
    )
    apps = []

    def run(server: uvicorn.Server) -> None:
        if table == PROXY:
            assert server.config.proxy_headers is False
        apps.append(server.config.app)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    assert cli.main(["viewer", "--config", str(path)]) == cli.OK
    return apps[0]


def _client(app: ASGIApp, peer: str = "127.0.0.1") -> TestClient:
    return TestClient(app, "http://localhost", client=(peer, 5000))


@pytest.mark.parametrize("table", [TOKEN, PROXY])
def test_cli_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: None, table: str):
    # Supply only the catalogue result. Exercise the real file reader and HTTP stream.
    async def lookup(self, key: str, recording: str):
        return files._Call(key, recording, "nfm", "/example/call.mp3")

    (tmp_path / "audio").mkdir()
    (tmp_path / "audio/call.mp3").write_bytes(b"data")
    monkeypatch.setattr(files.Files, "_call", lookup)
    app = _start(tmp_path, monkeypatch, table)
    with _client(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 401
        assert client.get("/").status_code == 401
        assert client.get("/api/v1/openapi.json").status_code == 401
        assert client.post("/api/v1/invented").status_code == 401
        audio = "/api/v1/items/example/audio"
        assert client.get(audio).status_code == 401
        if table == TOKEN:
            client.cookies.set("viewer_token", "r" * 40)
        else:
            client.headers["X-Viewer"] = "guest"
        assert client.get("/api/v1/openapi.json").status_code == 200
        assert client.get(audio).content == b"data"
        part = client.get(audio, headers={"Range": "bytes=1-2"})
        assert part.status_code == 206
        assert part.content == b"at"
        for route in (
            "invented",
            "live/radios/example/tune",
            "meaning/query",
            "recordings/example/read-clip",
        ):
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


def test_extra_decoder_inventory_requires_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = "/api/v1/operations/decoders"
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "extras"))
    app = _start(tmp_path, monkeypatch, PROXY)
    with _client(app) as client:
        assert client.get(path).status_code == 401
        client.headers["X-Viewer"] = "guest"
        assert client.get("/api/v1/openapi.json").status_code == 200
        for method in ("GET", "HEAD"):
            assert client.request(method, path).status_code == 403, (
                "Inventory requires owner access"
            )
        client.headers["X-Viewer"] = "operator"
        assert client.head(path).status_code == 200
        assert client.get(path).status_code == 200
        assert client.post(path, json={}, headers=ORIGIN).status_code == 405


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
