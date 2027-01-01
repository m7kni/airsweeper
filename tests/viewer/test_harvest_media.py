"""The shared harvest's media queue through a worker and the viewer's HTTP reads."""

import json
import os
import select
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from airsweeper import cli, sigmf
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from tests.viewer.test_media_catalogue import Shelf, shelf, world
from tests.viewer.test_refresh import soon

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]

CENTRE, RATE = 200_000_000, 192_000
GAP, LOST = RATE * 2, RATE // 4
PARENT_START = datetime(2026, 1, 1, 1, tzinfo=UTC)
PER_SET, TOTAL = 5_000_000, 15_000_000


@contextmanager
def stop_after_staging(entry, cfg):
    """An input hook exits abruptly at a recording boundary, after its staged set is sealed."""
    yield
    if Path(entry["metadata"]).stem == cfg.get("stop_after"):
        os.kill(os.getpid(), signal.SIGKILL)


def test_shared_harvest_media_recovers_and_serves(shelf: Shelf, monkeypatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    path = shelf.world.folder
    results = path / "results"
    results.mkdir()
    records = path / "recordings"
    records.mkdir()
    plan, settings = path / "jobs.jsonl", path / "settings.json"
    cfg = {
        "node": "first",
        "release": "invented",
        "dsn_file": str(path / "local"),
        "plan": str(plan),
        "results": str(results),
        "spool": str(path / "spool"),
        "workers": 1,
        "threads": 1,
        "budget_mib": 1024,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 30,
    }
    entries = []
    page = Placement(generators()["pocsag"], CENTRE + 31_000, 28)
    for i, name in enumerate(("first", "second", "third")):
        iq = mix([page], CENTRE, RATE, 4, np.random.default_rng(i + 1))
        meta = write_scene(records, name, iq, CENTRE, RATE)
        if i < 2:
            sigmf.write_meta(records, replace(meta, gaps=((GAP, LOST),), dropped=LOST))
        if i == 1:
            sigmf.archive(records, sigmf.read_meta(records / f"{name}.sigmf-meta"), 0, True)
        entries.append(
            {
                "metadata": str(records / f"{name}.sigmf-meta"),
                "memory_mib": 512,
                "channels": [f"{page.centre_hz}:15000:packet-pocsag"],
            }
        )
    entries[0].update(timing="parent-only", parent_start=PARENT_START.isoformat())
    plan.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    settings.write_text(json.dumps(cfg))

    def harvest(*args: str) -> None:
        assert cli.main(["cluster", str(settings), *args]) == 0

    command = [sys.executable, "-m", "airsweeper.harvest.media", str(settings), str(shelf.root)]

    def args(per: int, total: int) -> list[str]:
        return [*command, "--recording-bytes", str(per), "--bytes", str(total)]

    def run(per: int, total: int) -> dict:
        result = subprocess.run(
            args(per, total), capture_output=True, text=True, timeout=30, check=False
        )
        assert result.returncode == 0, result.stderr
        assert str(path) not in result.stdout
        return json.loads(result.stdout)

    harvest("seed")
    harvest("resume", "--all")
    harvest("run")
    assert run(PER_SET, TOTAL)["sets"] == 0  # accepted is not yet published
    harvest("load")
    pg = shelf.world.pg
    rows = pg.execute("""SELECT r.uid,r.id,j.ordinal
        FROM radio.harvest_job j JOIN radio.harvest_source h ON j.digest=h.digest
        JOIN radio.recording r ON r.id=h.recording_id ORDER BY j.ordinal""").fetchall()
    assert [ordinal for _, _, ordinal in rows] == [1, 2, 3]
    first, second, third = rows
    # One recording has a metadata-only band for the whole length. Its spectrum
    # and an independent clear reader's clips both remain available.
    pg.execute(
        "INSERT INTO radio.metadata_range VALUES (%s,%s,15000,0,%s)", (second[1], CENTRE, 4 * RATE)
    )
    limited = run(1, TOTAL)
    assert limited.get("unreadable", 0) == 0, "media refused the loaded parent-only recording"
    assert limited["budget"] == 3

    settings.write_text(
        json.dumps(
            {
                **cfg,
                "input": f"{__name__}:stop_after_staging",
                "stop_after": "second",
            }
        )
    )
    stopped = subprocess.run(args(PER_SET, TOTAL), capture_output=True, timeout=30, check=False)
    assert stopped.returncode == -signal.SIGKILL, stopped.stderr
    settings.write_text(json.dumps({**cfg, "node": "second"}))
    [plan_root] = [folder for folder in shelf.root.iterdir() if len(folder.name) == 64]

    def published() -> list[Path]:
        # A staged set has its manifest before the rename, but is not published yet.
        return [p for p in plan_root.glob("*/*/manifest.json") if p.parent.name.isdecimal()]

    [seal] = published()
    [unfinished] = (plan_root / "2").glob(".*/manifest.json")
    inode = seal.stat().st_ino
    size = sum(p.stat().st_size for p in seal.parent.rglob("*") if p.is_file())
    held = run(PER_SET, size)
    assert (held["existing"], held["budget"], held["bytes"]) == (1, 2, 0)

    data = records / "third.sigmf-data"
    original = data.read_bytes()
    data.write_bytes(bytes(len(original)))  # correct clock and size, different capture
    try:
        retry = run(PER_SET, TOTAL)
        assert (retry["existing"], retry["sets"], retry["unreadable"]) == (1, 1, 1)
        assert retry.get("metadata_only", 0) == 0 and retry["clips"] > 0
        assert not unfinished.exists()
        assert seal.stat().st_ino == inode

        # With no new media command, the watcher notices the input become readable.
        with subprocess.Popen(
            [*args(PER_SET, TOTAL), "--watch", "1"], stdout=subprocess.PIPE, text=True
        ) as watcher:
            try:
                assert watcher.stdout is not None
                assert select.select([watcher.stdout], [], [], 15)[0]
                assert json.loads(watcher.stdout.readline())["unreadable"] == 1
                data.write_bytes(original)
                soon(lambda: len(published()) == 3, 15)
            finally:
                watcher.send_signal(signal.SIGINT)
                watcher.wait(timeout=10)
    finally:
        data.write_bytes(original)
    assert run(PER_SET, TOTAL)["existing"] == 3
    assert data.read_bytes() == original

    assert shelf.read()  # the viewer worker's unchanged importer links sealed files
    client = shelf.world.browser()
    for (uid, _, _), gaps in ((first, True), (second, True), (third, False)):
        rec = f"/api/v1/recordings/{uid.hex}"
        response = client.get(f"{rec}/spectrum")
        assert response.status_code == 200, response.text
        assert response.json()["seconds"] == 4.0
        if uid == first[0]:
            assert datetime.fromisoformat(response.json()["start"]) == PARENT_START
        assert response.json()["gaps"] == ([{"second": 2.0, "samples": LOST}] if gaps else [])
        tile = client.get(f"{rec}/spectrum/0/mean/0/0")
        assert tile.status_code == 200 and len(set(tile.content)) > 1
    items = pg.execute(
        """SELECT event_key,sample_start FROM radio.event
        WHERE recording_id=%s AND checked='passed' ORDER BY sample_start""",
        (first[1],),
    ).fetchall()
    assert items
    after = []
    for key, position in items:
        item = f"/api/v1/items/{key}"
        response = client.get(f"{item}/clips")
        assert response.status_code == 200, response.text
        clips = response.json()["clips"]
        assert clips
        for clip in clips:
            at, count = clip["first"], clip["samples"]
            assert not at < GAP < at + count
            if at >= GAP:
                after.append(clip)
                assert datetime.fromisoformat(clip["start"]) == PARENT_START + timedelta(
                    seconds=(at + LOST) / RATE
                )
        if position >= GAP:
            reply = client.get(f"{item}/clip.sigmf-data")
            assert reply.status_code == 200 and len(reply.content) == 4 * clips[0]["samples"]
    assert after
