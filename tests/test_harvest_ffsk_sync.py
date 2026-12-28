"""One harvest row for each generated FFSK burst that holds the training and the word 3B28."""

from pathlib import Path

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_ffsk_sync
from airsweeper.harvest import decode, parse
from airsweeper.synth import telemetry
from airsweeper.synth.base import bits_of, fm
from airsweeper.synth.scene import mix, write_scene

RATE = 192_000
CENTRE = 460_000_000
HZ = 460_020_000
READER = "packet-ffsk-3b28"
LENGTH = 240 / 1200  # seconds of a generated burst


def _burst(seed=3, *, word=0x3B28, training=80):
    bits = np.random.default_rng(seed).integers(2, size=144)
    bits = np.r_[np.tile([1, 0], training // 2), bits_of(word, 16), bits]
    tones = np.repeat(np.where(bits, 1200, 1800), telemetry.RATE // 1200)
    return fm(1800 * np.sin(2 * np.pi * np.cumsum(tones) / telemetry.RATE), telemetry.RATE)


def _rows(folder: Path, placements, *, width=12_500, seconds=6.0, noise=0.005):
    iq = mix([], CENTRE, RATE, seconds, np.random.default_rng(6), noise_rms=noise, tilt_db=0)
    for onset, wave in placements:
        first = round(onset * RATE)
        part = resample_poly(wave, RATE // telemetry.RATE, 1)[: iq.size - first]
        shift = np.exp(2j * np.pi * (HZ - CENTRE) / RATE * np.arange(part.size))
        iq[first : first + part.size] += 0.2 * part * shift
    meta = write_scene(folder, "bursts", iq, CENTRE, RATE)
    requests = parse([f"{HZ}:{width}:{READER}"])
    path = folder / "bursts.sigmf-meta"
    work = decode.Work(path, meta, requests, 0, False, folder, True, raise_scan_errors=True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    return [
        item
        for _, row in sorted(rows.items(), key=lambda entry: entry[0][1])
        for kind, item in row.output
        if kind == "observations" and item["mode"] == "ffsk-3b28"
    ]


# The narrow channel is read a minute at a time, the wide one in windows of four seconds. A burst
# crosses the end of a window in both, and one the end of the minute.
@pytest.mark.parametrize("width", [12_500, 40_000])
def test_one_row_for_each_burst(tmp_path, width):
    onsets = [0.4, 0.65, 3.9, 7.7, 59.9]
    rows = _rows(tmp_path, [(t, _burst(n)) for n, t in enumerate(onsets)], width=width, seconds=62)
    assert [r["sample_offset"] / RATE for r in rows] == pytest.approx(onsets, abs=0.003)
    assert [r["duration_s"] for r in rows] == pytest.approx([LENGTH] * 5, abs=0.005)
    for row in rows:
        assert row["frequency_hz"] == HZ
        assert row["timing"] == "measurement" and "time_basis" not in row
        assert row["length_samples"] == round(row["duration_s"] * RATE)


def test_no_bits_leave_the_reader(tmp_path):
    [first] = _rows(tmp_path / "a", [(1, _burst(3))])
    [second] = _rows(tmp_path / "b", [(1, _burst(4))])
    assert set(first["facts"]) == {
        "certainty",
        "modulation",
        "symbol_rate",
        "sync_words",
        "offset_hz",
        "duration_s",
        "level_db",
        "complete",
    }
    assert first["facts"]["certainty"] == "measured" and first["facts"]["complete"]
    assert second["facts"] == pytest.approx(first["facts"], abs=20)


def test_two_words_without_a_pause_are_one_row(tmp_path):
    [row] = _rows(tmp_path, [(1, np.r_[_burst(3), _burst(4)])])
    assert row["duration_s"] == pytest.approx(2 * LENGTH, abs=0.005)
    assert row["facts"]["sync_words"] == 2


def test_burst_cut_by_the_recording(tmp_path):
    [row] = _rows(tmp_path, [(5.85, _burst())])
    assert row["duration_s"] == pytest.approx(0.15, abs=0.005)
    assert not row["facts"]["complete"]


def test_weak_burst_keeps_its_length(tmp_path):
    # About 5 dB over the noise in the channel. A limit 6 dB down would run on into the noise.
    rows = _rows(tmp_path, [(0.5 + n, _burst(n)) for n in range(5)], noise=0.45)
    assert [r["duration_s"] for r in rows] == pytest.approx([LENGTH] * 5, abs=0.012)


@pytest.mark.parametrize("word", [0xC4D7, 0x9A65, 0x2B4E, 0x3B28 ^ 0x1111])
def test_same_training_with_another_word(tmp_path, word):
    """The second fits the waveform of 3B28 at 0.8 of its own fit. The last differs in four bits."""
    placements = [(0.5 + n, _burst(n, word=word)) for n in range(5)]
    assert _rows(tmp_path, placements) == []


@pytest.mark.parametrize("kind", ["noise", "carrier", "training", "no training", "pulse train"])
def test_no_row_without_the_pattern(tmp_path, kind):
    match kind:
        case "noise":
            placements = []
        case "carrier":
            placements = [(1, np.ones(3 * telemetry.RATE))]
        case "training":
            turns = np.tile(np.repeat([1200, 1800], 40), 600)
            wave = fm(1800 * np.sin(2 * np.pi * np.cumsum(turns) / telemetry.RATE), telemetry.RATE)
            placements = [(1, wave)]
        case "no training":
            placements = [(0.5 + n, _burst(n, training=0)) for n in range(5)]
        case _:
            placements = [(1, telemetry.pulse_train(np.random.default_rng(3)))]
    assert _rows(tmp_path, placements) == []


def test_refuses_what_it_cannot_measure():
    with pytest.raises(ValueError, match="16 kS/s"):
        list(listen_ffsk_sync.read(np.zeros(8000, "c8"), 8000, "ffsk-3b28"))
