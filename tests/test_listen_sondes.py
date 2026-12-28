"""Invented sonde reports through the private channel reader and its WAV boundary."""

import io
import json
import wave
from datetime import UTC, datetime, timedelta
from subprocess import CompletedProcess

import numpy as np
import pytest

from airsweeper import listen_sondes
from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut
from airsweeper.listen_metadata import normalise
from airsweeper.synth import sondes
from airsweeper.synth.base import fm


def _decode(tmp_path, monkeypatch, iq, mode, rate, frames=()):
    wavs = []

    def run(args, *, input, **kwargs):
        wavs.append(input)
        stdout = "\n".join(json.dumps(dict(row, id="TEST", type=mode)) for row in frames).encode()
        return CompletedProcess(args, 0, stdout=stdout)

    monkeypatch.setattr(listen_sondes.subprocess, "run", run)
    cut = Cut(
        tmp_path / "absent",
        datetime(2000, 1, 1, tzinfo=UTC),
        rate,
        403_000_000,
        rate,
        "ci8",
        128,
        123,
        123 + len(iq),
        (),
    )
    batch = decode_channel(cut, cut.centre, iq, mode, work=tmp_path, channel_rate=rate)
    (wav,) = wavs
    return cut, batch, wav


def _invented_fix(rng):
    lat, lon = rng.random(2)
    return {"lat": float(lat), "lon": float(lon), "sats": 8}


def test_sonde_position_kinematics(tmp_path, monkeypatch):
    rng = np.random.default_rng(5)
    iq = sondes.rs41(rng, 3)
    fix = _invented_fix(rng)
    _, batch, _ = _decode(
        tmp_path,
        monkeypatch,
        iq,
        "rs41",
        48_000,
        [dict(fix, frame=7, alt=-12, vel_h=2.5, heading=90), dict(fix, frame=8, vel_h=0)],
    )
    first, second = (normalise(row, "rs41", "positions") for row in batch.positions)
    keys = ("altitude_m", "speed_kmh", "course_deg")
    assert tuple(first.get(k) for k in keys) == (-12, 9, 90), "missing or wrong sonde kinematics"
    assert second["speed_kmh"] == 0
    assert "altitude_m" not in second and "course_deg" not in second
    assert first["decoded"]["telemetry"]["vel_h"] == 2.5


def test_sonde_gps_timing(tmp_path, monkeypatch):
    rng = np.random.default_rng(5)
    iq = sondes.rs41(rng, 5)
    frames: list[dict[str, int | str | float]] = [
        {"frame": 7, "datetime": "2001-01-01T23:59:59.250Z"},
        {"frame": 8, "datetime": "2001-01-02T00:00:00.500Z"},
        {"frame": 10, "datetime": "invalid"},
    ]
    for row in frames:
        row.update(_invented_fix(rng))
    cut, batch, _ = _decode(tmp_path, monkeypatch, iq, "rs41", 48_000, frames)
    times = [
        (datetime.fromisoformat(row["utc"]) - cut.start).total_seconds() for row in batch.positions
    ]
    assert times == [0, 1.25, 3.25], "sonde trail times did not follow GPS and frame spacing"
    assert [row["sample_offset"] for row in batch.positions] == [123, 60_123, 156_123]
    assert [row["decoded"]["time_window_s"] for row in batch.positions] == [5, 3.75, 1.75]


@pytest.mark.parametrize(
    ("mode", "rate", "numbers"),
    [
        ("rs41", 48_000, [65535, 0, 2]),
        ("dfm", 50_000, [512, 513, 515]),
        ("m10", 48_080, [512, 513, 515]),
        ("m20", 48_000, [512, 513, 515]),
    ],
)
def test_sonde_frame_timing(tmp_path, monkeypatch, mode, rate, numbers):
    iq = getattr(sondes, mode)(np.random.default_rng(5), 4)
    # Later GPS time is outside this cut; the then-increasing frame counter is still usable.
    frames = [
        {"frame": frame, "datetime": f"2001-01-01T00:00:{second:02}Z"}
        for frame, second in zip(numbers, (0, 20, 40), strict=True)
    ]
    cut, batch, _ = _decode(tmp_path, monkeypatch, iq, mode, rate, frames)
    expected_times = [(cut.start + timedelta(seconds=s)).isoformat() for s in (0, 1, 3)]
    assert [r["utc"] for r in batch.messages] == expected_times, "sonde frame spacing was lost"


@pytest.mark.parametrize(
    ("mode", "target", "wanted", "unwanted"),
    [("rs41", 48_000, 800, 5000), ("m20", 96_000, 3000, 12000)],
)
def test_sonde_discriminator_band_limit(tmp_path, monkeypatch, mode, target, wanted, unwanted):
    rate = 48_000
    t = np.arange(rate // 2) / rate
    iq = fm(1300 * (np.sin(2 * np.pi * wanted * t) + np.sin(2 * np.pi * unwanted * t)), rate)
    _, _, wav = _decode(tmp_path, monkeypatch, iq, mode, rate)
    with wave.open(io.BytesIO(wav), "rb") as pcm:
        assert pcm.getframerate() == target
        audio = np.frombuffer(pcm.readframes(pcm.getnframes()), "<i2")
    # Use a steady-state interval with a whole number of cycles of both tones.
    window = audio[target // 20 : target * 9 // 20]
    spectrum = 2 * np.abs(np.fft.rfft(window)) / len(window)
    useful, rejected = (spectrum[freq * len(window) // target] for freq in (wanted, unwanted))
    assert useful > 100
    assert rejected < useful * 0.1, "out-of-band FM remained in decoder audio"
