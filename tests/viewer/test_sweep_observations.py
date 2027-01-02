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
from tests.test_signal_rivals import CENTRE, DECODED, LIKELY, MEASURED, heard, taxonomy, visit
from tests.viewer.data.sweep import PAGER, SNAPSHOT, fill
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


def test_disputed_rivals_match_merger_visit_ranking(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "ranking")
    folder.make()
    hz = CENTRE + 80_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, heard(taxonomy, hz, ("invented-a", MEASURED, 0.8)))
        visit(catalogue, 1, heard(taxonomy, hz, ("invented-a", LIKELY, 0.8)))
        visit(catalogue, 2, heard(taxonomy, hz, ("invented-a", LIKELY, 0.8)))
        visit(catalogue, 3, heard(taxonomy, hz, ("invented-b", MEASURED, 0.9)))
        visit(catalogue, 4, heard(taxonomy, hz, ("invented-b", LIKELY, 0.9)))
        visit(catalogue, 5, heard(taxonomy, hz, ("invented-b", LIKELY, 0.9)))
        visit(catalogue, 6, heard(taxonomy, hz, ("invented-c", MEASURED, 0.9)))
        visit(catalogue, 7, heard(taxonomy, hz, ("invented-c", MEASURED, 0.9)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    signal = listed[hz]
    assert (signal["type"], signal["disputed"]) == ("Invented A", True)
    assert signal.get("rivals") == ["Invented B"], (
        "rivals must use each type's maximum certainty and total distinct visits"
    )


def test_disputed_settings_winner_keeps_parent_out_and_keeps_its_rival(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "settings-rivals")
    folder.make()
    hz = CENTRE + 100_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(
            catalogue,
            0,
            heard(taxonomy, hz, ("lora", MEASURED, 0.9), ("am-voice", MEASURED, 0.8)),
        )
        visit(catalogue, 1, heard(taxonomy, hz, ("meshcore", LIKELY, 0.8)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    signal = listed[hz]
    assert (signal["type"], signal["confidence"], signal["disputed"]) == (
        "MeshCore",
        "likely",
        True,
    )
    assert signal.get("rivals") == ["AM voice"], (
        "a settings-derived winner must not name its own parent as rival and must keep the visit's real rival"
    )
    history = client.get(f"{base}/{signal['key']}").raise_for_status().json()["signal"]
    assert history.get("rivals") == ["AM voice"], (
        "history must match the list for a settings-derived winner"
    )


def test_disputed_rivals_exclude_explained_general_label(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "general-rivals")
    folder.make()
    hz = CENTRE + 140_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, heard(taxonomy, hz, ("dab", MEASURED, 0.9)))
        visit(catalogue, 1, heard(taxonomy, hz, ("dvb-t", MEASURED, 0.9)))
        visit(catalogue, 2, heard(taxonomy, hz, ("ofdm", MEASURED, 0.9)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    signal = listed[hz]
    assert (signal["type"], signal["disputed"]) == ("DAB digital radio", True)
    assert signal.get("rivals") == ["DVB-T television"], (
        "a general waveform label explained by exact wideband types must not be a rival"
    )
    history = client.get(f"{base}/{signal['key']}").raise_for_status().json()["signal"]
    assert history.get("rivals") == ["DVB-T television"], (
        "history must match the list for an explained general label"
    )


def test_disputed_rivals_rank_a_settings_parent_by_its_evidence(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "settings-parent-evidence")
    folder.make()
    hz = CENTRE + 120_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(
            catalogue,
            0,
            heard(taxonomy, hz, ("lora", MEASURED, 0.9), ("meshcore", LIKELY, 0.8)),
        )
        visit(catalogue, 1, heard(taxonomy, hz, ("invented-a", MEASURED, 0.9)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    signal = listed[hz]
    assert (signal["type"], signal["confidence"], signal["disputed"]) == (
        "Invented A",
        "measured",
        True,
    )
    assert signal.get("rivals") == ["LoRa"], (
        "a settings visit must give its parent the certainty carried by its findings"
    )


def test_disputed_rivals_exclude_related_ancestors(world: World, taxonomy: Taxonomy) -> None:
    folder = Folder(world.folder / "ancestors")
    folder.make()
    hz = CENTRE + 100_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, heard(taxonomy, hz, ("dtmf", MEASURED, 0.9)))
        visit(catalogue, 1, heard(taxonomy, hz, ("nfm-voice", MEASURED, 0.8)))
        visit(catalogue, 2, heard(taxonomy, hz, ("zvei", MEASURED, 0.7)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    signal = listed[hz]
    assert (signal["type"], signal["disputed"]) == ("DTMF tones", True)
    assert signal.get("rivals") == ["ZVEI five-tone call"], (
        "a compatible parent of the winning type must not be named as a rival"
    )


def test_disputed_signal_rivals_named_on_list_and_history(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "survey")
    folder.make()
    tie_hz = CENTRE
    visit_hz = CENTRE + 20_000
    weak_hz = CENTRE + 40_000
    superseded_hz = CENTRE + 60_000
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, heard(taxonomy, tie_hz, ("invented-a", MEASURED, 0.8)))
        visit(catalogue, 1, heard(taxonomy, tie_hz, ("invented-b", MEASURED, 0.9)))
        visit(
            catalogue,
            2,
            heard(
                taxonomy,
                visit_hz,
                ("invented-b", MEASURED, 0.9),
                ("invented-a", MEASURED, 0.8),
            ),
        )
        visit(catalogue, 3, heard(taxonomy, visit_hz, ("invented-c", LIKELY, 0.9)))
        visit(catalogue, 4, heard(taxonomy, weak_hz, ("invented-a", DECODED, 0.9)))
        visit(catalogue, 5, heard(taxonomy, weak_hz, ("invented-a", DECODED, 0.9)))
        visit(catalogue, 6, heard(taxonomy, weak_hz, ("invented-b", MEASURED, 0.9)))
        visit(
            catalogue,
            7,
            heard(
                taxonomy,
                superseded_hz,
                ("invented-a", MEASURED, 0.9),
                ("invented-b", MEASURED, 0.8),
            ),
        )
        visit(catalogue, 8, heard(taxonomy, superseded_hz, ("invented-a", DECODED, 0.9)))
    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    listed = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}

    def history(signal: dict) -> dict:
        return client.get(f"{base}/{signal['key']}").raise_for_status().json()["signal"]

    tie = listed[tie_hz]
    assert (tie["type"], tie["disputed"]) == ("Invented A", True)
    assert tie.get("rivals") == ["Invented B"], (
        "list must name the other type on a tie between visits"
    )
    assert history(tie).get("rivals") == ["Invented B"], (
        "history header must name the other type on a tie between visits"
    )

    visit_signal = listed[visit_hz]
    assert (visit_signal["type"], visit_signal["disputed"]) == ("Invented B", True)
    assert visit_signal.get("rivals") == ["Invented A"], (
        "list must name the rival from a disputed visit at the winning certainty"
    )
    assert history(visit_signal).get("rivals") == ["Invented A"], (
        "history header must name the rival from a disputed visit at the winning certainty"
    )

    weak = listed[weak_hz]
    assert (weak["type"], weak["disputed"]) == ("Invented A", False)
    assert weak.get("rivals") == [], "a weaker visit must not add a rival to the merged name"
    superseded = listed[superseded_hz]
    assert (superseded["type"], superseded["disputed"]) == ("Invented A", False)
    assert superseded.get("rivals") == [], (
        "a disputed observation below the winning certainty must not add a rival"
    )

    fill(world.pg)
    legacy_url = f"/api/v1/sweep/{SNAPSHOT}/signals/{PAGER}"
    legacy = client.get(legacy_url).raise_for_status().json()["signal"]
    assert legacy["disputed"] is False and legacy.get("rivals") == []
    world.pg.execute(
        """UPDATE viewer_derived.sweep_observation SET detail=detail || '{"certainty":"decoded"}'
        WHERE sweep=%s AND signal=%s""",
        (SNAPSHOT, PAGER),
    )
    legacy = client.get(legacy_url).raise_for_status().json()["signal"]
    assert legacy["disputed"] is True
    assert legacy.get("rivals") == ["EX pulse"], (
        "an older snapshot must still name rivals at the winning rank"
    )


def test_possible_overload_warning_only_when_every_hearing_clipped(
    world: World, taxonomy: Taxonomy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "load", lambda: taxonomy)
    folder = Folder(world.folder / "clipped-only")
    folder.make()
    clipped_hz = CENTRE
    mixed_hz = CENTRE + 20_000
    clean_hz = CENTRE + 40_000
    overload_hz = CENTRE + 60_000
    clipped = heard(taxonomy, clipped_hz, ("invented-a", MEASURED, 0.9))
    mixed = heard(taxonomy, mixed_hz, ("invented-a", MEASURED, 0.9))
    clean = heard(taxonomy, clean_hz, ("invented-a", MEASURED, 0.9))
    overload = heard(taxonomy, overload_hz, ("overload", MEASURED, 0.9))
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, clipped, clip=0.02)
        visit(catalogue, 1, clipped, clip=0.02)
        visit(catalogue, 2, mixed, clip=0.02)
        visit(catalogue, 3, mixed, clip=0.0)
        visit(catalogue, 4, clean, clip=0.0)
        visit(catalogue, 5, overload, clip=0.02)

    expected = ((clipped_hz, True), (mixed_hz, False), (clean_hz, False), (overload_hz, False))
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as old:
        local = {
            row["centre_hz"]: row
            for row in old.get("/api/signals").raise_for_status().json()["signals"]
        }
        for hz, wanted in expected:
            assert local[hz].get("possible_overload") is wanted, (
                f"local signal list at {hz} must carry possible_overload={wanted}"
            )
            detail = old.get(f"/api/signals/{local[hz]['id']}").raise_for_status().json()
            assert detail.get("possible_overload") is wanted, (
                f"local signal header at {hz} must carry possible_overload={wanted}"
            )
        local_obs = {
            hz: old.get(f"/api/signals/{local[hz]['id']}").raise_for_status().json()["observations"]
            for hz, _ in expected
        }
        assert [o["possible_overload"] for o in local_obs[clipped_hz]] == [True, True]
        assert sorted(o["possible_overload"] for o in local_obs[mixed_hz]) == [False, True]
        assert [o["possible_overload"] for o in local_obs[clean_hz]] == [False]
        assert [o["possible_overload"] for o in local_obs[overload_hz]] == [False]

    snapshot = import_sweep(world.pg, folder)
    client = world.browser()
    base = f"/api/v1/sweep/{snapshot}/signals"
    viewer = {row["hz"]: row for row in client.get(base).raise_for_status().json()["signals"]}
    for hz, wanted in expected:
        assert viewer[hz].get("possible_overload") is wanted, (
            f"viewer signal list at {hz} must carry possible_overload={wanted}"
        )
        history = client.get(f"{base}/{viewer[hz]['key']}").raise_for_status().json()["signal"]
        assert history.get("possible_overload") is wanted, (
            f"viewer signal header at {hz} must carry possible_overload={wanted}"
        )
    viewer_obs = {
        hz: client.get(f"{base}/{viewer[hz]['key']}/observations")
        .raise_for_status()
        .json()["observations"]
        for hz, _ in expected
    }
    assert [o["detail"]["possible_overload"] for o in viewer_obs[clipped_hz]] == [True, True]
    assert sorted(o["detail"]["possible_overload"] for o in viewer_obs[mixed_hz]) == [
        False,
        True,
    ]
    assert [o["detail"]["possible_overload"] for o in viewer_obs[clean_hz]] == [False]
    assert [o["detail"]["possible_overload"] for o in viewer_obs[overload_hz]] == [False]

    world.pg.execute(
        """UPDATE viewer_derived.sweep_observation SET detail=detail - 'possible_overload'
        WHERE sweep=%s AND signal=%s""",
        (snapshot, viewer[clipped_hz]["key"]),
    )
    legacy = client.get(f"{base}/{viewer[clipped_hz]['key']}").raise_for_status().json()["signal"]
    assert legacy.get("possible_overload") is False, "older snapshots without the flag stay quiet"
    fill(world.pg)
    old_signal = (
        client.get(f"/api/v1/sweep/{SNAPSHOT}/signals/{PAGER}").raise_for_status().json()["signal"]
    )
    assert old_signal.get("possible_overload") is False, "older snapshot fixture stays quiet"
