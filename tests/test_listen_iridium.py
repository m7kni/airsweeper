"""Read invented SigMF scenes through listen and stand-ins for the two supplied tools."""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.synth import scene
from airsweeper.synth.base import Generator

IBC = "IridiumBCMessage"
IRA = "IridiumRAMessage"
ITL = "IridiumSTLMessage"
# Invented frames at plausible carriers, with two co-timed broadcast frames.
FRAMES = {
    1618450000: {"type": IBC, "timestamp": 70, "sv_id": 7, "beam_id": 11, "iri_time": 42},
    1624500000: {"type": IBC, "timestamp": 70, "sv_id": 8, "beam_id": 12, "slot": 1},
    1626270833: {
        "type": IRA,
        "timestamp": 100,
        "ra_sat": 9,
        "ra_cell": 13,
        "ra_int": 7,
        "ra_ts": 1,
        "ra_bc_sb": 3,
        "ra_lat": 2.5,
        "ra_lon": -4.0,
        "ra_alt": 7140.0,
        "paging": ["discard"],
    },
    1626104167: {
        "type": ITL,
        "timestamp": 120,
        "itl_version": 2,
        "fixederrs": 0,
        "uplink": 0,
        "symbols": 444,
        "plane": 2,
        "sat": "S04",
        "mt": "M01",
        "msg": [2, 3, 4],
    },
}


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    (tmp_path / "python3").symlink_to(sys.executable)
    extractor = tmp_path / "iridium-extractor"
    extractor.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "import numpy as np\n"
        "assert Path.cwd().samefile(os.environ['HOME'])\n"
        "args = sys.argv[1:]\n"
        "assert '--offline' in args and args[args.index('-f') + 1] == 'cf32_le'\n"
        "rate = int(args[args.index('-r') + 1])\n"
        "assert rate % 500000 == 0\n"
        "centre = int(args[args.index('-c') + 1])\n"
        "iq = np.fromfile(args[-1], dtype='<c8')\n"
        "n = np.arange(iq.size)\n"
        "print('discard tool diagnostic', file=sys.stderr)\n"
        f"for hz, kind in {[(hz, row['type']) for hz, row in FRAMES.items()]!r}:\n"
        "    if abs(hz - centre) >= rate / 2: continue\n"
        "    carrier = np.exp(-2j * np.pi * (hz - centre) * n / rate)\n"
        "    if abs(np.mean(iq * carrier)) < 0.001: continue\n"
        f"    bits = {'00110000001100001111001111' + '0' * 94 + '10' * 384!r}"
        f" if kind == {ITL!r} else '0011'\n"
        "    print(f'RWA: invented 100 {hz} A:OK I:1 100% 1.0 444 [{bits}]')\n",
        encoding="utf-8",
    )
    extractor.chmod(0o700)
    parser = tmp_path / "parser.py"
    monkeypatch.setenv("IRIDIUM_PARSER", str(parser))

    def install_parser(malformed=None):
        parser.write_text(
            "import json, sys\n"
            "kind = sys.argv[3]\n"
            "assert sys.argv[1:] == ['-e', '--filter', kind, '-o', 'json']\n"
            f"assert kind in {(IBC, IRA, ITL, 'IridiumMSMessage', 'IridiumMSGMessage', 'IridiumSYMessage')!r}\n"
            f"rows = {FRAMES!r}\n"
            "for line in sys.stdin:\n"
            "    hz = int(line.split()[3])\n"
            "    row = dict(rows[hz], frequency=hz, payload='discard')\n"
            "    if row['type'] != kind: continue\n"
            "    print(json.dumps(row))\n"
            "    print(json.dumps({**row, 'payload': 'discard duplicate'}))\n"
            "    print(json.dumps({**row, 'timestamp': 130, 'type': 'IridiumMSMessage'}))\n"
            "    print(json.dumps({**row, 'timestamp': 140, 'protected': True}))\n"
            "    print(json.dumps({**row, 'timestamp': 145, 'uplink': 1}))\n"
            "    print(json.dumps({**row, 'timestamp': 150, 'fixederrs': 1}))\n"
            "    print(json.dumps({**row, 'timestamp': 160, 'frequency': 123}))\n"
            "    print(json.dumps({**row, 'timestamp': 1000}))\n"
            f"    if kind == {ITL!r}:\n"
            "        print(json.dumps({**row, 'timestamp': 170, 'msg': 'bad'}))\n"
            "        print(json.dumps({**row, 'timestamp': 180, 'mt': 'discard'}))\n"
            + (f"    if kind == {ITL!r}: print({malformed!r})\n" if malformed else ""),
            encoding="utf-8",
        )

    return install_parser


def _saved_signal(tmp_path, rate, centre, frequencies):
    generator = Generator(
        "test tone", 200000, 40000, (0, 0), lambda _rng, s: np.ones(round(s * 200000), "c8")
    )
    # A test-only routing probe, not a radio decoder fixture. Use 15 dB SNR in
    # 40 kHz at each carrier, and the same seeded noise with no carriers as a control.
    iq = scene.mix(
        [scene.Placement(generator, hz, 15) for hz in frequencies],
        centre,
        rate,
        0.2,
        np.random.default_rng(71),
        noise_rms=0.05,
        tilt_db=0,
    )
    return scene.write_scene(tmp_path / "recordings", "invented", iq, centre, rate, usable_hz=rate)


def _listen(tmp_path, anchors):
    db = tmp_path / "listen.db"
    status = main(
        [
            "listen",
            *anchors,
            "--mode",
            "iridium",
            "--data",
            str(tmp_path),
            "--out",
            str(tmp_path / "out"),
            "--database",
            str(db),
            "--save-data",
        ]
    )
    with closing(sqlite3.connect(db)) as conn:
        messages = [
            (datetime.fromisoformat(stamp), json.loads(fields)["decoded"])
            for stamp, fields in conn.execute(
                "SELECT utc,fields FROM messages WHERE protocol='iridium' "
                "AND id NOT IN (SELECT message FROM positions)"
            )
        ]
        positions = [
            (sample, check, json.loads(fields)["decoded"])
            for sample, check, fields in conn.execute(
                "SELECT m.sample_offset,m.check_kind,m.fields FROM messages m "
                "JOIN positions p ON p.message=m.id WHERE m.protocol='iridium'"
            )
        ]
        observations = [
            (sample, json.loads(fields)["decoded"])
            for sample, fields in conn.execute("SELECT sample_offset,fields FROM observations")
        ]
        assert not conn.execute("SELECT 1 FROM calls").fetchall()
    return (
        status,
        sorted(messages, key=lambda row: (row[0], row[1].get("sv_id", -1))),
        sorted(positions, key=lambda row: (row[0], row[2].get("sv_id", -1))),
        observations,
    )


@pytest.mark.parametrize("case", ["wide", "simplex", "noise", "malformed"])
def test_iridium_saved_band(tmp_path, tools, case):
    if case == "simplex":
        rate, centre = 400000, 1626200000
        anchors = ["1626.27"]
        frequencies = [hz for hz in FRAMES if abs(hz - centre) < rate / 2]
    else:
        rate, centre = 10000000, 1622000000
        anchors = ["1624.5", "1626.27"]
        frequencies = [] if case == "noise" else list(FRAMES)
    tools("not JSON: discard" if case == "malformed" else None)
    _saved_signal(tmp_path, rate, centre, frequencies)
    status, messages, positions, observations = _listen(tmp_path, anchors)

    if case in ("noise", "malformed"):
        assert status == int(case == "malformed")
        assert not messages and not positions and not observations
        return
    assert status == 0
    expected = [
        *[(datetime.fromisoformat("2026-01-01T00:00:00.070Z"), "IBC")]
        * (2 if case == "wide" else 0),
        (datetime.fromisoformat("2026-01-01T00:00:00.120Z"), "ITL"),
        (datetime.fromisoformat("2026-01-01T00:00:00.150Z"), "ITL"),
    ]
    if case == "wide":
        expected = [
            *[(datetime.fromisoformat("2026-01-01T00:00:00.070Z"), "IBC")] * 2,
            *[(datetime.fromisoformat("2026-01-01T00:00:00.120Z"), "ITL")],
            *[(datetime.fromisoformat("2026-01-01T00:00:00.150Z"), "IBC")] * 2,
            (datetime.fromisoformat("2026-01-01T00:00:00.150Z"), "ITL"),
        ]
    assert sorted((stamp, row["variant"]) for stamp, row in messages) == expected
    if case == "wide":
        assert sorted(row["beam_id"] for _, row in messages if row["variant"] == "IBC") == [
            11,
            11,
            12,
            12,
        ]
    assert next(row for _, row in messages if row["variant"] == "ITL")["msg"] == [2, 3, 4]
    assert [(sample, check) for sample, check, _ in positions] == [
        (rate // 10, "IRA BCH and parity"),
        (rate * 15 // 100, "IRA BCH and parity"),
    ]
    alert = positions[0][2]
    assert (alert["sv_id"], alert["beam_id"], alert["geocentric_radius_km"]) == (9, 13, 7140.0)
    assert {"payload", "paging", "frame_hex"}.isdisjoint(alert)
    assert all("payload" not in row for _, row in messages)
    assert not observations
    assert _listen(tmp_path, anchors[::-1]) == (status, messages, positions, observations)


@pytest.mark.parametrize("case", ["wide", "simplex", "noise", "malformed"])
def test_iridium_band_reader(tmp_path, tools, case):
    from airsweeper.listen import decode_channel
    from airsweeper.listen.bank import extract_band
    from airsweeper.listen.recordings import Cut
    from airsweeper.listen_readers import ReaderError

    if case == "simplex":
        rate, centre = 400000, 1626200000
        frequencies = [1626104167, 1626270833]
    else:
        rate, centre = 10000000, 1622000000
        frequencies = [] if case == "noise" else list(FRAMES)
    tools("not JSON: discard" if case == "malformed" else None)
    info = _saved_signal(tmp_path, rate, centre, frequencies)
    cut = Cut(
        tmp_path / "recordings" / info.file,
        datetime.fromisoformat(info.start),
        rate,
        centre,
        rate,
        info.format,
        info.full_scale or 1,
        0,
        info.samples,
        (),
    )
    path = extract_band(cut, tmp_path)
    iq = np.memmap(path, dtype="c8", mode="r")
    if case == "malformed":
        with pytest.raises(ReaderError, match="invalid iridium parser output"):
            decode_channel(cut, centre, iq, "iridium", work=tmp_path, iridium_band=True)
        return
    batch = decode_channel(cut, centre, iq, "iridium", work=tmp_path, iridium_band=True)
    expected_messages = (
        []
        if not frequencies
        else [
            (rate * 12 // 100, 0, "ITL access, header and PRS", 1626104167),
            (rate * 15 // 100, 0, "ITL access, header and PRS", 1626104167),
        ]
    )
    expected_positions = (
        []
        if not frequencies
        else [
            (rate // 10, 0, "IRA BCH and parity", 1626270833),
            (rate * 15 // 100, 0, "IRA BCH and parity", 1626270833),
        ]
    )
    if case == "wide":
        expected_positions[1] = (
            rate * 15 // 100,
            3,
            "IRA BCH and parity",
            1626270833,
        )
        expected_messages[-1] = (
            rate * 15 // 100,
            2,
            "ITL access, header and PRS",
            1626104167,
        )
        expected_messages = [
            *[
                (rate * 7 // 100, i, "IBC BCH and parity", hz)
                for i, hz in enumerate((1618450000, 1624500000))
            ],
            *expected_messages,
            *[
                (rate * 15 // 100, i, "IBC BCH and parity", hz)
                for i, hz in enumerate((1618450000, 1624500000))
            ],
        ]
        expected_messages.sort()
    elif frequencies:
        expected_positions[1] = (
            rate * 15 // 100,
            1,
            "IRA BCH and parity",
            1626270833,
        )
    assert not batch.calls and not batch.observations
    assert (
        sorted(
            (
                row["sample_offset"],
                row["event_index"],
                row["check"],
                row["decoded"]["burst_frequency_hz"],
            )
            for row in batch.messages
        )
        == expected_messages
    )
    assert (
        sorted(
            (
                row["sample_offset"],
                row["event_index"],
                row["check"],
                row["decoded"]["burst_frequency_hz"],
            )
            for row in batch.positions
        )
        == expected_positions
    )
