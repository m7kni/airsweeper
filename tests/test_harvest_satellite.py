"""Generated downlinks with known drift through the public harvest command."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import numpy as np
import pytest

from airsweeper import listen_space
from airsweeper.cli import main
from airsweeper.harvest import decode
from airsweeper.synth.scene import write_scene


@pytest.mark.parametrize("embedded", [False, True])
def test_doppler_harvest(tmp_path, monkeypatch, embedded):
    rate = 200000
    centre = 435000000
    curve = np.linspace(3700, -3200, 8)
    t = np.arange(9 * rate) / rate
    hz = np.interp(t - 1, np.arange(len(curve)), curve)
    x = np.exp(2j * np.pi * np.cumsum(hz / rate)).astype("c8")
    meta = write_scene(tmp_path, "example", x, centre, rate)
    link = {
        "start": 1,
        "end": 8,
        "hz": centre,
        "mode": "sat-telemetry",
        "norad": 123,
        "doppler_hz": curve.tolist(),
    }
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    if embedded:
        path = tmp_path / "example.sigmf-meta"
        doc = json.loads(path.read_bytes())
        doc["global"]["airsweeper:passes"] = [link]
        path.write_text(json.dumps(doc))
    else:
        manifest = tmp_path / "passes.json"
        manifest.write_text(json.dumps({str(tmp_path / meta.file): [link]}))
        monkeypatch.setenv("AIRSWEEPER_PASSES", str(manifest))
    decode.build.cache_clear()
    seen = []

    def read(iq, fs, mode, **args):
        seen.append((len(iq), fs, mode, args, abs(np.mean(iq)) / np.mean(np.abs(iq))))
        yield 0.5, "synthetic check", {"type": mode}
        yield 0.7, "synthetic check", {"encrypted": True}

    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    monkeypatch.setattr(listen_space, "read", read)
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--cache-type",
        "packet-sat-telemetry",
        "--cache-mb",
        "8",
        "--channel",
        f"{centre}:48000:packet-sat-telemetry",
        str(tmp_path / "example.sigmf-meta"),
    ]
    assert main(args) == 0
    assert len(seen) == 1
    assert seen[0][:-1] == (7 * 64000, 64000, "sat-telemetry", {"centre": centre, "norad": 123})
    assert seen[0][-1] > 0.99
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        stored = [
            json.loads(row[0]) for row in db.execute("select fields from messages").fetchall()
        ]
        assert len(stored) == 2
        item = next(row for row in stored if not row["decoded"].get("encrypted"))
        protected = next(row for row in stored if row["decoded"].get("encrypted"))
        assert protected["decoded"] == {"encrypted": True}
        assert protected["sample_offset"] == round(1.7 * rate)
        assert item["sample_offset"] == round(1.5 * rate)
        assert item["decoded"]["predicted_norad"] == 123
        cuts = [
            json.loads(r[0]) for r in db.execute("select cut from intervals order by sample_offset")
        ]
        assert len(cuts) >= 2 and all(cut.get("sigmf") for cut in cuts)
        assert cuts[0]["passes"] == [link]
    (tmp_path / "example.sigmf-meta").unlink()
    (tmp_path / meta.file).unlink()
    seen.clear()
    assert main([*args, "--from-cache", "--repeat"]) == 0
    assert len(seen) == 1 and seen[0][0] == 7 * 64000 and seen[0][-1] > 0.99
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    decode.build.cache_clear()
    seen.clear()
    assert (
        main(
            [
                "backfill",
                "--reader",
                "packet-sat-telemetry",
                "--kind",
                "signal",
                "--read-from",
                "cache",
                "--data",
                str(tmp_path),
                "--apply",
            ]
        )
        == 0
    )
    # Removing a manifest changes the reader build. Embedded passes are
    # already complete and must not be processed a third time.
    if embedded:
        assert not seen
    else:
        assert len(seen) == 1 and seen[0][0] == 7 * 64000 and seen[0][-1] > 0.99
    # A checked packet covered the first burst and its protected header stays
    # as metadata. Replaying the remaining signals needs its samples, but
    # cannot replace either earlier row.
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute(
            "select sample_offset from messages order by sample_offset"
        ).fetchall() == [
            (round(1.5 * rate),),
            (round(1.7 * rate),),
        ]
    decode.build.cache_clear()


def test_hrpt_doppler_route(tmp_path, monkeypatch):
    """A partial pass reaches the weather reader at 6 MS/s after drift removal."""
    centre = 1700000000
    rate = 8000000
    t = np.arange(rate // 5) / rate
    # Integral of the linear prediction from +3000 Hz to -1000 Hz in one second.
    iq = np.exp(2j * np.pi * (3000 * t - 2000 * t**2)).astype("c8")
    write_scene(tmp_path, "weather", iq, centre, rate)
    path = tmp_path / "weather.sigmf-meta"
    doc = json.loads(path.read_bytes())
    doc["global"]["airsweeper:passes"] = [
        {
            "start": 0,
            "end": 1,
            "hz": centre,
            "mode": "hrpt",
            "norad": 123,
            "doppler_hz": [3000, -1000],
        }
    ]
    path.write_text(json.dumps(doc))
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    seen = []

    def read(samples, fs, mode, **context):
        seen.append((mode, fs, context.get("norad"), abs(samples.mean()) / np.mean(abs(samples))))
        yield 0.05, "synthetic check", {"type": mode}

    monkeypatch.setattr(listen_space, "read", read)
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        f"{centre}:3000000:packet-hrpt",
        str(path),
    ]
    assert main(args) == 0
    assert len(seen) == 1 and seen[0][2] == 123, "HRPT pass not routed"
    assert seen[0][:2] == ("hrpt", 6000000)
    assert seen[0][3] > 0.99
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        [(fields,)] = db.execute("select fields from messages").fetchall()
        assert json.loads(fields)["decoded"]["predicted_norad"] == 123


def test_saved_no_original_or_pass(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from airsweeper.harvest.satellite import routes
    from airsweeper.harvest.stream import Tuning

    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    request = decode.Request(Tuning(435000000, 48000), "packet-sat-telemetry", 1)
    work = SimpleNamespace(
        requests=(request,),
        path=tmp_path / "gone.sigmf-meta",
        meta=SimpleNamespace(file="gone.sigmf-data"),
        saved=({"start": 0},),
    )
    assert routes(work) == {}
    link = {
        "mode": "sat-telemetry",
        "hz": 435000000,
        "norad": 123,
        "start": 0,
        "end": 1,
        "doppler_hz": [-10, -20],
    }
    manifest = tmp_path / "links.json"
    manifest.write_text(json.dumps({str(tmp_path / "gone.sigmf-data"): [link]}))
    monkeypatch.setenv("AIRSWEEPER_PASSES", str(manifest))
    assert routes(work) == {request: [link]}


def test_untracked_iridium_tuning(tmp_path, monkeypatch):
    from airsweeper import listen_itl

    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    centre = listen_itl.CENTRE
    write_scene(tmp_path, "simplex", np.ones(50000, dtype="c8"), centre, 200000)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    calls = []

    def run(args, work, *data):
        calls.append(args)
        return b""

    monkeypatch.setattr(listen_space, "_run", run)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{centre}:48000:packet-iridium",
                str(tmp_path / "simplex.sigmf-meta"),
            ]
        )
        == 0
    )
    assert calls[0][0] == "iridium-extractor"
    assert calls[0][calls[0].index("-c") + 1] == str(centre - 100000)
    assert "-b" in calls[0]
