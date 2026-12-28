"""Check the actual discriminator WAV with an invented transmission and no vocoder."""

import wave
from pathlib import Path

import numpy as np
import pytest

from airsweeper.listen.decoder import Dsd, decode
from airsweeper.listen.sync import Transmission
from airsweeper.synth.base import fm, fsk4


class _Reader(Dsd):
    def execute(self, command: list[str], folder: Path, seconds: float) -> None:
        (folder / "diagnostics").touch()
        (folder / "events").touch()


@pytest.mark.parametrize(
    ("mode", "sps", "inner", "offset", "neighbour"),
    [
        ("nxdn96", 10, 800, 2500, -8000),
        ("nxdn48", 20, 400, -2500, 4500),
        ("dpmr", 20, 350, 0, 4500),
    ],
)
def test_discriminator(
    tmp_path: Path, mode: str, sps: int, inner: int, offset: int, neighbour: int
) -> None:
    rate = 48000
    levels = np.tile([-3.0, -1.0, 1.0, 3.0], 600)
    np.random.default_rng(17).shuffle(levels)
    clean = fsk4(levels, sps, rate, inner, 0.2)
    shifted = clean * fm(np.full(clean.size, float(offset)), rate)
    # A weak carrier inside the bank but outside this mode's channel.
    iq = shifted + np.float32(0.08) * fm(np.full(clean.size, float(offset + neighbour)), rate)
    decode(_Reader(), tmp_path, Transmission(0, iq.size, 0, mode), iq)
    with wave.open(str(tmp_path / "input.wav")) as wav:
        assert wav.getframerate() == rate
        wav.setpos(rate // 10)
        pcm = np.frombuffer(wav.readframes(iq.size - 1), "<i2")
    assert np.max(np.abs(pcm.astype(float))) < 32767, "clipped discriminator"
    expected = np.angle(clean[1:] * clean[:-1].conj()) * rate / (2 * np.pi)
    # Four PCM units per Hz. Stay well inside half the distance to the next level.
    error = pcm / 4 - expected
    assert abs(error.mean()) < inner / 5, "carrier offset remains"
    assert np.sqrt(np.mean(error**2)) < inner / 3, "distorted or unfiltered symbols"
