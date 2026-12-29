"""Local live sockets use the viewer's normal grants and allowance."""

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from airsweeper.config import ConfigError, Viewer, load
from airsweeper.live.waterfall import decode_frame
from airsweeper.viewer import access, auth, create_app, settings
from tests.live.programs import Bench
from tests.viewer.test_app import NOWHERE
from tests.viewer.test_auth_http import ORIGIN, PROXY, _client


@pytest.mark.parametrize(
    "listen, service", [("0.0.0.0", "localhost"), ("127.0.0.1", "example.invalid")]
)
def test_streams_need_local_services(tmp_path: Path, listen: str, service: str):
    raw = Viewer(
        read_dsn_file="read.dsn", listen=listen, live=f"http://{service}", live_streams=True
    )
    with pytest.raises(ConfigError, match="loopback"):
        settings.resolve(raw, tmp_path)


def test_continuous_outputs_through_viewer(tmp_path: Path) -> None:
    """The real synthetic driver, live HTTP streams and viewer grants in one run."""
    bench = Bench(tmp_path)
    try:
        service = bench.program("live", "--data", str(bench.folder.root), module="airsweeper")
        bench.ready(service)
        dsn = tmp_path / "read.dsn"
        dsn.touch(mode=0o600)
        dsn.write_text(NOWHERE)
        path = tmp_path / "viewer.toml"
        path.write_text(
            "[viewer]\nread_dsn_file = 'read.dsn'\nlive_streams = true\n"
            f"live = 'http://127.0.0.1:{bench.port}'\n" + PROXY
        )
        app = create_app(settings.resolve(load(path).viewer, tmp_path, auth_supported=True))
        root = "/api/v1/live/radios/a"
        sockets = "ws://localhost" + root
        with _client(app) as page:
            page.headers.update(ORIGIN | {"X-Viewer": "guest"})
            for endpoint in ("waterfall", "audio"):
                with (
                    pytest.raises(WebSocketDisconnect),
                    page.websocket_connect(f"{sockets}/{endpoint}"),
                ):
                    pytest.fail("reader may not open live streams")
            assert page.get(root + "/sound").status_code == 403
            page.headers["X-Viewer"] = "operator"
            for slot in (0, 1):
                body = {"hz": 113_600_000 + 100 * slot, "mode": "cw", "slot": slot}
                reply = page.post(root + "/tune", json=body)
                assert reply.status_code == 200, reply.text
            with (
                page.websocket_connect(sockets + "/waterfall") as rows,
                page.websocket_connect(sockets + "/audio") as sound,
            ):
                first = decode_frame(rows.receive_bytes())
                assert first.centre_hz == reply.json()["centre_hz"]
                assert max(first.peak) > 215
                recording = page.post(root + "/record", json={"seconds": 10})
                assert recording.status_code == 200, recording.text
                name = recording.json()["recording"]["id"]
                packets = [sound.receive_bytes() for _ in range(12)]
                assert {packet[0] for packet in packets if any(packet[5:])} == {0, 1}
                assert all(
                    len(packet) == 645 and int.from_bytes(packet[1:5], "little") == 16000
                    for packet in packets
                )
                # Count delivered rows, not sequence numbers: a slow viewer can drop rows.
                during = decode_frame(rows.receive_bytes())
                assert during.sequence > first.sequence
                # Drain the synthetic driver's initial half-second of read-ahead first.
                for _ in range(16):
                    during = decode_frame(rows.receive_bytes())
                started = time.monotonic()
                intervals = 32
                for _ in range(intervals):
                    row = decode_frame(rows.receive_bytes())
                    assert row.sequence > during.sequence
                    assert row.centre_hz == first.centre_hz and row.peak and row.mean
                    during = row
                elapsed = time.monotonic() - started
                fps = intervals / elapsed
                print(f"Viewer waterfall: {intervals} intervals in {elapsed:.3f}s, {fps:.2f} fps")
                assert fps >= 10
                stopped = page.post(f"/api/v1/live/recordings/{name}/stop", json={})
                assert stopped.json()["recording"]["state"] == "partial"
                assert decode_frame(rows.receive_bytes()).sequence > during.sequence
                assert any(sound.receive_bytes()[5:])
                assert page.post(root + "/release", json={}).json()["state"] == "free"
                # Drain queued frames and observe the service ending both streams
                # before TestClient cancels the socket tasks on context exit.
                for stream in (rows, sound):
                    for _ in range(500):
                        message = stream.receive()
                        if message["type"] == "websocket.close":
                            assert message["code"] == 1000
                            break
                    else:
                        pytest.fail("live stream continued after release")
    finally:
        bench.end()


@pytest.mark.parametrize("stream_name", ["waterfall", "audio"])
def test_socket_policy(tmp_path: Path, stream_name: str):
    policy = auth.resolve(
        {
            "mode": "proxy",
            "trusted_proxy": "127.0.0.1/32",
            "identity_header": "X-Grant",
            "identities": {"full": "owner", "limited": "reader"},
        },
        listen="127.0.0.1",
        base=tmp_path,
    )

    async def stream(scope, receive, send):
        socket = WebSocket(scope, receive, send)
        await socket.accept()
        await socket.send_bytes(b"row")
        await socket.close()

    path = f"ws://localhost/api/v1/live/radios/A/{stream_name}"
    origin = "http://localhost"
    owner = {"origin": origin, "X-Grant": "full"}
    for enabled in (False, True):
        app = access.Access(stream, policy, {"live": 1}, live_streams=enabled)
        page = TestClient(app, base_url=origin, client=("127.0.0.1", 50000))
        for headers in (
            {"origin": origin},
            owner | {"X-Grant": "limited"},
            owner | {"origin": "null"},
        ):
            with pytest.raises(WebSocketDisconnect), page.websocket_connect(path, headers=headers):
                pytest.fail("unapproved socket accepted")
        if enabled:
            with page.websocket_connect(path, headers=owner) as socket:
                assert socket.receive_bytes() == b"row"

            async def limited(app=app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=origin
                ) as client:
                    assert (await client.get("/api/v1/live", headers=owner)).status_code == 429

            asyncio.run(limited())
        with pytest.raises(WebSocketDisconnect), page.websocket_connect(path, headers=owner):
            pytest.fail("disabled or over quota socket accepted")
