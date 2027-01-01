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


@pytest.fixture
def fake_tools(tmp_path, monkeypatch):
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
        f"for hz, row in {list(FRAMES.items())!r}:\n"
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
        f"rows = {FRAMES!r}\n"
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
    yield log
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
