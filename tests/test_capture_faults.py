"""Capture faults on invented sweeps, from a SigMF sidecar to the catalogue."""

from dataclasses import replace

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.examine import Examiner
from airsweeper.model import Certainty
from airsweeper.sigmf import Reader, RecordingError, archive, read_meta, write_meta
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 150_000_000
RATE = 2_400_000


def scene(folder, kind, *, clip=False, seconds=2.0):
    iq = mix(
        [Placement(generators()[kind], CENTRE + 300_000, 60 if clip else 35)],
        CENTRE,
        RATE,
        seconds,
        np.random.default_rng(2),
        noise_rms=0.05 if clip else 0.001,
    )
    return write_scene(folder, kind, iq, CENTRE, RATE)


def examine(folder, meta, kind):
    write_meta(folder, meta)
    saved = read_meta(folder / f"{meta.name}.sigmf-meta")
    with Reader(folder, saved) as reader:
        return Examiner(reader, only=[kind]).run()


def test_capture_fault_splits_decoder_input(tmp_path):
    meta = scene(tmp_path, "pocsag")
    clean = examine(tmp_path, meta, "pocsag")
    assert any(o.named.certainty == Certainty.DECODED for o in clean.observations)
    gaps = tuple((n, 1) for n in range(RATE // 10, meta.samples, RATE // 10))
    cut = examine(tmp_path, replace(meta, gaps=gaps), "pocsag")
    assert not any(o.named.certainty == Certainty.DECODED for o in cut.observations), (
        "decoded across a recorded gap"
    )
    assert cut.gaps == gaps and cut.dropped == len(gaps)
    assert not cut.errors
    assert not any(o.possible_overload for o in clean.observations)
    assert clean.dropped == 0 and not clean.gaps
    assert cut.skipped_runs == len(gaps) + 1


def test_capture_fault_warning_without_artefact_detector(tmp_path):
    meta = scene(tmp_path, "carrier", clip=True)
    result = examine(tmp_path, meta, "carrier")
    assert any(o.named.type == "carrier" for o in result.observations)
    assert all(o.possible_overload for o in result.observations), "missing overload warning"
    db = Catalogue(tmp_path / "results.db")
    try:
        key = db.add_recording(meta, meta.samples * meta.sample_bytes)
        db.store(key, result)
        [(signal,)] = db.rows("SELECT id FROM signal WHERE type = 'carrier'")
        rows = db.observations(signal)
        assert rows and all(row["possible_overload"] for row in rows)
        same = db.add_recording(replace(meta, gaps=((RATE, 7),)), meta.samples * meta.sample_bytes)
        assert same == key
        assert all(row["dropped"] == 7 for row in db.observations(signal))
    finally:
        db.close()


def test_capture_fault_report_without_a_gap_position(tmp_path):
    meta = scene(tmp_path, "carrier")
    unchecked = examine(tmp_path, replace(meta, dropped=None), "carrier")
    assert unchecked.dropped is None
    result = examine(tmp_path, replace(meta, dropped=12), "carrier")
    assert result.observations and not result.errors
    assert result.dropped == 12 and not result.gaps
    assert not any(o.possible_overload for o in result.observations)


@pytest.mark.parametrize("compressed", [False, True])
def test_capture_fault_both_sides_stay_on_the_stored_clock(tmp_path, compressed):
    meta = replace(
        scene(tmp_path, "carrier", seconds=4.0), gaps=((0, 3), (2 * RATE, 11)), dropped=19
    )
    write_meta(tmp_path, meta)
    if compressed:
        meta = archive(tmp_path, meta, 0.001, True, keep_raw=True)
    result = examine(tmp_path, meta, "carrier")
    assert result.dropped == 19 and result.skipped_runs == 0 and not result.errors
    signals = [o.candidate for o in result.observations if o.named.type == "carrier"]
    assert len(signals) == 2
    first, second = signals
    assert first.id != second.id
    assert all(0 <= s.start < s.stop <= 2 for s in first.spans)
    assert all(2 <= s.start < s.stop <= 4 for s in second.spans)
    assert first.spans and second.spans
    assert [first.duty, second.duty] == pytest.approx([0.5, 0.5]), "section duty not rebased"


def test_capture_fault_clipped_runs_give_one_recording_warning(tmp_path):
    meta = replace(scene(tmp_path, "carrier", clip=True, seconds=4.0), gaps=((2 * RATE, 7),))
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=["carrier", "artefacts"]).run()
    assert result.dropped == 7 and not result.errors
    overloads = [o for o in result.observations if o.named.type == "overload"]
    assert len(overloads) == 1 and not overloads[0].possible_overload
    assert sum(o.named.type == "carrier" and o.possible_overload for o in result.observations) == 2


def test_capture_fault_bad_cut_cannot_be_treated_as_continuous(tmp_path):
    meta = scene(tmp_path, "carrier")
    with (
        Reader(tmp_path, replace(meta, gaps=((meta.samples + 1, 2),))) as reader,
        pytest.raises(RecordingError, match="loss marker"),
    ):
        Examiner(reader, only=["carrier"]).run()
