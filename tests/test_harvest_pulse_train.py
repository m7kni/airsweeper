"""One harvest row for each time that a generated pulse train is on the air."""

from pathlib import Path

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_pulse_train
from airsweeper.harvest import decode, parse
from airsweeper.synth import telemetry
from airsweeper.synth.scene import mix, write_scene

RATE = 200_000
CENTRE = 460_000_000
HZ = 460_020_000
READER = "packet-pulse-12"


def _transmission(seed=3, before=1.4, after=1.6, *, bad=False):
    """Words between two stretches of bare carrier, as one transmission."""
    words = telemetry.pulse_train(np.random.default_rng(seed), bad=bad)
    words = resample_poly(words, RATE // 8000, telemetry.RATE // 8000)
    return np.r_[np.ones(round(before * RATE)), words, np.ones(round(after * RATE))]


def _rows(folder: Path, placements, *, width=11_000, tune=HZ, seconds=10.0):
    iq = mix([], CENTRE, RATE, seconds, np.random.default_rng(6), noise_rms=0.005, tilt_db=0)
    for onset, wave in placements:
        first = round(onset * RATE)
        part = wave[: iq.size - first]
        shift = np.exp(2j * np.pi * (HZ - CENTRE) / RATE * np.arange(part.size))
        iq[first : first + part.size] += 0.2 * part * shift
    meta = write_scene(folder, "trains", iq, CENTRE, RATE)
    requests = parse([f"{tune}:{width}:{READER}"])
    work = decode.Work(
        folder / "trains.sigmf-meta", meta, requests, 0, False, folder, True, raise_scan_errors=True
    )
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    return [
        item
        for _, row in sorted(rows.items(), key=lambda entry: entry[0][1])
        for kind, item in row.output
        if kind == "messages" and item["mode"] == "pulse-12"
    ]


# The narrow channel is read a minute at a time, the wide one in windows of four seconds. A train
# starts just before the end of a window in both, and one before the minute ends.
@pytest.mark.parametrize("width", [11_000, 40_000])
def test_one_row_for_each_time_on_the_air(tmp_path, width):
    wave = _transmission()
    onsets = [3.9, 20.1, 36.3, 58.2]
    rows = _rows(tmp_path, [(t, wave) for t in onsets], width=width, seconds=66)
    assert [r["sample_offset"] / RATE for r in rows] == pytest.approx(onsets, abs=0.004)
    assert [r["duration_s"] for r in rows] == pytest.approx([wave.size / RATE] * 4, abs=0.006)
    for row in rows:
        assert row["frequency_hz"] == HZ
        assert row["timing"] == "measurement" and "time_basis" not in row
        assert row["length_samples"] == round(row["duration_s"] * RATE)
        assert row["passed"] is None and row.get("check") is None
        assert row["partial_decode"]["reason"] == "repeat_only"
        fields = row["decoded"]
        assert fields["frame_bits"] == 12 and len(bytes.fromhex(fields["frame_hex"])) == 2
        assert abs(fields["offset_hz"]) < 100
        assert fields["repeats"] >= 4 and fields["complete"]
        assert fields["symbol_rate"] == pytest.approx(472.2, rel=0.005)


def test_train_cut_by_the_recording(tmp_path):
    wave = _transmission()
    rows = _rows(tmp_path, [(0, wave[RATE:]), (7.5, wave)])
    assert [r["sample_offset"] / RATE for r in rows] == pytest.approx([0, 7.5], abs=0.004)
    assert [r["duration_s"] for r in rows] == pytest.approx([wave.size / RATE - 1, 2.5], abs=0.006)
    assert not any(r["decoded"]["complete"] for r in rows)


def test_two_codes_in_one_transmission_are_separate_rows(tmp_path):
    first, second = _transmission(3, 0.5, 0), _transmission(4, 0, 0.5)
    rows = _rows(tmp_path, [(2, np.r_[first, second])])
    assert len(rows) == 2
    assert len({row["decoded"]["frame_hex"] for row in rows}) == 2
    for row in rows:
        assert row["duration_s"] == pytest.approx((first.size + second.size) / RATE, abs=0.006)
        assert row["decoded"]["repeats"] >= 4
    assert sum(row["decoded"]["repeats"] for row in rows) >= 10


def test_train_with_short_fades_is_one_row(tmp_path):
    wave = _transmission()
    for at in (0.6, 2.4):  # one before the words and one after them
        wave[round(at * RATE) : round((at + 0.012) * RATE)] *= 0.05
    [row] = _rows(tmp_path, [(2, wave)])
    assert row["duration_s"] == pytest.approx(wave.size / RATE, abs=0.006)


@pytest.mark.parametrize("kind", ["noise", "carrier", "changing words", "ffsk", "beside"])
def test_no_row_without_a_train(tmp_path, kind):
    tune = HZ
    match kind:
        case "noise":
            placements = []
        case "carrier":
            placements = [(1, np.ones(5 * RATE))]
        case "changing words":
            placements = [(1, _transmission(bad=True))]
        case "ffsk":
            wave = telemetry.ffsk(np.random.default_rng(3))
            placements = [(1 + n, resample_poly(wave, 25, 6)) for n in range(6)]
        case _:
            # The upper sideband of the train falls into this channel, the train does not.
            placements, tune = [(1, _transmission())], HZ + 4800
    assert _rows(tmp_path, placements, tune=tune) == []


def test_refuses_what_it_cannot_measure():
    with pytest.raises(ValueError, match="16 kS/s"):
        list(listen_pulse_train.read(np.zeros(8000, "c8"), 8000, "pulse-12"))
