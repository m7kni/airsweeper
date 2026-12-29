from __future__ import annotations

import weakref
from pathlib import Path

import numpy as np
import pytest

from airsweeper.live import dsp, vfo
from airsweeper.sources import synthetic
from airsweeper.synth.base import fm


def _tone(frames: list[vfo.Frame], hz: int) -> None:
    assert all(f.rate_hz == 16_000 and len(f.pcm) == 640 for f in frames)
    audio = np.frombuffer(b"".join(f.pcm for f in frames), "<i2")
    power = np.abs(np.fft.rfft(audio * np.hanning(len(audio)))) ** 2
    frequencies = np.fft.rfftfreq(len(audio), 1 / 16_000)
    assert power[np.abs(frequencies - hz) < 15].sum() > 0.97 * power.sum()


def test_one_capture_two_independent_receivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    centre = 145_000_000
    a, b = centre - 400_000, centre + 300_000
    # Two plain carriers, no speech. Tune off each by a different amount so
    # a swapped or duplicated audio stream cannot pass the pitch checks.
    monkeypatch.setattr(synthetic, "WORLD", (("carrier", a, 55), ("carrier", b, 40)))
    source = synthetic.Synthetic()
    info = source.describe()
    rate = info.rates[0]
    path = tmp_path / "iq"
    source.capture(centre, rate, 0.6, 0, path)
    source.close()
    bank = vfo.Bank(centre, rate, round(rate * info.usable))
    bank.tune(0, a - 113, "cw")
    bank.tune(1, b + 127, "cw")
    frames = []
    with path.open("rb") as stream:
        while block := stream.read(4 * 8191):
            frames.extend(bank.feed(dsp.samples(block, info.format)))
    assert len(frames) == 30
    _tone([pair[0] for pair in frames[2:]], 813)
    _tone([pair[1] for pair in frames[2:]], 573)
    assert all(14 < pair[0].dbfs - pair[1].dbfs < 16 for pair in frames[2:])


def test_rejected_tune_squelch_and_removal_leave_other_audio_unchanged() -> None:
    rate = 250_000
    centre = 100_000_000
    bank = vfo.Bank(centre, rate, 200_000)
    reference = vfo.Bank(centre, rate, 200_000)
    for receiver in (bank, reference):
        receiver.tune(1, centre + 13, "cw")
    bank.tune(0, centre, "cw", squelch_dbfs=-10)
    carrier = np.complex64(0.25) * fm(np.zeros(rate // 10), rate)
    with pytest.raises(ValueError, match="usable"):
        bank.tune(0, centre + 99_900, "cw")
    with pytest.raises(ValueError, match="VFO"):
        bank.tune(2, centre, "cw")
    for threshold in (None, -20, -10):
        if threshold is not None:
            bank.tune(0, centre, "cw", squelch_dbfs=threshold)
        pairs = list(bank.feed(carrier))
        assert [pair[1] for pair in pairs] == [pair[1] for pair in reference.feed(carrier)]
        frame = pairs[-1][0]
        assert frame.dbfs == pytest.approx(-12.04, abs=0.02)
        assert frame.squelched == (threshold != -20)
        assert (frame.pcm == bytes(640)) == frame.squelched
    bank.tune(0, centre + 50_000, "cw", squelch_dbfs=-40)
    moved = list(bank.feed(carrier))
    assert moved[-1][0].squelched
    assert [pair[1] for pair in moved] == [pair[1] for pair in reference.feed(carrier)]
    bank.remove(0)
    assert list(bank.feed(carrier)) == list(reference.feed(carrier))


def test_wide_meter_is_metadata_only_alongside_narrow_audio() -> None:
    rate = 480_000
    centre = 100_000_000
    bank = vfo.Bank(centre, rate, 400_000)
    bank.tune(0, centre - 100_000, "wfm", squelch_dbfs=-20)
    bank.tune(1, centre + 100_000, "nfm")
    t = np.arange(rate // 2) / rate
    wide = np.complex64(0.25) * fm(-100_000 + 70_000 * np.sin(2 * np.pi * 2000 * t), rate)
    narrow = np.complex64(0.5) * fm(100_000 + 2500 * np.sin(2 * np.pi * 950 * t), rate)
    pairs = list(bank.feed(wide + narrow))[3:]
    _tone([pair[1] for pair in pairs], 950)
    for pair in pairs:
        meter = pair[0]
        assert meter.dbfs == pytest.approx(-12.04, abs=0.1)
        assert not meter.squelched
        assert meter.rate_hz is None and meter.pcm == b""
    assert list(bank.feed(narrow))[-1][0].squelched


def test_partial_hop_does_not_hold_the_entire_source_read() -> None:
    bank = vfo.Bank(100_000_000, 250_000, 200_000)
    bank.tune(0, 100_000_000, "cw")
    iq = np.zeros(250_001, np.complex64)
    original = weakref.ref(iq)
    assert sum(1 for _ in bank.feed(iq)) == 50
    del iq
    assert original() is None
    # The single trailing sample is still counted towards the next frame.
    assert len(list(bank.feed(np.zeros(4999, np.complex64)))) == 1


def test_memory_bounds_and_bad_controls() -> None:
    with pytest.raises(ValueError, match="MHz"):
        vfo.Bank(100_000_000, 1_000_000_000, 1_000_000)
    bank = vfo.Bank(100_000_000, 250_000, 200_000)
    with pytest.raises(ValueError, match="squelch"):
        bank.tune(0, 100_000_000, "cw", squelch_dbfs=float("nan"))
    with pytest.raises(ValueError, match="mode"):
        bank.tune(0, 100_000_000, "unknown")
