"""Show what the signal list and detail say about invented detector results."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from airsweeper import merge
from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config
from airsweeper.model import Candidate, Certainty, Evidence, Finding
from airsweeper.naming import name
from airsweeper.sigmf import Meta
from airsweeper.storage import Folder
from airsweeper.taxonomy import Quality, SignalType, Taxonomy
from airsweeper.web import create_app, queries

CENTRE = 200_000_000
MEASURED = Certainty.MEASURED
DECODED = Certainty.DECODED
LIKELY = Certainty.LIKELY


@pytest.fixture
def taxonomy(monkeypatch: pytest.MonkeyPatch) -> Taxonomy:
    kinds = {
        "invented-a": "Invented A",
        "invented-b": "Invented B",
        "invented-c": "Invented C",
        "invented-experimental": "Invented experimental signal",
        "invented-guess": "Invented guess",
    }
    types = {
        key: SignalType(key, label, "fixture", "signal", "Synthetic evidence.")
        for key, label in kinds.items()
    }
    quality = {key: Quality(experimental=key == "invented-experimental") for key in kinds}
    table = Taxonomy(types, quality)
    monkeypatch.setattr(merge, "load", lambda: table)
    monkeypatch.setattr(queries, "load", lambda: table)
    return table


def heard(taxonomy: Taxonomy, hz: int, *evidence: tuple[str, Certainty, float]) -> Observed:
    said = [Evidence(*item) for item in evidence]
    return Observed(
        Candidate(0, hz - 3000, hz + 3000, hz, 22, 22, 1, ()),
        name(said, taxonomy),
        None,
        tuple(Finding("invented", 1, item) for item in said),
        examined=True,
    )


def visit(catalogue: Catalogue, number: int, *items: Observed, recompute: bool = True) -> None:
    meta = Meta(
        f"invented-{number}",
        "ci8",
        2_400_000,
        CENTRE,
        2_400_000,
        f"2026-01-01T{number // 3600:02}:{number // 60 % 60:02}:{number % 60:02}Z",
        "invented",
        synthetic=True,
        frames=(0,),
    )
    catalogue.store(
        catalogue.add_recording(meta, 0),
        Analysis("fixture", 1, 1, -90, 0, 0, (), items),
        recompute=recompute,
    )


def test_disputed_rival_appears_in_list_and_detail(tmp_path: Path, taxonomy: Taxonomy) -> None:
    folder = Folder(tmp_path)
    folder.make()
    disputed = heard(
        taxonomy,
        CENTRE,
        ("invented-b", MEASURED, 0.9),
        ("invented-a", MEASURED, 0.8),
        ("invented-experimental", DECODED, 0.9),
        ("invented-guess", LIKELY, 0.8),
        ("invented-a", MEASURED, 0.7),  # two detectors, one visit
    )
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, disputed)
        visit(catalogue, 1, heard(taxonomy, CENTRE, ("invented-c", MEASURED, 0.9)))
        visit(catalogue, 2, disputed, disputed)  # two observations in one recording
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as client:
        (listed,) = client.get("/api/signals").raise_for_status().json()["signals"]
        detail = client.get(f"/api/signals/{listed['id']}").raise_for_status().json()

    assert (listed["type"]["id"], listed["certainty"], listed["visits"], listed["disputed"]) == (
        "invented-b",
        "measured",
        3,
        True,
    )
    assert any(visit["disputed"] for visit in detail["observations"])
    assert [(item["type"]["id"], item["certainty"], item["visits"]) for item in listed["also"]] == [
        ("invented-c", "measured", 1),
        ("invented-a", "measured", 2),
    ], "also heard as must include the measured rival without changing the ranked names"
    assert detail["also"] == listed["also"]


def test_capped_decode_explains_the_summary_even_outside_visit_page(
    tmp_path: Path, taxonomy: Taxonomy
) -> None:
    folder = Folder(tmp_path)
    folder.make()
    capped = heard(taxonomy, CENTRE, ("invented-experimental", DECODED, 0.9))
    likely = heard(taxonomy, CENTRE, ("invented-experimental", LIKELY, 0.9))
    guess = heard(taxonomy, CENTRE + 20_000, ("invented-guess", LIKELY, 0.9))
    other_cap = heard(taxonomy, CENTRE + 20_000, ("invented-experimental", DECODED, 0.9))
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, capped, other_cap, recompute=False)
        for i in range(1, 201):
            visit(catalogue, i, likely, guess, recompute=i == 200)
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as client:
        first, second = client.get("/api/signals").raise_for_status().json()["signals"]
        detail = client.get(f"/api/signals/{first['id']}").raise_for_status().json()
        ordinary = client.get(f"/api/signals/{second['id']}").raise_for_status().json()

    assert detail["type"]["id"] == "invented-experimental"
    assert detail["certainty"] == "likely"
    assert len(detail["observations"]) == 200 and not any(
        o["capped"] for o in detail["observations"]
    )
    assert detail.get("capped") is True, "the summary must disclose the cap on its displayed name"
    assert ordinary["type"]["id"] == "invented-guess"
    assert ordinary["certainty"] == "likely" and ordinary.get("capped") is False
