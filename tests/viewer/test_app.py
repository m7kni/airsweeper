"""The viewer's server through HTTP. Every value is invented."""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from airsweeper import cli
from airsweeper.config import ConfigError, load
from airsweeper.viewer import api, create_app
from airsweeper.viewer.settings import Settings, resolve
from airsweeper.web.app import HEADERS

pytest_plugins = ["tests.test_listen_search"]

MEDIA = "; media-src 'self' blob:"
VIEWER_HEADERS = HEADERS | {"content-security-policy": HEADERS["content-security-policy"] + MEDIA}

NOWHERE = "host=127.0.0.1 port=1 user=example dbname=example"
EXTRA = '''
from starlette.responses import JSONResponse
from starlette.routing import Route

async def run(request):
    """Run one statement."""
    seconds = float(request.query_params.get("seconds", 20))
    async with request.app.state.db.read(seconds) as conn:
        await conn.execute(request.query_params["sql"])
    return JSONResponse({})

async def change(request):
    """Echo a change."""
    return JSONResponse(await request.json())

async def edit(request):
    """Try to edit."""
    async with request.app.state.db.edit():
        return JSONResponse({})

async def fail(request):
    raise RuntimeError("private marker")

routes = [
    Route("/invented/{number:int}", run),
    Route("/invented", change, methods=["POST"]),
    Route("/invented-edit", edit),
    Route("/invented-fail", fail),
]
'''


def settings(tmp_path: Path, text: str = "", dsn: str = NOWHERE) -> Settings:
    secret = tmp_path / "read.dsn"
    secret.write_text(dsn)
    secret.chmod(0o600)
    path = tmp_path / "settings.toml"
    path.write_text(f"[viewer]\nread_dsn_file = 'read.dsn'\n{text}")
    return resolve(load(path).viewer, tmp_path)


@pytest.fixture
def extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """One more file among the API modules, which is all that a new route needs."""
    folder = tmp_path / "more"
    folder.mkdir()
    (folder / "invented.py").write_text(EXTRA)
    monkeypatch.setattr(api, "__path__", [*api.__path__, str(folder)])
    yield
    sys.modules.pop("airsweeper.viewer.api.invented", None)


@pytest.fixture
def client(tmp_path: Path, extra: None) -> Iterator[TestClient]:
    app = create_app(settings(tmp_path, "hosts = ['viewer.example']"))
    with TestClient(app, "http://localhost", raise_server_exceptions=False) as client:
        yield client


def test_settings(tmp_path: Path) -> None:
    found = settings(
        tmp_path,
        """port = 9000
copies = "copies"
live = "http://radio.example:9100"
[viewer.roots.audio]
prefix = "/old/audio"
folder = "/mnt/audio"
""",
    )
    assert (found.port, found.copies) == (9000, tmp_path / "copies")
    assert found.roots["audio"].folder == Path("/mnt/audio")
    assert set(found.roots) == {"audio"}


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("prot = 1", "prot"),
        ("[viewer.roots.sounds]\nfolder = 'x'", "sounds"),
        ("[viewer.roots.audio]\nfolder = 'x'", "both prefix and folder"),
        ("live = 'radio.example'", "viewer.live"),
        ("alert_webhook = 'http://outside.example/hook'", "viewer.alert_webhook"),
        ("alert_webhook = 'http://192.0.2.1/'", "viewer.alert_webhook"),
        ("alert_webhook = 'http://[fe80::1]/'", "viewer.alert_webhook"),
        ("alert_webhook = 'http://user@127.0.0.1/'", "viewer.alert_webhook"),
        ("port = 0", "viewer.port"),
        ("export_limit_bytes = 0", "viewer.export_limit_bytes"),
        ("edit_dsn_file = 'missing'", "edit_dsn_file"),
    ],
)
def test_wrong_settings(tmp_path: Path, text: str, says: str) -> None:
    with pytest.raises(ConfigError, match=says):
        settings(tmp_path, text)


@pytest.mark.parametrize(
    "field",
    [
        "url = 'file:///collect'",
        "url = 'https://user@collector.example/path'",
        "url = 'https://collector.example;connect-src'",
        "url = 'https://collector.example:90000'",
        "url = 'https://collector.example/#fragment'",
        "url = 'https://['",
        "sampling_rate = nan",
        "replay_sampling_rate = -0.1",
    ],
)
def test_invalid_faro(tmp_path: Path, field: str) -> None:
    with pytest.raises(ConfigError, match=r"viewer\.faro"):
        settings(tmp_path, f"[viewer.faro]\n{field}")


def test_faro_origin(tmp_path: Path, client: TestClient) -> None:
    baseline = HEADERS["content-security-policy"]
    assert client.get("/").headers["content-security-policy"] == baseline + MEDIA
    assert client.get("/client.json").status_code == 200
    assert client.get("/client.json").json() is None
    options = "[viewer.faro]\nurl = 'https://collector.example:8443/path?key=public'\n"
    for rate in (0.0, 0.25):
        app = create_app(settings(tmp_path, options + f"sampling_rate = {rate}"))
        with TestClient(app, "http://localhost") as enabled:
            reply = enabled.get("/client.json")
            extra = "; connect-src 'self' https://collector.example:8443" if rate else ""
            assert reply.headers["content-security-policy"] == baseline + extra + MEDIA
            if rate:
                assert reply.json()["samplingRate"] == rate
                assert reply.json()["tracing"] is reply.json()["replay"] is False
            else:
                assert reply.json() is None
    assert client.get("/").headers["content-security-policy"] == baseline + MEDIA


def test_a_connection_file_must_be_private(tmp_path: Path) -> None:
    settings(tmp_path)
    (tmp_path / "read.dsn").chmod(0o644)
    with pytest.raises(ConfigError, match="only its owner"):
        resolve(load(tmp_path / "settings.toml").viewer, tmp_path)


def test_command_without_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["viewer"]) == cli.USAGE
    assert "read_dsn_file" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_health_without_a_database(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    reply = client.get("/readyz")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "database_unavailable"
    assert reply.json()["error"]["retry"] is True
    assert client.get("/api/v1/health").json()["database"]["state"] == "unavailable"


def test_every_route_is_described(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert set(paths) >= {
        "/healthz",
        "/readyz",
        "/api/v1/openapi.json",
        "/api/v1/health",
        "/api/v1/invented",
        "/api/v1/invented/{number}",
        "/api/v1/invented-edit",
        "/api/v1/invented-fail",
    }
    assert set(paths["/api/v1/invented"]) == {"post"}
    [number] = paths["/api/v1/invented/{number}"]["get"]["parameters"]
    assert (number["name"], number["schema"]) == ("number", {"type": "integer"})


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({"origin": "http://localhost", "content-type": "application/json"}, 200, None),
        ({"content-type": "application/json"}, 403, "foreign_origin"),
        ({"origin": "null", "content-type": "application/json"}, 403, "foreign_origin"),
        (
            {"origin": "http://other.example", "content-type": "application/json"},
            403,
            "foreign_origin",
        ),
        (
            {"origin": "http://localhost:81", "content-type": "application/json"},
            403,
            "foreign_origin",
        ),
        ({"origin": "http://localhost", "content-type": "text/plain"}, 415, "not_json"),
        ({"origin": "http://localhost"}, 415, "not_json"),
    ],
)
def test_writes(client: TestClient, headers: dict, status: int, code: str | None) -> None:
    reply = client.post("/api/v1/invented", content='{"a": 1}', headers=headers)
    assert reply.status_code == status
    assert reply.json() == {"a": 1} if code is None else reply.json()["error"]["code"] == code


@pytest.mark.parametrize(
    ("host", "origin", "status"),
    [
        ("Viewer.EXAMPLE:80", "http://viewer.example", 200),
        ("viewer.example", "https://VIEWER.example:443", 200),
        ("[::1]:8090", "http://[::1]:8090", 200),
        ("viewer.example:80", "https://viewer.example", 403),
        ("viewer.example", "http://viewer.example:8090", 403),
        ("viewer.example", "http://viewer.example/path", 403),
        ("viewer.example", "http://[", 403),
    ],
)
def test_write_authority(client: TestClient, host: str, origin: str, status: int) -> None:
    reply = client.post("/api/v1/invented", json={}, headers={"host": host, "origin": origin})
    assert reply.status_code == status
    if status == 403:
        assert reply.json()["error"]["code"] == "foreign_origin"


def test_write_limit(client: TestClient) -> None:
    headers = {"origin": "http://localhost", "content-type": "application/json"}
    limit = 2 * 1024 * 1024
    body = b"{" + b" " * (limit - 2) + b"}"
    reply = client.post("/api/v1/changes", content=body + b" ", headers=headers)
    assert (reply.status_code, reply.json()["error"]["code"]) == (413, "too_large")

    async def pieces(extra: bool) -> AsyncIterator[bytes]:
        yield body[: limit // 2]
        yield body[limit // 2 :]
        if extra:
            yield b" "
            pytest.fail("The viewer kept reading after the limit.")

    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", headers=headers
        ) as browser:
            accepted = await browser.post("/api/v1/invented", content=pieces(False))
            assert (accepted.status_code, accepted.json()) == (200, {})
            # Undo takes no arguments, so its handler never asks for the body.
            return await browser.post("/api/v1/changes/undo", content=pieces(True))

    streamed = asyncio.run(send())
    assert (streamed.status_code, streamed.json()["error"]["code"]) == (413, "too_large")
    assert VIEWER_HEADERS.items() <= dict(streamed.headers).items()


@pytest.mark.parametrize(
    ("path", "host", "status", "code"),
    [
        ("/api/v1/none", "localhost", 404, "not_found"),
        ("/api/v1/invented", "localhost", 405, "method_not_allowed"),
        ("/api/v1/invented-edit", "localhost", 403, "read_only"),
        ("/api/v1/invented-fail", "localhost", 500, "internal"),
        ("/healthz", "other.example", 403, "host_not_allowed"),
        ("/healthz", "192.0.2.10:8090", 403, "host_not_allowed"),
    ],
)
def test_errors(client: TestClient, path: str, host: str, status: int, code: str) -> None:
    reply = client.get(path, headers={"host": host})
    assert reply.status_code == status
    assert set(reply.json()) == {"error"}
    assert set(reply.json()["error"]) == {"code", "message", "retry"}
    assert reply.json()["error"]["code"] == code
    assert "private marker" not in reply.text


def test_headers_match_the_page(client: TestClient) -> None:
    for path in ("/healthz", "/api/v1/none", "/api/v1/invented-fail"):
        reply = client.get(path, headers={"host": "viewer.example"})
        assert VIEWER_HEADERS.items() <= dict(reply.headers).items()


@contextmanager
def _serving(app) -> Generator[int]:
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        _until(lambda: server.started)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(20)


def _until(true, seconds: float = 8) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "gave up waiting"
        time.sleep(0.05)


def test_reads_against_a_database(postgres, tmp_path: Path, extra: None) -> None:
    from airsweeper import listen_search

    pg, dsn = postgres
    app = create_app(settings(tmp_path, dsn=dsn.read_text()))
    path = "/api/v1/invented/1"
    with TestClient(app, "http://localhost") as client:
        assert client.get("/readyz").json()["error"]["code"] == "wrong_schema"
        listen_search.initialise(pg)
        assert client.get("/readyz").json() == {"status": "ready"}

        write = client.get(path, params={"sql": "INSERT INTO budget VALUES('2025-01-01',1)"})
        assert write.json()["error"]["code"] == "database_error"
        assert pg.execute("SELECT count(*) FROM radio.budget").fetchone() == (0,)

        slow = client.get(path, params={"sql": "SELECT pg_sleep(20)", "seconds": 0.2})
        assert (slow.status_code, slow.json()["error"]["code"]) == (504, "too_slow")

    def sleeping() -> bool:
        return pg.execute(
            """SELECT EXISTS(SELECT FROM pg_stat_activity WHERE state='active'
            AND pid<>pg_backend_pid() AND query LIKE '%pg_sleep%')"""
        ).fetchone()[0]

    with _serving(app) as port:
        with socket.create_connection(("127.0.0.1", port)) as browser:
            browser.sendall(
                f"GET {path}?sql=SELECT%20pg_sleep(20) HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
            )
            _until(sleeping)
        _until(lambda: not sleeping(), 5)
        with socket.create_connection(("127.0.0.1", port)) as browser:
            browser.sendall(b"GET /readyz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert b"200 OK" in browser.recv(100)
