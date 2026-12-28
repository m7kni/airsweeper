"""Sweep an invented FSK burst with different sample conventions."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.candidates import find
from airsweeper.cli import main
from airsweeper.sigmf import Reader, RecordingError, meta_path, write_meta
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import Survey, make_survey
from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.synth.timing import burst

CENTRE = 200_000_000
CHANNEL = CENTRE + 80_000
RATE = 384_000


def _scene() -> IQ:
    fsk = Generator("burst", 96_000, 25_000, (0, 0), burst)
    signal = Placement(fsk, CHANNEL, 36, start_s=0.6, seconds=0.04)
    return mix([signal], CENTRE, RATE, 1, np.random.default_rng(19))


def test_refuse_excessive_burst_before_move(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    incoming = tmp_path / "incoming"
    data = Folder(tmp_path / "data")
    iq = _scene()
    iq[round(0.6 * RATE) : round(0.64 * RATE)] *= 1024
    meta = write_scene(incoming, "burst", iq, CENTRE, RATE, format_="cf32_le")
    original = {path: path.read_bytes() for path in incoming.iterdir()}
    assert main(["import", "--move", "--data", str(data.root), str(incoming)]) == 1
    warning = capsys.readouterr().err
    assert "burst" in warning and "full scale" in warning
    assert {path: path.read_bytes() for path in incoming.iterdir()} == original
    assert not meta_path(data.recordings, meta.name).exists()


@pytest.mark.parametrize("bursts", [False, True])
def test_refuse_excessive_burst_already_in_store(tmp_path: Path, bursts: bool) -> None:
    # Existing recordings bypass import during preparation and reanalysis.
    iq = _scene()
    iq[round(0.6 * RATE) : round(0.64 * RATE)] *= 1024
    meta = write_scene(tmp_path, "burst", iq, CENTRE, RATE, format_="cf32_le")
    with Reader(tmp_path, meta) as reader, pytest.raises(RecordingError, match="full scale"):
        make_survey(reader, burst_map=bursts)


@pytest.mark.parametrize(("value", "reason"), [(np.nan, "non-finite"), (100j, "full scale")])
def test_failed_preparation_is_not_silence(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], value: complex, reason: str
) -> None:
    data = Folder(tmp_path / "data")
    iq = _scene()[:-128]  # end on a partial waterfall row
    iq[-64:] = value
    meta = write_scene(data.recordings, "broken", iq, CENTRE, RATE, format_="cf32_le")
    original = (data.recordings / meta.file).read_bytes()
    # The queue drains even if individual jobs fail. The worker must explain why.
    assert main(["analyse", "--data", str(data.root), "--once"]) == 0
    warning = capfd.readouterr().err
    assert "broken" in warning and reason in warning and "Traceback" not in warning
    assert not survey_path(data.root, meta.name).exists()
    assert (data.recordings / meta.file).read_bytes() == original


def test_sweep_declared_float_scale(tmp_path: Path) -> None:
    incoming = tmp_path / "incoming"
    data = Folder(tmp_path / "data")
    iq = _scene()
    meta = write_scene(incoming, "normal", iq, CENTRE, RATE, format_="cf32_le")
    with Reader(incoming, meta) as reader:
        normal = make_survey(reader)
    assert any(c.low_hz <= CHANNEL <= c.high_hz for c in find(normal))
    scaled = write_scene(incoming, "scaled", iq * 1024, CENTRE, RATE, format_="cf32_le")
    write_meta(incoming, replace(scaled, full_scale=2048, scale=0.5))
    assert main(["import", "--data", str(data.root), str(incoming)]) == 0
    assert main(["analyse", "--data", str(data.root), "--once"]) == 0
    for name in ("normal", "scaled"):
        saved = Survey.load(survey_path(data.root, name))
        np.testing.assert_array_equal(saved.mean_db, normal.mean_db)


@pytest.mark.parametrize("format_", ["ci8", "cu8", "ci16_le", "cf32_le"])
def test_sweep_sample_ranges(tmp_path: Path, format_: str) -> None:
    iq = _scene()
    if format_ == "cf32_le":
        iq *= 0.0001
        iq[12:16] = 12j  # isolated peaks in an otherwise very quiet recording
    meta = write_scene(tmp_path, "sample", iq, CENTRE, RATE, format_=format_)
    with Reader(tmp_path, meta) as reader:
        made = make_survey(reader)
    if format_ == "cf32_le":
        assert made.clip > 0 and made.noise_rms() < 0.00001
    else:
        assert any(c.low_hz <= CHANNEL <= c.high_hz for c in find(made))
