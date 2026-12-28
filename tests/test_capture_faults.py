"""Capture faults on invented sweeps, from a SigMF sidecar to the catalogue."""

from dataclasses import replace

import numpy as np

from airsweeper.catalogue import Catalogue
from airsweeper.examine import Examiner
from airsweeper.model import Certainty
from airsweeper.sigmf import Reader, read_meta, write_meta
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 150_000_000
RATE = 2_400_000


def scene(folder, kind, *, clip=False):
    iq = mix(
        [Placement(generators()[kind], CENTRE + 300_000, 60 if clip else 35)],
        CENTRE,
        RATE,
        2.0,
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
    assert clean.dropped is None and not clean.gaps


def test_capture_fault_warning_without_artefact_detector(tmp_path):
    meta = scene(tmp_path, "carrier", clip=True)
    result = examine(tmp_path, meta, "carrier")
    assert any(o.named.type == "carrier" for o in result.observations)
    assert all(o.possible_overload for o in result.observations), "missing overload warning"
    db = Catalogue(tmp_path / "results.db")
    try:
        key = db.add_recording(meta, meta.samples * meta.sample_bytes)
        db.store(key, result)
        rows = db.observations(key)
        assert rows and all(row["possible_overload"] for row in rows)
        same = db.add_recording(replace(meta, gaps=((RATE, 7),)), meta.samples * meta.sample_bytes)
        assert same == key
        assert all(row["dropped"] == 7 for row in db.observations(key))
    finally:
        db.close()


def test_capture_fault_report_without_a_gap_position(tmp_path):
    meta = scene(tmp_path, "carrier")
    result = examine(tmp_path, replace(meta, dropped=12), "carrier")
    assert result.observations and not result.errors
    assert result.dropped == 12 and not result.gaps
    assert not any(o.possible_overload for o in result.observations)
