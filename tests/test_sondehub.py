"""Invented sonde frames at the gzip request boundary. Only loopback sockets are opened."""

import gzip
import json
from collections import deque
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from subprocess import CompletedProcess
from threading import Thread

import httpx
import numpy as np
import pytest

from airsweeper import cli, listen_sondes, listen_store, sondehub
from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut
from airsweeper.synth import sondes


@pytest.fixture
def positions(tmp_path, monkeypatch):
    rng = np.random.default_rng(5)
    iq = sondes.rs41(rng, 5)
    lat, lon = map(float, rng.random(2))
    telemetry = [
        {
            "type": "RS41-SGP",
            "id": "TEST1",
            "frame": frame,
            "datetime": f"2001-01-01T01:00:0{second}+01:00",
            "lat": lat,
            "lon": lon,
            "alt": 123 + second,
            "sats": 8,
            "aux": "invented private data",
            "uploader_position": [lat, lon, 123],
        }
        for second, frame in enumerate((7, 8, 9))
    ]

    def decoder(args, **kwargs):
        return CompletedProcess(
            args, 0, stdout=b"\n".join(json.dumps(r).encode() for r in telemetry)
        )

    monkeypatch.setattr(listen_sondes.subprocess, "run", decoder)
    cut = Cut(
        tmp_path / "absent",
        datetime(2001, 1, 1, tzinfo=UTC),
        48_000,
        403_000_000,
        48_000,
        "ci8",
        128,
        0,
        len(iq),
        (),
    )
    batch = decode_channel(cut, cut.centre, iq, "rs41", work=tmp_path)
    return [dict(row, recording=str(cut.data)) for row in batch.positions], (lat, lon)


def test_checked_frames_reach_mock_receiver(positions):
    rows, (lat, lon) = positions
    first = rows[0]
    decoded = first["decoded"]
    raw = decoded["telemetry"]
    excluded = [
        dict(first, mode="aprs"),
        dict(first, passed=False),
        dict(first, check="detector"),
        dict(first, decoder="general"),
        dict(first, latitude=0),
        dict(first, decoded=dict(decoded, telemetry=dict(raw, encrypted=True))),
        dict(first, decoded=dict(decoded, telemetry=dict(raw, type="RS41-fake"))),
        dict(first, decoded=dict(decoded, telemetry=dict(raw, datetime="2001-01-01T00:00:00"))),
        dict(first, decoded=dict(decoded, telemetry=dict(raw, alt=float("nan")))),
    ]
    received = []

    def receiver(request):
        assert request.method == "PUT"
        assert request.headers["content-type"] == "application/json"
        assert request.headers["content-encoding"] == "gzip"
        received.append(json.loads(gzip.decompress(request.content)))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(receiver)) as client:
        batches = sondehub.batches(
            [*excluded, *rows], enabled=True, uploader_callsign="TEST-STATION", batch_size=2
        )
        for batch in batches:
            client.put(
                "https://sondehub.invalid/sondes/telemetry",
                content=batch.body,
                headers=batch.headers,
            ).raise_for_status()
    assert [[f["frame"] for f in group] for group in received] == [[7, 8], [9]]
    frames = [frame for group in received for frame in group]
    for i, frame in enumerate(frames):
        assert set(frame) == {
            "software_name",
            "software_version",
            "uploader_callsign",
            "time_received",
            "datetime",
            "manufacturer",
            "type",
            "subtype",
            "serial",
            "frame",
            "lat",
            "lon",
            "alt",
            "frequency",
        }
        assert frame["software_name"] == "airsweeper"
        assert frame["uploader_callsign"] == "TEST-STATION"
        assert frame["manufacturer"] == "Vaisala"
        assert (frame["type"], frame["subtype"], frame["serial"]) == ("RS41", "RS41-SGP", "TEST1")
        assert frame["time_received"] == f"2001-01-01T00:00:0{i}.000000+00:00"
        assert frame["datetime"] == f"2001-01-01T00:00:0{i}.000000+00:00"
        assert (frame["lat"], frame["lon"], frame["alt"], frame["frequency"]) == (
            lat,
            lon,
            123 + i,
            403.0,
        )


def test_disabled_does_not_read_rows():
    def rows():
        pytest.fail("disabled integration read the source")
        yield {}

    assert list(sondehub.batches(rows(), uploader_callsign="TEST-STATION")) == []


def test_only_explicit_coarsened_receiver_position_is_included(positions):
    rows, _ = positions
    (batch,) = sondehub.batches(
        rows[:1],
        enabled=True,
        uploader_callsign="TEST-STATION",
        share_location=sondehub.ReceiverGrid(0.24, -0.66, 0.5),
    )
    (frame,) = json.loads(gzip.decompress(batch.body))
    assert batch.frames == 1
    assert frame["uploader_position"] == [0.0, -0.5, 0.0]
    with pytest.raises(ValueError, match="grid"):
        list(
            sondehub.batches(
                rows[:1],
                enabled=True,
                uploader_callsign="TEST-STATION",
                share_location=sondehub.ReceiverGrid(0.24, -0.66, 0.000001),
            )
        )


@pytest.mark.parametrize(
    ("mode", "subtype", "check", "manufacturer"),
    [
        ("dfm", "DFM09", "Hamming", "Graw"),
        ("m10", "M10", "Meteomodem checksum", "Meteomodem"),
        ("m20", "M20", "Meteomodem checksum", "Meteomodem"),
    ],
)
def test_harvest_position_envelopes(positions, mode, subtype, check, manufacturer):
    rows, _ = positions
    row = rows[0]
    decoded = row["decoded"]
    (batch,) = sondehub.batches(
        [
            dict(
                row,
                mode=mode,
                format=mode,
                decoder="packet-" + mode,
                check=check,
                decoded=dict(
                    decoded,
                    type=mode,
                    position_format=mode,
                    telemetry=dict(decoded["telemetry"], type=subtype),
                ),
            )
        ],
        enabled=True,
        uploader_callsign="TEST-STATION",
    )
    (frame,) = json.loads(gzip.decompress(batch.body))
    assert (frame["type"], frame["subtype"], frame["manufacturer"], frame["frame"]) == (
        mode.upper(),
        subtype,
        manufacturer,
        7,
    )


def test_local_command_retries_known_rejections_without_resending_accepted_frames(
    positions, tmp_path, capsys
):
    database, state, config = (tmp_path / name for name in ("listen.db", "state.db", "send.toml"))
    rows, _ = positions

    def store(*frames):
        with listen_store.run(database, {}) as (db, run):
            listen_store.write(db, run, tmp_path, [("positions", row) for row in frames])

    first, second, third = rows
    store(
        first,
        dict(first, sample_offset=first["sample_offset"] + 10),
        second,
        dict(first, mode="aprs", format="aprs"),
    )
    replies = deque([200, 429, 204, None])
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_PUT(self):
            frames = json.loads(
                gzip.decompress(self.rfile.read(int(self.headers["Content-Length"])))
            )
            received.append((self.path, self.headers["Content-Encoding"], frames))
            status = replies.popleft() if replies else 500
            if status is None:
                # Accept the request but lose the acknowledgement.
                self.close_connection = True
                return
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    args = ["integrations", "sondehub", "--database", str(database), "--state", str(state)]
    execute = [*args, "--config", str(config), "--execute"]
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            assert cli.main(args) == 0
            assert cli.main([*args, "--execute"]) == 1
            assert capsys.readouterr().out == "SondeHub disabled\n"
            settings = f"""[sondehub]
                enabled = true
                endpoint = "http://127.0.0.1:{server.server_port}/sondes/telemetry"
                uploader_callsign = "TEST-STATION"
                batch_size = 1
                [sondehub.receiver]
                latitude = 0.24
                longitude = -0.66
                degrees = 0.5
                """
            config.write_text(settings)
            preview = [*args, "--config", str(config)]
            for flags in ([], ["--dry-run"]):
                assert cli.main([*preview, *flags]) == 0
                assert capsys.readouterr().out == "SondeHub preview: 3 frames in 3 batches\n"
            for flags in (["--exec"], ["--dry-run", "--execute"]):
                with pytest.raises(SystemExit) as error:
                    cli.main([*preview, *flags])
                assert error.value.code == 2
            assert not state.exists() and not received

            assert cli.main(execute) == 0
            assert "sent: 2 frames in 2 batches" in capsys.readouterr().out
            assert [frames[0]["frame"] for _, _, frames in received] == [7, 8, 8]
            assert all("uploader_position" not in frames[0] for _, _, frames in received)
            assert received[1] == received[2]

            store(third)
            config.write_text(settings + "enabled = true\n")
            assert cli.main(execute) == 1
            assert "delivery status is unknown" in capsys.readouterr().err
            assert [frames[0]["frame"] for _, _, frames in received] == [7, 8, 8, 9]
            assert received[-1][2][0]["uploader_position"] == [0.0, -0.5, 0.0]
            assert cli.main(execute) == 1
            assert "unknown delivery status" in capsys.readouterr().err
            assert [frames[0]["frame"] for _, _, frames in received] == [7, 8, 8, 9]
            assert all(
                (path, encoding) == ("/sondes/telemetry", "gzip") for path, encoding, _ in received
            )
        finally:
            server.shutdown()
            worker.join(timeout=5)
