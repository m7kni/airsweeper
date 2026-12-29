"""The same invented observations through the catalogue and the viewer."""

from contextlib import closing
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from airsweeper import taxonomy as types
from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.model import Measurements
from airsweeper.storage import Folder
from airsweeper.taxonomy import Taxonomy
from airsweeper.viewer.import_sweep import import_sweep
from airsweeper.viewer.sweep_sources import signal_key
from airsweeper.web import create_app
from tests.test_signal_rivals import CENTRE, MEASURED, heard, taxonomy, visit
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["taxonomy", "world"]


def test_observation_parity(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "survey")
    folder.make()
    contest = heard(taxonomy, CENTRE, ("invented-b", MEASURED, 0.9), ("invented-a", MEASURED, 0.8))
    values = Measurements(3100, 0.025, None, 0.1, 0.8, 1400, 2, None, 0, frozenset({"carrier"}))
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, replace(contest, measurements=values), contest)
        visit(catalogue, 1, heard(taxonomy, CENTRE, ("invented-b", MEASURED, 0.9)))
        visit(catalogue, 2, heard(taxonomy, CENTRE))
        catalogue.db.execute('UPDATE evidence SET facts=\'{"private":"omit-me"}\'')
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as old:
        (listed,) = old.get("/api/signals").raise_for_status().json()["signals"]
        saved = old.get(f"/api/signals/{listed['id']}").raise_for_status().json()
    snapshot = import_sweep(world.pg, folder)
    rows = [
        row
        for (row,) in world.pg.execute(
            """SELECT to_jsonb(o) FROM viewer_derived.sweep_observation o
            WHERE sweep=%s AND signal=%s""",
            (snapshot, signal_key(snapshot, listed["id"])),
        )
    ]
    assert all(row.get("detail") for row in rows), "missing observation details"
    assert "omit-me" not in str(rows)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals/{signal_key(snapshot, listed['id'])}"
    history = client.get(base).raise_for_status().json()
    assert history["signal"]["type"] == listed["type"]["label"]
    assert len(history["visits"]) == 3
    response = client.get(f"{base}/observations")
    assert response.status_code == 200, "missing individual readings"
    assert "omit-me" not in response.text
    by_number = {row["observation"]: row["detail"] for row in rows}
    rows = response.json()["observations"]
    assert {int(row["observation"]): row["detail"] for row in rows} == by_number
    next_page = client.get(f"{base}/observations", params={"after": rows[0]["observation"]})
    assert next_page.raise_for_status().json()["observations"] == rows[1:]
    assert client.get(f"{base}/observations?after=-1").status_code == 400
    assert len(rows) == len(saved["observations"]) == 4
    original = {o["id"]: o for o in saved["observations"]}
    for row in rows:
        old_row = original[int(row["observation"])]
        detail = row["detail"]
        assert detail["type"] == (old_row["type"] or {}).get("label")
        assert row["recording"] == old_row["recording"]
        for field in ("certainty", "disputed", "capped", "examined", "measurements"):
            assert detail[field] == old_row[field]
        assert [item["type"] for item in detail["findings"]] == [
            item["type"]["label"] for item in old_row["evidence"]
        ]
        assert detail["rivals"] == (["Invented A"] if old_row["disputed"] else [])
    assert any(row["detail"]["type"] is None for row in rows)
    assert sum(bool(row["detail"]["rivals"]) for row in rows) == 2
