"""Publish an invented recording through the sweep command and read it over HTTP."""

import subprocess
from uuid import UUID

import httpx
import numpy as np
import pytest

from airsweeper import cli
from airsweeper.storage import Folder, survey_path
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.viewer import create_app
from airsweeper.viewer.import_sweep import main
from tests.test_program import data, finish
from tests.viewer.test_app import _serving
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["data", "world"]


def test_import_sweep(world: World, data: Folder) -> None:
    finish(data)
    args = ["viewer", "import-sweep", str(data.root), "--config", str(world.config)]
    root = "/api/v1/sweep"
    with _serving(create_app(world.settings)) as port:
        published = subprocess.run(
            ["airsweeper", *args], check=True, capture_output=True, text=True, timeout=30
        )
        snapshot = UUID(published.stdout.strip())
        url = f"http://127.0.0.1:{port}{root}"
        summary = httpx.get(url, trust_env=False, timeout=5).raise_for_status().json()
    client = world.browser()
    assert client.get(root).json() == summary
    saved = summary["snapshot"]
    assert saved["id"] == str(snapshot)
    assert saved["radios"] == ["synthetic"] and saved["main_visits"] == 1
    base = f"{root}/{snapshot}"
    signals = client.get(f"{base}/signals", params={"hidden": "show"}).json()["signals"]
    assert saved["main"] == len(signals)
    carrier = next(s for s in signals if abs(s["hz"] - 433_200_000) < 2000)
    assert carrier["type"] == "Bare carrier"
    assert carrier["heard"] == carrier["covered"] == 1
    assert carrier["levels"]["synthetic"] > 10
    assert carrier["checked"] is None
    cell = summary["cells"][0]
    index = (carrier["hz"] - saved["low_hz"]) * 128 // saved["cell_hz"]
    assert cell["markers"][index] >= 1 and cell["trace"][index] > 10
    assert cell["trace"][-1] is None
    detail = client.get(f"{base}/signals/{carrier['key']}").json()
    (visit,) = detail["visits"]
    assert visit["radio"] == "synthetic" and visit["level_db"] == pytest.approx(
        carrier["levels"]["synthetic"]
    )
    (tuning,) = client.get(f"{base}/plan").json()["plan"]
    assert tuning["centre_hz"] == 433_000_000 and tuning["done"] == 1

    # A replay must keep even the public links into this immutable snapshot.
    assert cli.main(args) == 0
    assert client.get(root).json() == summary
    assert world.pg.execute("SELECT count(*) FROM viewer_derived.sweep").fetchone() == (1,)
    assert client.get(f"{base}/signals/{carrier['key']}").json() == detail

    # A bad spectrum must roll back the snapshot, even after writing the signals.
    path = survey_path(data.root, "scene")
    path.write_bytes(b"not a spectrum")
    with pytest.raises(SystemExit) as failure:
        cli.main(args)
    assert failure.value.code == 1
    assert client.get(root).json() == summary
    path.unlink()
    assert cli.main(args) == 0
    latest = client.get(root).json()
    assert latest["snapshot"]["id"] != str(snapshot)
    assert latest["cells"][0]["trace"] == [None] * 128
    assert latest["cells"][0]["markers"] == cell["markers"]
    assert client.get(root, params={"snapshot": str(snapshot)}).json() == summary


def test_two_radios_and_an_unheard_visit(world: World) -> None:
    folder = Folder(world.folder / "survey")
    folder.make()
    centre, rate = 150_000_000, 500_000
    for i, (radio, level) in enumerate([("A", 30), ("B", 20), ("B", 0)]):
        placed = [Placement(generators()["pocsag"], 149_920_000, level)] if level else []
        iq = mix(placed, centre, rate, 4, np.random.default_rng(8))
        write_scene(
            folder.recordings,
            f"visit{i}",
            iq,
            centre,
            rate,
            radio=radio,
            start=f"2025-01-01T10:0{i}:00Z",
        )
    finish(folder)
    assert main([str(folder.root), "--config", str(world.config)]) == 0
    client = world.browser()
    saved = client.get("/api/v1/sweep").json()["snapshot"]
    base = f"/api/v1/sweep/{saved['id']}"
    assert saved["main_visits"] == 3
    (pager,) = client.get(f"{base}/signals?radio=several&checked=passed").json()["signals"]
    assert abs(pager["hz"] - 149_920_000) < 2000
    assert pager["confidence"] == "decoded" and pager["method"]
    assert (pager["heard"], pager["covered"]) == (2, 3)
    assert pager["levels"]["A"] > pager["levels"]["B"]
    history = client.get(f"{base}/signals/{pager['key']}").json()["visits"]
    assert [(r["radio"], r["recording"]) for r in history] == [("B", 2), ("A", 1)]
    for visit in history:
        source = client.get(f"{base}/sources/{visit['recording']}").json()
        assert source["source"]["radio"] == visit["radio"]
        assert source["source"]["start_t"] == visit["at"]
        assert any(peak["signal"] == pager["key"] for peak in source["peaks"])
    (pair,) = client.get(f"{base}/compare").json()["comparison"]
    assert pair["bins"] >= 2 and pair["difference_db"] > 10
