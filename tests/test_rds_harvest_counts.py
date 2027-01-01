"""Harvest block totals from an invented RDS multiplex without programme audio."""

import numpy as np
import pytest

from airsweeper.harvest import decode, parse
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from tests.detectors.test_broadcast import CENTRE
from tests.test_rds_checks import RATE, _service


def _scan(folder, iq, width=180000):
    meta = write_scene(folder, "service", iq, CENTRE, RATE)
    modes = ["broadcast-fm"]
    if width == 180000:
        modes.append("metadata-rds")
    requests = parse([f"{CENTRE}:{width}:{mode}" for mode in modes])
    work = decode.Work(folder / "service.sigmf-meta", meta, requests, 0, False, folder, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    results = {request.decoder: row for (request, _), row in rows.items()}
    if "metadata-rds" in modes:
        # The public reader owns the examination for this tuning, not the
        # legacy detector on the same samples.
        legacy = results["broadcast-fm"]
        assert (legacy.checked_words, legacy.failures) == (0, None)
        assert not any(item.get("passed") for _, item in legacy.output)
        return results["metadata-rds"]
    return results["broadcast-fm"]


@pytest.mark.parametrize(("damaged", "expected"), [(False, (90, 0)), (True, (88, 2))])
def test_rds_harvest_counts_locked_words_once(tmp_path, monkeypatch, damaged, expected):
    row = _scan(tmp_path, _service(monkeypatch, damaged))
    (service,) = [item for _, item in row.output if item.get("passed")]
    assert service["blocks"] == expected[0]
    assert service["metadata_only"] and service["decoder"] == "metadata-rds"
    assert (row.checked_words, row.failures) == expected


@pytest.mark.parametrize(("width", "expected"), [(180000, (0, 0)), (40000, (0, None))])
def test_rds_harvest_counts_without_lock(tmp_path, width, expected):
    phase = 2 * np.pi * 19000 * np.arange(RATE) / RATE
    row = _scan(tmp_path, fm(6800 * np.sin(phase), RATE), width)
    assert row.visits == 1
    assert not any(item.get("passed") for _, item in row.output)
    assert (row.checked_words, row.failures) == expected
