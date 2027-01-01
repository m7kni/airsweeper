"""Exercise the viewer CLI up to the socket, then make requests in process."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from subprocess import CompletedProcess
from threading import Event

import pytest
import uvicorn
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from airsweeper import cli, decoder_extra, decoder_kit, decoder_programs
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


def test_extra_decoder_inventory_does_not_invoke_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "/api/v1/operations/decoders"
    extras = tmp_path / "extras"
    extras.mkdir()
    for folder in (tmp_path, extras):
        launcher = folder / "ffmpeg"
        launcher.write_text("#!/bin/sh\nexit 1\n")
        launcher.chmod(0o700)
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_PREFER_FFMPEG", raising=False)
    invoked = []

    def record(command, **_):
        invoked.append(Path(command[0]).name)
        return CompletedProcess(command, 0, b"ffmpeg version 12.34\n", b"")

    monkeypatch.setattr(decoder_programs, "execute", record)
    with _client(_start(tmp_path, monkeypatch, PROXY)) as client:
        assert client.get(path).status_code == 401
        client.headers["X-Viewer"] = "guest"
        assert client.get(path).status_code == 403
        client.headers["X-Viewer"] = "operator"
        reply = client.get(path)
        assert reply.status_code == 200
        assert invoked == [], "Viewer inventory must not invoke a decoder"
        [row] = [row for row in reply.json()["programs"] if row["program"] == "ffmpeg"]
        assert row["source"] == "installed" and row["extra_state"] == "ready"
        assert row["local_kit"] is False and "listen-dmr" in row["readers"]
        assert set(row) == {"program", "readers", "source", "extra_state", "local_kit", "action"}
        assert str(tmp_path) not in reply.text and "12.34" not in reply.text
        assert "AIRSWEEPER_" not in reply.text


def test_extra_decoder_inventory_shares_nonblocking_private_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    api = "/api/v1/operations/decoders"
    extras = tmp_path / "extras"
    extras.mkdir()
    launcher = extras / "multimon-ng"
    launcher.write_text("#!/bin/sh\nexit 1\n")
    launcher.chmod(0o700)
    (extras / "multimon-ng.version").write_text("12.34\n")
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("PATH", str(tmp_path))
    started, finished = Event(), Event()
    checks = []
    inspect = decoder_extra.inspect

    def held(name: str, *, script: bool = False):
        if name == "multimon-ng":
            checks.append(name)
            started.set()
            assert finished.wait(10), "Inspection held up other viewer requests"
        return inspect(name, script=script)

    monkeypatch.setattr(decoder_extra, "inspect", held)
    app = _start(tmp_path, monkeypatch, PROXY)
    with _client(app) as client, ThreadPoolExecutor(2) as workers:
        client.headers["X-Viewer"] = "operator"
        first = workers.submit(client.get, api)
        try:
            assert started.wait(5)
            second = workers.submit(client.get, api)
            assert client.get("/healthz").status_code == 200 and not first.done()
        finally:
            finished.set()
        reply = first.result(5)
        report = reply.json()
        assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
        assert second.result(5).json() == client.get(api).json() == report
        assert checks == ["multimon-ng"]
        assert client.get(api, params={"program": "invented"}).status_code == 400
        assert str(extras) not in reply.text and "12.34" not in reply.text
        [flex] = [one for one in report["programs"] if one["program"] == "multimon-ng"]
        assert flex == {
            "program": "multimon-ng",
            "readers": ["packet-flex", "viewer-flex"],
            "optional_readers": ["packet-flex"],
            "source": "extra",
            "extra_state": "ready",
            "local_kit": False,
            "action": "No action needed.",
        }
        spec = client.get("/api/v1/openapi.json").json()["paths"][api]["get"]
        schema = spec["responses"]["200"]["content"]["application/json"]["schema"]
        Draft202012Validator(schema).validate(report)


@pytest.mark.parametrize("state", ["missing", "invalid", "installed"])
def test_extra_decoder_inventory_distinguishes_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    api = "/api/v1/operations/decoders"
    extras = tmp_path / "extras"
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("PATH", str(tmp_path))

    def inspect(kit: Path) -> str:
        assert kit == extras / "sdrplay"
        return state

    monkeypatch.setattr(decoder_kit, "inspect", inspect)
    with _client(_start(tmp_path, monkeypatch, PROXY)) as client:
        client.headers["X-Viewer"] = "operator"
        reply = client.get(api)
        assert reply.status_code == 200
        rows = reply.json()["programs"]
        [kit] = [row for row in rows if row["program"] == "sdrplay"]
        assert kit["local_kit"] is True and kit["extra_state"] == state
        assert kit["readers"] == ["SDRplay receiver"]
        assert kit["source"] == ("extra" if state == "installed" else "missing")
        assert "explicit licence acceptance" in kit["action"]
        assert set(kit) == {"program", "readers", "source", "extra_state", "local_kit", "action"}
        assert str(extras) not in reply.text and "/vendor.run" not in reply.text
        assert "AIRSWEEPER_" not in reply.text
        spec = client.get("/api/v1/openapi.json").json()["paths"][api]["get"]
        Draft202012Validator(
            spec["responses"]["200"]["content"]["application/json"]["schema"]
        ).validate(reply.json())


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
