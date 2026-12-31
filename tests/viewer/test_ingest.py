"""Run the batch service against an invented station and a disposable search copy."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper.harvest import cluster, ingest
from airsweeper.synth.scene import mix, write_scene

pytest_plugins = ["tests.test_listen_search"]


def test_resume_ingest(postgres, tmp_path, monkeypatch, capsys):
    pg, dsn = postgres
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    source = tmp_path / "source"
    state = tmp_path / "state"
    results = tmp_path / "results"
    results.mkdir()
    source.mkdir()
    cfg = {
        "node": "first",
        "release": "one",
        "dsn_file": str(dsn),
        "plan": str(tmp_path / "unused"),
        "results": str(results),
        "spool": str(tmp_path / "spool"),
        "workers": 1,
        "threads": 1,
        "budget_mib": 1024,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 8,
    }
    settings = tmp_path / "template"
    settings.write_text(json.dumps(cfg))
    args = [
        str(settings),
        str(source),
        str(state),
        "--reader",
        "observe",
        "--channel",
        "200000000:15000:observe",
    ]
    rng = np.random.default_rng(6)
    for name in ("a", "b", "c"):
        write_scene(source, name, mix([], 200000000, 192000, 1, rng), 200000000, 192000)
    original = {p: p.read_bytes() for p in source.iterdir()}
    pending = source / "c.sigmf-meta"
    pending.rename(tmp_path / "draft")

    # Planning may repeat until a batch has a durable identity. No queue
    # becomes visible before then.
    save = ingest.progress.write

    def stop_before_publish(path, value):
        if path.name == "active.json":
            raise KeyboardInterrupt
        save(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(ingest.progress, "write", stop_before_publish)
        with pytest.raises(KeyboardInterrupt):
            ingest.main(args)
    assert not (state / "active.json").exists()
    assert not list(results.iterdir())

    # Interrupt the actual commands after their commits, before local bookkeeping.
    command = cluster.command

    def interrupt(argv):
        command(argv)
        if argv[1] == _stage:
            raise KeyboardInterrupt

    monkeypatch.setattr(cluster, "command", interrupt)
    for _stage in ("seed", "resume", "run"):
        with pytest.raises(KeyboardInterrupt):
            ingest.main(args)
    assert pg.execute("SELECT state,loaded FROM radio.harvest_job").fetchall() == [("done", None)]
    [bundle] = results.glob("*/*/*/harvest.db")
    good = bundle.read_bytes()
    bundle.write_bytes(b"damaged")
    assert ingest.main(args) == 1
    assert "digest mismatch" in capsys.readouterr().err
    assert pg.execute("SELECT state,loaded FROM radio.harvest_job").fetchall() == [("done", None)]
    bundle.write_bytes(good)
    for _stage in ("verify", "load", "finalise"):
        with pytest.raises(KeyboardInterrupt):
            ingest.main(args)
    _stage = "seed"
    with pytest.raises(KeyboardInterrupt):
        ingest.main(args)
    assert pg.execute(
        "SELECT state,loaded IS NOT NULL FROM radio.harvest_job ORDER BY state"
    ).fetchall() == [("done", True), ("ready", False)]
    monkeypatch.setattr(cluster, "command", command)
    assert ingest.main(args) == 0

    def published():
        return [
            (Path(path).name, key, loaded)
            for path, key, loaded in pg.execute("""
           SELECT r.path,s.source,j.loaded FROM radio.recording r
           JOIN radio.harvest_source s ON s.recording_id=r.id
           JOIN radio.harvest_job j ON j.digest=s.digest ORDER BY r.path""")
        ]

    first = published()
    assert [row[0] for row in first] == ["a.sigmf-data", "b.sigmf-data"]
    assert all(row[2] for row in first)
    assert ingest.main(args) == 0
    assert published() == first
    (tmp_path / "draft").rename(pending)
    assert ingest.main(args) == 0
    latest = published()
    assert latest[:2] == first
    assert [row[0] for row in latest[2:]] == ["c.sigmf-data"]
    assert {p: p.read_bytes() for p in source.iterdir()} == original

    settings.write_text(json.dumps(cfg | {"release": "two"}))

    def wait(interval):
        assert interval == 60
        if (source / "d.sigmf-meta").exists():
            raise KeyboardInterrupt
        assert published() == latest
        write_scene(source, "d", mix([], 200000000, 192000, 1, rng), 200000000, 192000)

    monkeypatch.setattr(ingest, "time", SimpleNamespace(sleep=wait, time_ns=time.time_ns))
    with pytest.raises(KeyboardInterrupt):
        ingest.main([*args, "--interval", "60"])
    final = published()
    assert final[:3] == latest
    assert [row[0] for row in final[3:]] == ["d.sigmf-data"]
    assert pg.execute("SELECT count(*) FROM radio.harvest_job").fetchone() == (4,)
    assert sorted(json.loads(p.read_bytes())["release"] for p in state.glob("*/node.json")) == [
        "one",
        "one",
        "one",
        "two",
    ]
