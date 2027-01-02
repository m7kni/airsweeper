"""Whole-band Iridium harvest planning and retention on invented drifting bursts."""

from __future__ import annotations

import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.harvest import decode
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

IBC = "IridiumBCMessage"
IRA = "IridiumRAMessage"
ITL = "IridiumSTLMessage"
CENTRE = 1_624_500_000
RATE = 1_000_000
SECONDS = 4.0
# Two carriers 400 kHz apart, each drifting 70 kHz (> one 41.667 kHz step).
LEFT = CENTRE - 200_000
RIGHT = CENTRE + 200_000
DRIFT = 70_000
FRAMES = {
    1_624_300_000: {
        "type": IBC,
        "timestamp": 70,
        "sv_id": 7,
        "beam_id": 11,
        "iri_time": 42,
    },
    1_624_700_000: {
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
    },
    1_624_400_000: {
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
    1_624_600_000: {
        "type": "IridiumMSMessage",
        "timestamp": 130,
        "pkt_csum_ok": True,
        "msg_ascii": "INVENTED",
        "msg_ric": 123,
        "fixederrs": 0,
    },
    1_624_200_000: {
        "type": "IridiumSYMessage",
        "timestamp": 200,
        "ft": 7,
        "lcw_ft": 0,
        "lcw_code": 0,
        "sv_id": 3,
        "beam_id": 4,
        "slot": 1,
    },
    # Outside the declared usable passband, though still inside the input rate.
    1_624_950_000: {"type": IBC, "timestamp": 80, "sv_id": 5, "beam_id": 6},
}


def _fake_tools(tmp_path, monkeypatch, frames=None):
    rows = FRAMES if frames is None else frames
    home = tmp_path / "home"
    home.mkdir()
    (home / "python3").symlink_to(sys.executable)
    log = tmp_path / "extractor.log"
    extractor = home / "iridium-extractor"
    extractor.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "import numpy as np\n"
        "assert Path.cwd().samefile(os.environ['HOME'])\n"
        "args = sys.argv[1:]\n"
        "assert '--offline' in args and args[args.index('-f') + 1] == 'cf32_le'\n"
        "rate = int(args[args.index('-r') + 1])\n"
        "centre = int(args[args.index('-c') + 1])\n"
        "iq = np.fromfile(args[-1], dtype='<c8')\n"
        f"with open({str(log)!r}, 'a') as out:\n"
        "    out.write(f'{iq.size} {rate} {centre}\\n')\n"
        f"for hz, row in {list(rows.items())!r}:\n"
        "    if abs(hz - centre) >= rate / 2:\n"
        "        continue\n"
        f"    bits = {'00110000001100001111001111' + '0' * 94 + '10' * 384!r} "
        f"if row['type'] == {ITL!r} else '0011'\n"
        "    print(f'RWA: invented 100 {hz} A:OK I:1 100% 1.0 444 [{bits}]')\n",
        encoding="utf-8",
    )
    extractor.chmod(0o700)
    parser = home / "parser.py"
    parser.write_text(
        "import json, sys\n"
        "kind = sys.argv[3]\n"
        "assert sys.argv[1:] == ['-e', '--filter', kind, '-o', 'json']\n"
        f"rows = {rows!r}\n"
        "for line in sys.stdin:\n"
        "    hz = int(line.split()[3])\n"
        "    if hz not in rows:\n"
        "        continue\n"
        "    row = dict(rows[hz], frequency=hz, payload='discard')\n"
        "    if row['type'] != kind:\n"
        "        continue\n"
        "    print(json.dumps(row))\n"
        "    print(json.dumps({**row, 'timestamp': 160, 'frequency': 123}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.setenv("IRIDIUM_PARSER", str(parser))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    decode.build.cache_clear()
    return log


@pytest.fixture
def fake_tools(tmp_path, monkeypatch):
    yield _fake_tools(tmp_path, monkeypatch)
    decode.build.cache_clear()


def test_whole_band_iridium_plan_harvest_and_listen(tmp_path, fake_tools, monkeypatch, capsys):
    folder = tmp_path / "recordings"
    generator = generators()["iridium"]
    places = [
        Placement(generator, LEFT, 20.0, drift_hz=DRIFT),
        Placement(generator, RIGHT, 20.0, drift_hz=DRIFT),
    ]
    iq = mix(places, CENTRE, RATE, SECONDS, np.random.default_rng(3))
    meta = write_scene(folder, "drift", iq, CENTRE, RATE)
    usable = meta.usable_hz or RATE

    assert main(["cluster-plan", str(folder)]) == 0
    captured = capsys.readouterr()
    (entry,) = [json.loads(line) for line in captured.out.splitlines()]
    assert entry["metadata"] == str(folder / "drift.sigmf-meta")
    assert entry["channels"] == [f"{CENTRE}:{usable}:packet-iridium"]

    listen_db = tmp_path / "listen.db"
    assert (
        main(
            [
                "listen",
                "1624.5",
                "--mode",
                "iridium",
                "--data",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--database",
                str(listen_db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(listen_db)) as db:
        listen_counts = tuple(
            db.execute(f"select count(*) from {table}").fetchone()[0]
            for table in ("messages", "positions", "observations")
        )
    assert listen_counts == (5, 1, 0)

    fake_tools.write_text("")
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        entry["channels"][0],
        str(folder / "drift.sigmf-meta"),
    ]
    assert main(args) == 0
    calls = [line.split() for line in fake_tools.read_text().splitlines()]
    assert calls == [[str(round(SECONDS * RATE)), str(RATE), str(CENTRE)]]

    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        rows = db.execute(
            "select variant, passed, check_kind, fields from messages "
            "where protocol='iridium' order by sample_offset"
        ).fetchall()
        assert {row[0] for row in rows} == {"IBC", "IRA", "ITL", "IMS", "ISY"}
        assert all(row[1] == 1 and row[2] for row in rows)
        frequencies = {
            variant: json.loads(fields)["decoded"]["burst_frequency_hz"]
            for variant, _, _, fields in rows
        }
        assert frequencies == {
            "IBC": 1_624_300_000,
            "IRA": 1_624_700_000,
            "ITL": 1_624_400_000,
            "IMS": 1_624_600_000,
            "ISY": 1_624_200_000,
        }
        assert "sv_id': 5" not in " ".join(row[3] for row in rows)
        positions = db.execute("select format, latitude, longitude from positions").fetchall()
        assert positions == [("iridium", 2.5, -4.0)]
        counts = tuple(
            db.execute(f"select count(*) from {table}").fetchone()[0]
            for table in ("messages", "positions", "observations")
        )
        assert counts[0] >= listen_counts[0]
        assert counts[1] >= listen_counts[1]
        assert counts[2] >= listen_counts[2]
        assert db.execute("select state from work").fetchall() == [("done",)]


def test_whole_band_iridium_keeps_same_timestamp_carriers(tmp_path, monkeypatch):
    frames = {
        LEFT: {"type": IBC, "timestamp": 100, "sv_id": 7, "beam_id": 11},
        RIGHT: {"type": IBC, "timestamp": 100, "sv_id": 9, "beam_id": 13},
    }
    _fake_tools(tmp_path, monkeypatch, frames)
    folder = tmp_path / "recordings"
    meta = write_scene(folder, "same-time", np.zeros(RATE * 2, np.complex64), CENTRE, RATE)
    usable = meta.usable_hz or RATE
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        f"{CENTRE}:{usable}:packet-iridium",
        str(folder / "same-time.sigmf-meta"),
    ]
    assert main(args) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        rows = db.execute(
            "select event_key, fields from messages where protocol='iridium'"
        ).fetchall()
        assert len(rows) == 2
        assert len({key for key, _ in rows}) == 2
        decoded = [json.loads(fields) for _, fields in rows]
        assert {row["decoded"]["sv_id"] for row in decoded} == {7, 9}
        assert {row["decoded"]["burst_frequency_hz"] for row in decoded} == {LEFT, RIGHT}
        assert {row["event_index"] for row in decoded} == {0, 1}
    decode.build.cache_clear()


def test_whole_band_iridium_chunks_resampling_and_annotations(tmp_path, monkeypatch):
    from airsweeper import listen_space
    from airsweeper.channel import Channel

    rate = 1_040_000
    seconds = 4.0
    frames = {
        LEFT: {"type": IBC, "timestamp": 100, "sv_id": 7, "beam_id": 11},
        RIGHT: {
            "type": IRA,
            "timestamp": 200,
            "ra_sat": 9,
            "ra_cell": 13,
            "ra_int": 7,
            "ra_ts": 1,
            "ra_bc_sb": 3,
            "ra_lat": 2.5,
            "ra_lon": -4.0,
            "ra_alt": 7140.0,
        },
    }
    log = _fake_tools(tmp_path, monkeypatch, frames)
    folder = tmp_path / "recordings"
    samples = round(rate * seconds)
    meta = write_scene(folder, "resampled", np.zeros(samples, dtype=np.complex64), CENTRE, rate)
    usable = meta.usable_hz or rate
    original_resample = listen_space.resample_poly
    sizes = []

    def record_resample(iq, up, down, *args, **kwargs):
        sizes.append(len(iq))
        return original_resample(iq, up, down, *args, **kwargs)

    monkeypatch.setattr(listen_space, "resample_poly", record_resample)
    original_envelope = Channel.envelope

    def guarded_envelope(self):
        if self.iq.size > 3_000_000:
            raise AssertionError("whole-recording envelope allocated")
        return original_envelope.__get__(self, Channel)

    monkeypatch.setattr(Channel, "envelope", property(guarded_envelope))
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        f"{CENTRE}:{usable}:packet-iridium",
        str(folder / "resampled.sigmf-meta"),
    ]
    assert main(args) == 0
    target = (rate + 499_999) // 500_000 * 500_000
    expected = (samples * target + rate - 1) // rate
    calls = [line.split() for line in log.read_text().splitlines()]
    assert calls == [[str(expected), str(target), str(CENTRE)]]
    assert sizes and max(sizes) < samples // 2
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute("select count(*) from messages where protocol='iridium'").fetchone() == (
            2,
        )
        assert db.execute("select format from positions").fetchall() == [("iridium",)]
    decode.build.cache_clear()


def test_whole_band_iridium_intervals_and_cache_replay(tmp_path, monkeypatch):
    frames = {
        LEFT: {"type": IBC, "timestamp": 100, "sv_id": 7, "beam_id": 11},
        RIGHT: {
            "type": IRA,
            "timestamp": 200,
            "ra_sat": 9,
            "ra_cell": 13,
            "ra_int": 7,
            "ra_ts": 1,
            "ra_bc_sb": 3,
            "ra_lat": 2.5,
            "ra_lon": -4.0,
            "ra_alt": 7140.0,
        },
    }
    log = _fake_tools(tmp_path, monkeypatch, frames)
    folder = tmp_path / "recordings"
    meta = write_scene(
        folder,
        "cache",
        np.zeros(RATE * round(SECONDS), dtype=np.complex64),
        CENTRE,
        RATE,
    )
    usable = meta.usable_hz or RATE
    path = folder / "cache.sigmf-meta"
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        f"{CENTRE}:{usable}:packet-iridium",
        str(path),
    ]
    assert main(args) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        records = db.execute(
            "select sample_offset, cut from intervals where path=? and hz=? and width=? "
            "order by sample_offset",
            (str(path), CENTRE, usable),
        ).fetchall()
        assert len(records) >= 2
        assert all(json.loads(cut).get("index_only") for _, cut in records)
    log.write_text("")
    assert main([*args, "--cache-type", "packet-iridium", "--cache-mb", "64", "--repeat"]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        cuts = [
            json.loads(cut)
            for (cut,) in db.execute(
                "select cut from intervals where path=? and hz=? and width=?",
                (str(path), CENTRE, usable),
            )
        ]
        assert cuts and all(cut.get("sigmf") for cut in cuts)
    path.unlink()
    (folder / meta.file).unlink()
    log.write_text("")
    assert main([*args, "--from-cache", "--repeat"]) == 0
    assert log.read_text().strip()
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute("select state from work").fetchall() == [("done",)]
        assert db.execute(
            "select count(*) from replays where decoder='packet-iridium'"
        ).fetchone() == (1,)
        assert (
            db.execute("select count(*) from messages where protocol='iridium'").fetchone()[0] >= 1
        )
    decode.build.cache_clear()
