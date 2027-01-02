"""Generated Gen2 reader Queries and pulse lookalikes, through the sweep and its page."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from starlette.testclient import TestClient

from airsweeper.bench import Task, work
from airsweeper.cli import main
from airsweeper.config import Config
from airsweeper.detectors.base import Inventory, SliceSubject
from airsweeper.detectors.gen2 import _sidebands
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.gen2 import pie, query, query_train
from airsweeper.synth.keying import train
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.trial import analyse, examine_iq, one
from airsweeper.web import create_app

_CENTRE = 433_000_000
_CARRIER = 433_193_000
_RATE = 2_400_000
_SECONDS = 0.36


def _vector(*, width_us: float = 4.0, damaged: bool = False) -> IQ:
    # Table 6-32 and the five register taps in Annex F give CRC 10110 for
    # this 17-bit word. Neither the generator's CRC nor the reader supplies it.
    bits = "10000101001010011" + ("10111" if damaged else "10110")
    return pie([10.0, 27.5, 55.0] + [17.5 if bit == "1" else 10.0 for bit in bits], width_us)


def _scene(
    packet: IQ | None, *, level: float = 23.0, period_s: float = 0.004, on_s: float | None = None
) -> IQ:
    placed = []
    if packet is not None:
        fixture = Generator(
            "fixture",
            2_000_000,
            500_000,
            (0, 0),
            lambda rng, seconds: query_train(packet, seconds, rng, period_s),
        )
        placed.append(Placement(fixture, _CARRIER, level, seconds=on_s))
    return mix(placed, _CENTRE, _RATE, _SECONDS, np.random.default_rng(17))


@pytest.mark.parametrize(("tari", "modulation"), [(6.25, "DSB"), (12.5, "PR-ASK"), (25.0, "DSB")])
def test_recognises_a_range_of_gen2_query_timings(tari: float, modulation: str) -> None:
    scene = _scene(query(tari, modulation), level=15.0)
    observations = examine_iq(scene, _CENTRE, _RATE, ["rfid-gen2"])
    (match,) = [o for o in observations if o.named.type == "rfid-uhf"]
    assert abs(match.candidate.centre_hz - _CARRIER) < 6_000
    assert match.named.certainty == Certainty.MEASURED
    (evidence,) = [
        f.evidence for f in match.findings if f.evidence and f.evidence.type == "rfid-uhf"
    ]
    count = evidence.facts["queries"]
    assert isinstance(count, int) and count >= 2
    assert evidence.facts["tari_us"] == pytest.approx(tari, abs=0.75)
    assert not evidence.content


@pytest.mark.parametrize(
    "case", ["damaged", "calibration", "width", "single", "opcode", "unrelated", "noise"]
)
def test_requires_repeated_checked_queries(case: str) -> None:
    packet = {
        "damaged": lambda: _vector(damaged=True),
        "calibration": lambda: query(10.0, "DSB", trcal_tari=2.0),
        "width": lambda: _vector(width_us=1.0),
        "single": _vector,
        "opcode": lambda: query(10.0, "DSB", data="10010000000000000"),
        "unrelated": lambda: pie([8.0, 11.0, 15.0] * 9, width_us=4.0),
        "noise": lambda: None,
    }[case]()
    scene = _scene(packet, period_s=1.0, on_s=0.07) if case == "single" else _scene(packet)
    observations = examine_iq(scene, _CENTRE, _RATE, ["rfid-gen2"])
    if case != "noise":
        assert any(abs(o.candidate.centre_hz - _CARRIER) < 6_000 for o in observations)
    assert all(o.named.type != "rfid-uhf" for o in observations)
    assert not any(o.findings for o in observations)


def test_gen2_facts_reach_the_catalogue_and_page(tmp_path: Path) -> None:
    folder = Folder(tmp_path / "data")
    folder.make()
    folder.config.write_text("[storage]\nreserve_gb = 0.001\n")
    write_scene(tmp_path, "checked", _scene(_vector()), _CENTRE, _RATE)
    # Keep two artificial sources separate when the catalogue groups visits by frequency.
    write_scene(tmp_path, "damaged", _scene(_vector(damaged=True)), _CENTRE + _RATE, _RATE)
    args = ["--data", str(folder.root)]
    assert main(["import", *args, str(tmp_path)]) == 0
    assert main(["analyse", *args, "--once"]) == 0

    with closing(sqlite3.connect(folder.catalogue)) as db:
        assert db.execute("SELECT state FROM recording ORDER BY name").fetchall() == [
            ("done",),
            ("done",),
        ]
        rows = db.execute(
            "SELECT r.name, o.type, o.certainty, e.facts FROM observation o "
            "JOIN recording r ON r.id = o.recording JOIN evidence e ON e.observation = o.id "
            "WHERE e.detector = 'rfid-gen2'"
        ).fetchall()
        ((name, type_id, certainty, raw),) = rows
        assert (name, type_id, certainty) == ("checked", "rfid-uhf", Certainty.MEASURED)
        facts = json.loads(raw)
        assert set(facts) == {"queries", "tari_us"}
        assert facts["queries"] >= 2
        assert facts["tari_us"] == pytest.approx(10.0, abs=0.75)
        assert db.execute(
            "SELECT count(*) FROM content WHERE detector = 'rfid-gen2'"
        ).fetchone() == (0,)

    with TestClient(
        create_app(folder, Config()), base_url="http://localhost", client=("127.0.0.1", 50_000)
    ) as page:
        assert page.get("/").status_code == 200
        assert page.get("/api/status").json()["synthetic"]
        signals = page.get("/api/signals", params={"type": "rfid-uhf"}).json()["signals"]
        (signal,) = signals
        assert signal["certainty"] == "measured"
        assert [item["id"] for item in signal["named_by"]] == ["timing"]
        detail = page.get(f"/api/signals/{signal['id']}").json()
        found = [
            (observation["recording_name"], evidence["facts"], observation["content"])
            for observation in detail["observations"]
            for evidence in observation["evidence"]
            if evidence["detector"] == "rfid-gen2"
        ]
        assert found == [("checked", facts, [])]


def test_gen2_companion_suppression_keeps_measured_signal(tmp_path: Path) -> None:
    # Replay the clean benchmark's seed 15001 at 15 dB. The search finds
    # a slightly higher peak in a wider envelope around the measured carrier.
    carrier = 867_915_808
    placed = [Placement(generators()["rfid-uhf"], carrier, 15.0)]
    iq = mix(placed, carrier, _RATE, 1.0, np.random.default_rng(15_001))
    write_scene(tmp_path, "companions", iq, carrier, _RATE)
    folder = Folder(tmp_path / "data")
    folder.make()
    folder.config.write_text("[storage]\nreserve_gb = 0.001\n")
    args = ["--data", str(folder.root)]
    assert main(["import", *args, str(tmp_path)]) == 0
    assert main(["analyse", *args, "--once"]) == 0

    with closing(sqlite3.connect(folder.catalogue)) as db:
        assert db.execute("SELECT state FROM recording").fetchall() == [("done",)]
        assert db.execute(
            "SELECT certainty FROM observation WHERE type = 'rfid-uhf'"
        ).fetchall() == [(Certainty.MEASURED,)]
        signals = db.execute(
            "SELECT centre_hz, certainty FROM signal WHERE type = 'rfid-uhf'"
        ).fetchall()
        assert signals, "measured Gen2 carrier is missing from the catalogue signal list"
        ((centre, certainty),) = signals
        assert abs(centre - carrier) < 6_000
        assert certainty == Certainty.MEASURED
        assert db.execute(
            "SELECT 1 FROM observation WHERE inside = 1 AND type IS NULL AND signal IS NULL"
            " AND centre_hz BETWEEN ? AND ?",
            (carrier - 25_000, carrier + 25_000),
        ).fetchone(), "unnamed companions should still be absent from the signal list"


def test_gen2_companion_suppression_matches_visible_trial_rows() -> None:
    # With no detectors, the same capture's stronger narrow candidate is
    # still a companion. It must not beat the visible envelope in scoring.
    near, rows = one("rfid-uhf", 15.0, seed=15_001, detectors=())
    assert near is not None, "the envelope should still be visible"
    assert not near.inside, "trial selected an observation hidden from the catalogue"
    assert near in rows
    assert any(row.inside for row in rows), "trial diagnostics dropped suppressed companions"


def test_gen2_companion_suppression_benchmark_counts_visible_rows() -> None:
    _, rows = one("rfid-uhf", 15.0, seed=15_001)
    result = work(Task("type", "rfid-uhf", 15.0, 15_001))
    assert result.found and result.level == Certainty.MEASURED
    assert result.candidates == sum(not row.inside for row in rows), (
        "benchmark counted hidden observations"
    )


def _fixed_queries(*, damaged: bool = False, with_ofdm: bool = False) -> IQ:
    # Fix the gaps between rounds without changing the independently checked Query vector.
    clock = Mock(spec=np.random.Generator)
    clock.uniform.return_value = 1.0
    packet = _vector(damaged=damaged)
    fixture = Generator(
        "fixture", 2_000_000, 500_000, (0, 0), lambda rng, n: query_train(packet, n, clock)
    )
    placed = [Placement(fixture, _CARRIER, 23.0)]
    if with_ofdm:
        placed.append(Placement(generators()["ofdm"], _CENTRE - 480_000, 15.0))
    return mix(placed, _CENTRE, _RATE, _SECONDS, np.random.default_rng(17))


def test_fixed_query_train_reaches_page(tmp_path: Path) -> None:
    folder = Folder(tmp_path / "data")
    folder.make()
    folder.config.write_text("[storage]\nreserve_gb = 0.001\n")
    write_scene(tmp_path, "fixed", _fixed_queries(), _CENTRE, _RATE)
    write_scene(tmp_path, "damaged", _fixed_queries(damaged=True), _CENTRE + _RATE, _RATE)
    write_scene(tmp_path, "neighbour", _fixed_queries(with_ofdm=True), _CENTRE + 2 * _RATE, _RATE)
    args = ["--data", str(folder.root)]
    assert main(["import", *args, str(tmp_path)]) == 0
    assert main(["analyse", *args, "--once"]) == 0

    with closing(sqlite3.connect(folder.catalogue)) as db:
        assert db.execute("SELECT state FROM recording ORDER BY name").fetchall() == [("done",)] * 3
        rows = db.execute(
            "SELECT r.name, e.certainty, e.facts FROM evidence e "
            "JOIN observation o ON o.id = e.observation JOIN recording r ON r.id = o.recording "
            "WHERE e.detector = 'rfid-gen2' ORDER BY r.name"
        ).fetchall()
        assert [(name, certainty) for name, certainty, _ in rows] == [
            ("fixed", Certainty.MEASURED),
            ("neighbour", Certainty.MEASURED),
        ]
        facts = json.loads(rows[0][2])
        assert set(facts) == {"queries", "tari_us"}
        assert facts["queries"] >= 2
        assert facts["tari_us"] == pytest.approx(10.0, abs=0.75)

    with TestClient(
        create_app(folder, Config()), base_url="http://localhost", client=("127.0.0.1", 50_000)
    ) as page:
        result = page.get("/api/signals", params={"type": "rfid-uhf"})
        assert result.status_code == 200
        signals = result.json()["signals"]
        fixed = [s for s in signals if abs(s["centre_hz"] - _CARRIER) < 6_000]
        assert fixed, "checked fixed-interval Queries are missing from the signal list"
        (signal,) = fixed
        assert signal["certainty"] == "measured"
        detail = page.get(f"/api/signals/{signal['id']}").json()
        (observation,) = detail["observations"]
        assert observation["recording_name"] == "fixed"
        assert not observation["content"]
        (reading,) = [e for e in observation["evidence"] if e["detector"] == "rfid-gen2"]
        assert reading["facts"] == facts

        ofdm = page.get("/api/signals", params={"type": "ofdm"}).json()["signals"]
        assert not any(abs(s["centre_hz"] - _CARRIER) < 100_000 for s in ofdm)
        (nearby,) = [
            s for s in ofdm if abs(s["centre_hz"] - (_CENTRE + 2 * _RATE - 480_000)) < 6_000
        ]
        assert nearby["certainty"] == "measured"


def test_wide_sideband_checks_share_short_reads_in_common_airtime():
    rate = 10_000_000
    spans = (Span(4, 5), Span(25, 26), Span(56, 57))
    reader = Candidate(0, -10000, 10000, 0, 50, -10, 1, (Span(3, 58),))
    right = Candidate(1, 290000, 310000, 300000, 20, -20, 0.05, spans)
    left = replace(right, id=2, low_hz=-310000, high_hz=-290000, centre_hz=-300000)
    source = Mock()

    def read(start, count):
        assert count <= rate // 10
        assert any(s.start <= start / rate < s.stop for s in spans)
        t = np.arange(count) / rate
        marks = t % 0.004 < 0.001
        # Two pairs of sidebands with the same edges on one carrier.
        return (
            1 + 0.2 * marks * (np.cos(2 * np.pi * 40000 * t) + np.cos(2 * np.pi * 300000 * t))
        ).astype(np.complex64)

    source.read.side_effect = read
    survey = Mock(rate_hz=rate, seconds=60, centre_hz=0)
    subject = SliceSubject(survey, (reader, left, right), source)
    assert set(_sidebands(subject, reader, 0)) == {1, 2}
    assert source.read.call_count == 3


_READER_CENTRE = 866_535_465


def test_reader_capture_has_no_am_voice() -> None:
    scene = [Placement(generators()["rfid-uhf"], _READER_CENTRE, 20.0)]
    seen = analyse(
        scene,
        _READER_CENTRE,
        2.0,
        1,
        rate_hz=2_400_000,
        detectors=["rfid-gen2", "am-voice"],
    )
    am = [
        o
        for o in seen
        if o.named.type == "am-voice"
        or any(f.evidence and f.evidence.type == "am-voice" for f in o.findings)
    ]
    assert not am, "reader capture named AM voice"


def test_reader_capture_hides_own_sidebands_and_keeps_independent_signal() -> None:
    independent = _READER_CENTRE + 290_000
    scene = [
        Placement(generators()["rfid-uhf"], _READER_CENTRE, 20.0),
        Placement(generators()["ook-device"], independent, 22.0),
    ]
    seen = analyse(scene, _READER_CENTRE, 2.0, 1, rate_hz=2_400_000)
    visible = [o for o in seen if not o.inside]
    reader = [o for o in visible if o.named.type == "rfid-uhf"]
    other = [o for o in visible if o.named.type == "ook-device"]
    assert len(reader) == 1 and abs(reader[0].candidate.centre_hz - _READER_CENTRE) < 6_000
    assert len(other) == 1 and abs(other[0].candidate.centre_hz - independent) < 6_000
    extras = [
        (o.named.type, o.candidate.centre_hz - _READER_CENTRE)
        for o in visible
        if id(o) not in {id(reader[0]), id(other[0])}
    ]
    assert not extras, f"reader left own pieces visible: {extras}"


def test_reader_sideband_channel_checks_keep_independent_signal_visible() -> None:
    # An independent keyed word overlaps a reader sideband and still receives
    # a LIKELY mirror match. Channel checks prove the measured word and keep it.
    centre, rate = 866_000_000, 2_000_000
    rng = np.random.default_rng(1)
    packet = query(24, "DSB")
    iq = np.ones(round(rate * 1.5), np.complex64)
    at = 3000
    while at + len(packet) < len(iq):
        iq[at : at + len(packet)] = packet
        at += rng.choice([4800, 11600])
    noise = rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq))
    iq = ((iq + 0.01 * noise) * 0.5).astype(np.complex64)
    offset = 367_188
    word = train(0.0004, rate, repeats=6, remote=True)
    start = round(0.4 * rate)
    iq[start : start + len(word)] += (
        0.02 * word * np.exp(2j * np.pi * offset * np.arange(len(word)) / rate)
    )
    seen = examine_iq(iq, centre, rate, detectors=["rfid-gen2", "srd"])
    reader = next(o for o in seen if o.named.type == "rfid-uhf")
    inventory = next(
        f.evidence for f in reader.findings if f.evidence and isinstance(f.evidence, Inventory)
    )
    matches = [
        o
        for o in seen
        if not o.inside
        and o.named.type == "ook-device"
        and abs(o.candidate.centre_hz - centre - offset) < 4_000
    ]
    assert len(matches) == 1, "independent measured word was hidden with the reader sideband"
    match = matches[0]
    assert match.named.certainty == Certainty.MEASURED
    assert inventory.sidebands[match.candidate.id] == Certainty.LIKELY
    assert any(
        f.detector == "srd"
        and f.evidence
        and f.evidence.type == "ook-device"
        and f.evidence.certainty == Certainty.MEASURED
        for f in match.findings
    )
