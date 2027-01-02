"""Read survey doubts and catalogue warnings through the real viewer and gallery."""

import json
import os
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx
from playwright.sync_api import Locator, Page, expect

from airsweeper.catalogue import Catalogue
from airsweeper.model import Certainty, Evidence, Finding, Span
from airsweeper.naming import Named
from airsweeper.storage import Folder
from airsweeper.viewer.import_catalogue import import_catalogue
from airsweeper.viewer.import_sweep import import_sweep
from airsweeper.viewer.settings import Root
from airsweeper.web import collection, gallery
from tests.test_capture_faults import CENTRE, RATE, examine, scene
from tests.test_catalogue import heard
from tests.viewer.data.sweep import PAGER, SNAPSHOT, fill
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

_TONE = CENTRE + 300_000
_LIKELY = CENTRE - 300_000
_UNKNOWN = CENTRE - 200_000
_DISPUTED = CENTRE - 400_000
_CAPTURE_WARNING = "Capture clipped. This observation may be an overload product."
_SIGNAL_WARNING = "Clipped capture only. This signal may be an overload product."
_SIGNAL_LIST_WARNING = "Possible overload product"
_WEAK_WARNING = "Disputed identification: 1"
_PRIVATE = "fixture-private-text"


def _sweep(viewer: Viewer, folder: Folder) -> str:
    folder.make()
    meta = replace(scene(folder.recordings, "carrier", seconds=4.0), gaps=((2 * RATE, 7),))
    result = examine(folder.recordings, meta, "carrier")
    first, second = (o for o in result.observations if o.named.type == "carrier")
    # Make the first peak intermittent so double-counting would be visible below 100%.
    first = replace(
        first, candidate=replace(first.candidate, snr_db=40, duty=0.25, spans=(Span(0, 1),))
    )
    # Weaker peaks in the first run describe the same airtime, not separate visits.
    weak = replace(
        first,
        candidate=replace(first.candidate, snr_db=30),
        named=Named("carrier", Certainty.LIKELY, disputed=True, capped=True),
    )
    hinted = replace(weak, named=Named(None, Certainty.UNKNOWN, hint="carrier"), findings=())
    likely = heard(_LIKELY, "ook-device", certainty=Certainty.LIKELY)
    likely = replace(likely, named=replace(likely.named, capped=True))
    unknown = replace(heard(_UNKNOWN), named=hinted.named)
    disputed = replace(
        heard(_DISPUTED, "nfm-voice"),
        named=Named("nfm-voice", Certainty.MEASURED, disputed=True),
        findings=(
            Finding("d", 1, Evidence("nfm-voice", Certainty.MEASURED, 0.8, {"level": 1})),
            Finding("d", 1, Evidence("am-voice", Certainty.MEASURED, 0.7, {"level": 1})),
        ),
    )
    failed = replace(first.findings[0], evidence=None, error=_PRIVATE)
    first = replace(first, findings=(*first.findings, failed))
    overload = heard(CENTRE, "overload")
    result = replace(
        result,
        observations=(first, second, weak, hinted, likely, unknown, disputed, overload),
        clip=0.02,
    )
    with closing(Catalogue(folder.catalogue)) as source:
        key = source.add_recording(meta, meta.samples * meta.sample_bytes)
        source.store(key, result)
        with source.db:
            # A merged decision can be disputed independently of an individual name.
            source.db.execute("UPDATE signal SET disputed=1 WHERE centre_hz=?", (_LIKELY,))
            source.db.execute(
                "UPDATE signal SET suspect=? WHERE type='carrier'",
                ('{"kind":"offset","hz":300000,"slices":2,"of":3}',),
            )
            source.db.execute(
                "INSERT INTO content SELECT min(id),'carrier',? FROM observation", (_PRIVATE,)
            )
    snapshot = import_sweep(viewer.pg, folder)
    assert import_sweep(viewer.pg, folder) == snapshot, "an identical import replaced its snapshot"
    return str(snapshot)


def _collection(viewer: Viewer, root: Path) -> tuple[str, str, str]:
    store = root / "collection"
    site = root / "gallery"
    examples = root / "examples"
    examples.mkdir()
    when = "2025-01-01T00:00:00Z"
    with closing(collection.connect(store)) as db, db:
        db.execute("INSERT INTO entries(slug,name,band) VALUES('tone','Test tone','VHF')")
        db.executemany(
            "INSERT INTO sightings VALUES(?,'tone',?,?,?,150300000,?,?,?,'Energy',?)",
            [
                (
                    "best",
                    when,
                    when,
                    1,
                    2,
                    40,
                    "Survey",
                    '{"encrypted":false,"clip":0.000001,"waveform":["constant_envelope"]}',
                ),
                ("faint", when, when, 1, 1, 20, "Sensitive scan", '{"disputed":true}'),
                ("old", when, when, 4, 1, 10, "Imported", '{"disputed":true}'),
            ],
        )
        gallery.publish(db, site)
    count = import_catalogue(
        viewer.pg, store / collection.DB, "Test collection", Root("gallery", examples)
    )
    assert count == 1
    [(entry,)] = viewer.pg.execute(
        "SELECT id FROM viewer.catalogue_entry WHERE source='Test collection'"
    )
    [(old,)] = viewer.pg.execute("""INSERT INTO viewer.catalogue_entry(id,source,slug,detail)
        VALUES(gen_random_uuid(),'Old collection','old',
            '{"name":"Old tone","description":"","measurements":{"Width":"5 kHz"},"examples":[]}')
        RETURNING id""")
    return str(entry), str(old), (site / "e" / "tone.html").read_text()


def _get(viewer: Viewer, path: str) -> Any:
    with httpx.Client(base_url=viewer.url + "api/v1/", trust_env=False, timeout=5) as client:
        return client.get(path).raise_for_status().json()


def _activate(page: Page, viewer: Viewer, target: Locator, keys: bool) -> None:
    if keys:
        viewer.tab_to(page, target)
        page.keyboard.press("Enter")
    else:
        target.click()


def _shot(page: Page, viewer: Viewer, keys: bool, screen: str) -> None:
    if folder := os.getenv("IMPORT_WARNING_SHOTS"):
        page.screenshot(
            path=Path(folder) / f"{screen}-{viewer.theme}-{'keys' if keys else 'click'}.png"
        )


def _check(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    fill(viewer.pg)
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        snapshot = _sweep(viewer, Folder(root / "sweep"))
        entry, old_entry, built_in = _collection(viewer, root)
    old_signals = _get(viewer, f"sweep/{SNAPSHOT}/signals")["signals"]
    assert any(s["type"] == "EX mesh" for s in old_signals)
    base = f"sweep/{snapshot}/signals"
    signals = _get(viewer, base)["signals"]
    tone = next(s for s in signals if abs(s["hz"] - _TONE) < 2000 and s["type"] == "Bare carrier")
    overload = next(s for s in signals if s["type"] == "Receiver artefact: overload")
    history = _get(viewer, f"{base}/{tone['key']}")
    for signal in (tone, history["signal"]):
        assert (signal["disputed"], signal["capped"], signal["hint"]) == (False, False, None), (
            "superseded observations changed the merged identification warnings"
        )
        assert signal["possible_overload"] is True, "clipped-only signal lost its overload warning"
    assert overload["possible_overload"] is False, "an overload signal must stay as it was"
    likely = next(s for s in signals if s["hz"] == _LIKELY)
    unknown = next(s for s in signals if s["hz"] == _UNKNOWN)
    disputed = next(s for s in signals if s["hz"] == _DISPUTED)
    assert likely["disputed"] and likely["capped"] and likely["hint"] is None
    assert not unknown["disputed"] and not unknown["capped"] and unknown["hint"] == "Bare carrier"
    assert disputed["disputed"] and disputed["rivals"] == ["AM voice"]
    disputed_history = _get(viewer, f"{base}/{disputed['key']}")
    assert disputed_history["signal"]["rivals"] == ["AM voice"]

    legacy_url = f"sweep/{SNAPSHOT}/signals/{PAGER}"
    legacy = _get(viewer, legacy_url)
    assert legacy["visits"][0]["radio"] == "EX-A"
    assert not legacy["signal"]["disputed"]  # The old measured observation lost to decoded.
    assert legacy["signal"]["possible_overload"] is False  # Older snapshots lack the flag.
    viewer.pg.execute(
        """UPDATE viewer_derived.sweep_observation SET detail=detail || '{"certainty":"decoded"}'
        WHERE sweep=%s AND signal=%s""",
        (SNAPSHOT, PAGER),
    )
    assert _get(viewer, legacy_url)["signal"]["disputed"]  # Same old warning at the winning rank.
    observations = _get(viewer, f"{base}/{tone['key']}/observations")["observations"]
    artefact = _get(viewer, f"{base}/{overload['key']}/observations")["observations"]
    saved = _get(viewer, f"catalogue/{entry}")
    assert _get(viewer, f"catalogue/{old_entry}")["measurements"] == {"Width": "5 kHz"}
    assert _PRIVATE not in json.dumps([history, observations, artefact, saved])
    assert "<dt>Encrypted</dt><dd>No</dd>" in built_in
    assert "<dt>Clipped samples</dt><dd>&lt;0.001%</dd>" in built_in
    assert "<dt>Shape</dt><dd>constant envelope</dd>" in built_in
    assert _WEAK_WARNING in built_in

    visit(page, viewer, f"#/sweep?snapshot={snapshot}")
    history_button = page.get_by_role("button", name="History of Bare carrier at", exact=False)
    until(page, "() => document.querySelector('table[aria-label=\"Signals found\"] tbody tr')")
    table = page.get_by_role("table", name="Signals found")
    disputed_button = page.get_by_role("button", name="History of Narrow FM voice at", exact=False)
    disputed_row = table.get_by_role("row").filter(has=disputed_button)
    expect(disputed_row).to_contain_text("Disputed identification: AM voice")
    _activate(page, viewer, disputed_button, keys)
    until(page, "() => document.querySelector('table[aria-label=\"Visits when heard\"] tbody tr')")
    disputed_dialog = page.get_by_role("dialog", name="Signal history")
    expect(disputed_dialog).to_contain_text("Disputed identification: AM voice")
    _activate(page, viewer, disputed_dialog.get_by_role("button", name="Close", exact=True), keys)
    row = table.get_by_role("row").filter(has=history_button)
    table_text = row.inner_text()
    _shot(page, viewer, keys, "sweep-table")
    _activate(page, viewer, history_button, keys)
    until(page, "() => document.querySelector('table[aria-label=\"Visits when heard\"] tbody tr')")
    dialog = page.get_by_role("dialog", name="Signal history")
    header_text = dialog.inner_text().partition("Visits when heard")[0]
    _shot(page, viewer, keys, "sweep")
    _activate(page, viewer, dialog.get_by_role("button", name="Show observations"), keys)
    until(page, "() => document.querySelector('.sweep-detail summary')")
    _activate(page, viewer, dialog.locator("summary").first, keys)
    _activate(
        page, viewer, dialog.get_by_text("Bare carrier · likely (disputed)", exact=False), keys
    )
    _activate(page, viewer, dialog.get_by_text("Unidentified · unknown", exact=False), keys)
    observation_text = dialog.inner_text()
    if os.getenv("IMPORT_WARNING_SHOTS"):
        dialog.locator("summary").first.evaluate("node => node.scrollIntoView({block:'center'})")
        _shot(page, viewer, keys, "observation")

    visit(page, viewer, f"#/catalogue?entry={entry}")
    until(page, "() => document.querySelector('.catalogue-entry')")
    catalogue_text = page.locator(".catalogue-entry").inner_text()
    _shot(page, viewer, keys, "catalogue")

    (hearing,) = history["visits"]
    assert tone["heard"] == 1 and hearing["snr_db"] == 40
    assert round(tone["duty"], 2) == round(hearing["duty"], 2) == 0.75, (
        "split visit lost on-air time"
    )
    assert "75%" in table_text and "75%" in observation_text
    for signal, text in ((tone, table_text), (history["signal"], header_text)):
        assert signal["suspect"] and "Possible receiver interference" in text
        assert "Disputed identification" not in text
        assert "An experimental detector limited" not in text
        assert "Possible type only" not in text
    assert _SIGNAL_LIST_WARNING in table_text
    assert _SIGNAL_WARNING in header_text
    assert any(o["detail"]["disputed"] and o["detail"]["capped"] for o in observations)
    assert any(o["detail"]["hint"] == "Bare carrier" for o in observations)
    assert "Confidence is limited to likely" in observation_text
    assert "Possible type only: Bare carrier" in observation_text
    assert all(o["detail"]["possible_overload"] for o in observations)
    assert any(f["failed"] for o in observations for f in o["detail"]["findings"])
    assert not artefact[0]["detail"]["possible_overload"]
    assert _CAPTURE_WARNING in observation_text
    assert "Clipped samples" not in observation_text and _PRIVATE not in observation_text
    assert saved["measurements"]["Encrypted"] == "No"
    assert saved["measurements"]["Clipped samples"] == "<0.001%"
    assert saved["measurements"]["Shape"] == "constant envelope"
    assert {w["label"]: w["count"] for w in saved["warnings"]} == {
        "Disputed identification": 1,
        "Clipped samples": 1,
    }
    assert _WEAK_WARNING in catalogue_text and "<0.001%" in catalogue_text


def check(page: Page, viewer: Viewer) -> None:
    _check(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _check(page, viewer, keys=True)
