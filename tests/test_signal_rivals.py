"""Show what the signal list and detail say about invented detector results."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from airsweeper import merge
from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config
from airsweeper.model import Candidate, Certainty, Evidence, Finding
from airsweeper.naming import from_findings, name
from airsweeper.packs import BandPlan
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
    for key, label, kind in (
        ("am-voice", "AM voice", "signal"),
        ("nfm-voice", "Narrow FM voice", "signal"),
        ("comb-steady", "Steady comb", "interference"),
        ("invented-interference", "Other interference", "interference"),
        ("centre-spike", "Centre spike", "artefact"),
        ("overload", "Receiver artefact: overload", "artefact"),
        ("carrier", "Bare carrier", "interference"),
        ("image", "Receiver image", "artefact"),
        ("lora", "LoRa", "signal"),
    ):
        types[key] = SignalType(key, label, "fixture", kind, "Synthetic evidence.")
    types["data"] = SignalType("data", "Data", "fixture", "signal", "", general=True)
    types["invented-timing"] = SignalType(
        "invented-timing", "Invented timing", "fixture", "signal", "", timing=True
    )
    types["meshcore"] = SignalType(
        "meshcore", "MeshCore", "fixture", "signal", "", parent="lora", settings=True
    )
    types["dtmf"] = SignalType("dtmf", "DTMF tones", "fixture", "signal", "", parent="nfm-voice")
    types["zvei"] = SignalType("zvei", "ZVEI five-tone call", "fixture", "signal", "")
    for key, label, general in (
        ("dab", "DAB digital radio", False),
        ("dvb-t", "DVB-T television", False),
        ("ofdm", "OFDM signal", True),
    ):
        types[key] = SignalType(
            key, label, "fixture", "signal", "", wide=True, general=general, told_by="prefix"
        )
    quality = {key: Quality(experimental=key == "invented-experimental") for key in types}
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


def visit(
    catalogue: Catalogue,
    number: int,
    *items: Observed,
    recompute: bool = True,
    clip: float = 0.0,
) -> None:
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
        Analysis("fixture", 1, 1, -90, clip, 0, (), items),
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


def describe_visit(
    root: Path, taxonomy: Taxonomy, teeth: tuple[int, ...], *said: Evidence
) -> tuple[dict[str, Any], dict[str, Any]]:
    folder = Folder(root)
    folder.make()
    candidate = Candidate(0, CENTRE - 3000, CENTRE + 3000, CENTRE, 22, 22, 1, (), teeth=teeth)
    findings = tuple(Finding("invented", 1, evidence) for evidence in said)
    named = from_findings(candidate, None, findings, BandPlan("generic", ()), taxonomy)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        visit(catalogue, 0, Observed(candidate, named, None, findings, examined=True))
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as client:
        (listed,) = client.get("/api/signals").raise_for_status().json()["signals"]
        detail = client.get(f"/api/signals/{listed['id']}").raise_for_status().json()
    return listed, detail


@pytest.mark.parametrize(
    ("aggregate", "modulation", "comb_facts", "winner", "rivals"),
    [
        pytest.param(False, True, True, "nfm-voice", ["am-voice"], id="tooth"),
        pytest.param(
            True,
            True,
            True,
            "invented-interference",
            ["am-voice", "comb-steady", "nfm-voice"],
            id="aggregate",
        ),
        pytest.param(
            False,
            True,
            False,
            "invented-interference",
            ["am-voice", "comb-steady", "nfm-voice"],
            id="no-teeth-fact",
        ),
        pytest.param(
            False, False, True, "invented-interference", ["comb-steady"], id="no-modulation"
        ),
    ],
)
def test_comb_rival_respects_evidence_used_for_naming(
    tmp_path: Path,
    taxonomy: Taxonomy,
    aggregate: bool,
    modulation: bool,
    comb_facts: bool,
    winner: str,
    rivals: list[str],
) -> None:
    teeth = (CENTRE - 2000, CENTRE, CENTRE + 2000) if aggregate else ()
    comb = Evidence("comb-steady", MEASURED, 0.85, {"teeth": 3} if comb_facts else {})
    said = [comb]
    if modulation:
        said += [Evidence("am-voice", MEASURED, 0.7), Evidence("nfm-voice", MEASURED, 0.8)]
    if aggregate or not comb_facts or not modulation:
        said.append(Evidence("invented-interference", MEASURED, 0.9))
    listed, detail = describe_visit(tmp_path, taxonomy, teeth, *said)
    observation = detail["observations"][0]
    assert listed["type"]["id"] == observation["type"]["id"] == winner
    assert observation["disputed"]
    assert any(e["type"]["id"] == "comb-steady" for e in observation["evidence"])
    assert [a["type"]["id"] for a in listed["also"]] == rivals, (
        "a discarded comb must not appear as a rival of a modulated tooth"
    )
    assert detail["also"] == listed["also"]


def test_centre_spike_is_not_a_rival_of_measured_modulation(
    tmp_path: Path, taxonomy: Taxonomy
) -> None:
    listed, detail = describe_visit(
        tmp_path,
        taxonomy,
        (),
        Evidence("nfm-voice", MEASURED, 0.9),
        Evidence("am-voice", MEASURED, 0.8),
        Evidence("centre-spike", MEASURED, 0.9),
    )
    assert listed["type"]["id"] == "nfm-voice" and listed["disputed"]
    assert [a["type"]["id"] for a in listed["also"]] == ["am-voice"], (
        "a discarded centre spike must not appear as a rival of measured modulation"
    )
    assert detail["also"] == listed["also"]


@pytest.mark.parametrize("exact", [True, False], ids=["with-lora", "without-lora"])
def test_general_rival_requires_unexplained_evidence(
    tmp_path: Path, taxonomy: Taxonomy, exact: bool
) -> None:
    teeth = (CENTRE - 2000, CENTRE, CENTRE + 2000)
    said = [Evidence("comb-steady", MEASURED, 0.9, {"teeth": 3}), Evidence("data", MEASURED, 1)]
    if exact:
        said.append(Evidence("lora", MEASURED, 0.5))
    listed, detail = describe_visit(tmp_path, taxonomy, teeth, *said)
    observation = detail["observations"][0]
    assert listed["type"]["id"] == observation["type"]["id"] == "comb-steady"
    assert observation["disputed"]
    assert any(e["type"]["id"] == "data" for e in observation["evidence"])
    assert [[a["type"]["id"] for a in s["also"]] for s in (listed, detail)] == [
        ["lora"] if exact else ["data"]
    ] * 2, "a general reading explained by another signal must not appear as a rival"


@pytest.mark.parametrize(
    ("readings", "winner", "disputed", "other"),
    [
        pytest.param(
            [
                ("am-voice", MEASURED, 0.9),
                ("nfm-voice", MEASURED, 0.8),
                ("carrier", MEASURED, 0.99),
                ("invented-timing", MEASURED, 0.99),
            ],
            ("am-voice", "measured"),
            True,
            ["nfm-voice"],
            id="carrier-and-timing",
        ),
        pytest.param(
            [("am-voice", DECODED, 1), ("nfm-voice", MEASURED, 0.8), ("image", MEASURED, 0.7)],
            ("image", "measured"),
            False,
            [],
            id="measured-image",
        ),
        pytest.param(
            [("lora", MEASURED, 0.9), ("meshcore", MEASURED, 0.8)],
            ("meshcore", "measured"),
            False,
            ["lora"],
            id="related-tie",
        ),
        pytest.param(
            [("lora", MEASURED, 0.9), ("meshcore", LIKELY, 0.8), ("am-voice", MEASURED, 0.6)],
            ("meshcore", "likely"),
            True,
            ["lora", "am-voice"],
            id="settings-win-at-parent-rank",
        ),
    ],
)
def test_rival_selection_preserves_naming_rules(
    tmp_path: Path,
    taxonomy: Taxonomy,
    readings: list[tuple[str, Certainty, float]],
    winner: tuple[str, str],
    disputed: bool,
    other: list[str],
) -> None:
    listed, detail = describe_visit(tmp_path, taxonomy, (), *(Evidence(*item) for item in readings))
    for signal in (listed, detail, detail["observations"][0]):
        assert (signal["type"]["id"], signal["certainty"]) == winner
        assert signal["disputed"] is disputed
    assert detail["also"] == listed["also"]
    assert [a["type"]["id"] for a in listed["also"]] == other
