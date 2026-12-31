"""Synthetic clip catalogue to local CPU batch, pgvector search and the viewer API."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.config import load
from airsweeper.synth.scene import resample
from airsweeper.synth.waveforms import cut
from airsweeper.viewer import jobs, signal_embedding, waveforms
from airsweeper.viewer.settings import resolve
from tests.viewer.test_edits import world
from tests.viewer.test_media_catalogue import CENTRE, shelf
from tests.viewer.test_refresh import catch_up, on
from tests.viewer.test_signal import Bench, Cut, bench

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "world"]


def local_tools(folder: Path) -> Path:
    """Give the test its own offline tools, without installing a runtime."""
    source = Path("tools/waveform").absolute()
    model = folder / "tools"
    (model / ".venv/bin").mkdir(parents=True)
    (model / ".venv/bin/python").symlink_to(sys.executable)
    for name in ("waveform_cpu.py", "waveform.onnx.b64"):
        (model / name).symlink_to(source / name)
    return model


def _cpu(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if os.environ.get("TEST_WAVEFORM_CPU") == "1":
        return Path("tools/waveform").absolute()

    # Ordinary CI does not install the optional runtime. Stand in only for the CPU process.
    def run(command, *, input, **kwargs):
        offset = 8 + int.from_bytes(input[4:8], "little")
        patches = np.frombuffer(input[offset:], dtype="<f4").reshape(-1, 64, 128)
        pooled = np.maximum(patches - 0.65, 0).mean(axis=1)
        return subprocess.CompletedProcess(command, 0, stdout=b"WFV1" + pooled.tobytes())

    monkeypatch.setattr(signal_embedding, "subprocess", SimpleNamespace(run=run))
    return local_tools(folder)


def _signal(index: int, seed: int, profile: str, rate: int = 48000):
    iq = resample(cut(index, seed, profile), 48000, rate)
    return lambda t: iq[np.arange(t.size) % iq.size]


def test_similar_shapes(bench: Bench, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    db = bench.world
    hz = [CENTRE - 24000, CENTRE, CENTRE + 24000]
    shape = {"width_hz": 20000, "duration_s": 0.25, "snr_db": 25}
    bench.load(*[("", "observations", "unknown", f, i, shape) for i, f in enumerate(hz, 1)])
    catch_up(db)
    bench.set(
        Cut(1, 0.25, hz[0], 24000, 48000, wave=_signal(7, 3000, "reference")),
        Cut(2, 0.25, hz[1], 24000, 96000, wave=_signal(7, 3001, "shift", 96000)),
        Cut(3, 0.25, hz[2], 24000, 48000, wave=_signal(0, 3002, "reference")),
    )
    query = {"recording": bench.recording().hex, "key": bench.keys[f"{hz[0]} 1"]}
    url = "/unknown/similar"
    assert bench.get(url, 404, **query).json()["error"]["code"] == "waveforms_off"
    assert on(db, lambda pool: waveforms.index(pool, db.settings)) == (0, 0)
    directory = _cpu(db.folder, monkeypatch)
    with db.config.open("a") as file:
        file.write(f"[viewer.ml]\nwaveform_directory='{directory}'\n")
    db.settings = resolve(load(db.config).viewer, db.folder)
    db.browser()
    assert bench.get(url, 404, **query).json()["error"]["code"] == "no_waveform"
    monkeypatch.setattr(jobs, "settings", db.settings)
    on(db, waveforms.tick)
    assert on(db, lambda pool: waveforms.index(pool, db.settings)) == (0, 0)
    items = bench.get(url, 200, **query).json()["items"]
    assert [i["freq_hz"] for i in items] == hz[1:]
    assert set(items[0]) == {"key", "recording", "freq_hz", "t"}
    assert query in bench.get("/unknown").json()["waveforms"]
    db.pg.execute("UPDATE viewer_derived.signal_embedding SET space='previous'")
    bench.get(url, 404, **query)
    command = ["viewer", "waveforms", "--config", str(db.config)]
    assert cli.main(command) == cli.OK
    assert "indexed 3" in capsys.readouterr().out
    expected = "waveform-v1:" + signal_embedding.MODEL_HASH
    assert db.pg.execute(
        "SELECT space,vector_dims(vec),count(*) FROM viewer_derived.signal_embedding GROUP BY 1,2"
    ).fetchall() == [(expected, 132, 3)]
    assert cli.main(command) == cli.OK
    assert "indexed 0" in capsys.readouterr().out
    assert bench.get(url, 200, **query).json()["items"] == items
    db.pg.execute(
        "UPDATE viewer_derived.signal_embedding SET space='older' WHERE key=%s", (items[0]["key"],)
    )
    assert bench.get(url, 200, **query).json()["items"] == items[1:]
    db.pg.execute("UPDATE viewer_derived.clip SET state='missing' WHERE centre_hz=%s", (hz[2],))
    assert bench.get(url, 200, **query).json()["items"] == []
    db.pg.execute(
        "DELETE FROM viewer_derived.unknown_signal WHERE recording=%s", (bench.recording(),)
    )
    assert db.pg.execute("SELECT count(*) FROM viewer_derived.signal_embedding").fetchone() == (0,)


def test_unavailable_cut_and_failed_inference(bench: Bench) -> None:
    db = bench.world
    shape = {"width_hz": 6000, "duration_s": 0.25, "snr_db": 25}
    bench.load(("", "observations", "unknown", CENTRE, 1, shape))
    catch_up(db)
    bench.set(Cut(1, 0.25, rate=48000, wave=_signal(7, 3100, "reference")))
    with db.config.open("a") as file:
        file.write(f"[viewer.ml]\nwaveform_directory='{local_tools(db.folder)}'\n")
    db.settings = resolve(load(db.config).viewer, db.folder)
    with pytest.raises(ValueError, match="inference failed"):
        asyncio.run(waveforms.rebuild(db.settings))
    assert db.pg.execute("SELECT count(*) FROM viewer_derived.signal_embedding").fetchone() == (0,)
    db.pg.execute("UPDATE viewer_derived.clip SET state='missing'")
    assert on(db, lambda pool: waveforms.index(pool, db.settings)) == (1, 0)
    assert on(db, lambda pool: waveforms.index(pool, db.settings)) == (0, 0)
    assert bench.get("/unknown").json()["waveforms"] == []


def test_missing_runtime_leaves_viewer_available(bench: Bench) -> None:
    db = bench.world
    with db.config.open("a") as file:
        file.write("[viewer.ml]\nwaveform_directory='absent'\n")
    db.settings = resolve(load(db.config).viewer, db.folder)
    db.browser()
    assert "setup-waveform" in bench.get("/unknown").json()["waveform_error"]
    assert on(db, lambda pool: waveforms.index(pool, db.settings)) == (0, 0)
