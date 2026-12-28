"""Paired receiver stress scenes. Only the wanted signal fades, before noise and clipping."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import log10

import numpy as np

from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.interference import carrier
from airsweeper.synth.scene import Placement, mix


@dataclass(frozen=True, slots=True)
class Profile:
    rate_hz: int
    fading: str
    blocker_db: int
    format: str


PROFILES = (
    Profile(2_400_000, "Rayleigh", 30, "cu8"),
    Profile(8_000_000, "Rician", 40, "ci8"),
    Profile(10_000_000, "Rayleigh", 50, "ci8"),
)


def fade(iq: IQ, rate_hz: float, kind: str, seed: int) -> IQ:
    """Interpolate independent complex Gaussian taps at 25 Hz, with unit expected power."""
    rng = np.random.default_rng([seed, 25])
    step = max(1, round(rate_hz / 25))
    taps = rng.standard_normal((iq.size // step + 2, 2)).view(np.complex128).ravel()
    # Cosine and sine keep the sum of squared weights at one between taps.
    angle = np.arange(step) * (np.pi / (2 * step))
    a, b = np.cos(angle), np.sin(angle)
    direct = {"Rayleigh": 0.0, "Rician": 2.0}[kind]  # K = 4 for Rician
    out = np.empty_like(iq)
    for i, start in enumerate(range(0, iq.size, step)):
        part = iq[start : start + step]
        diffuse = (a[: part.size] * taps[i] + b[: part.size] * taps[i + 1]) / np.sqrt(2)
        out[start : start + step] = part * (direct + diffuse) / np.sqrt(1 + direct**2)
    return out


def stressed(target: Placement, centre: int, seconds: float, seed: int, profile: Profile) -> IQ:
    """Use the clean trial's waveform and noise, then drive about 0.1% of ADC values to the rails."""
    source = target.generator

    def make(rng: np.random.Generator, duration: float) -> IQ:
        return fade(source.make(rng, duration), source.rate_hz, profile.fading, seed)

    direction = 1 if target.centre_hz <= centre else -1
    wanted = replace(
        target,
        generator=replace(source, make=make),
        centre_hz=target.centre_hz + direction * 350,
        drift_hz=direction * 180,
    )
    # mix defines SNR in each signal's own width. Match absolute, not in-band, power.
    tone = Generator("carrier", 48_000, 1000, (0, 0), carrier)
    offset = round(source.width_hz / 2) + 12_500
    blocker = Placement(
        tone,
        target.centre_hz + direction * offset,
        target.snr_db + profile.blocker_db + 10 * log10(source.width_hz / tone.width_hz),
    )
    iq = mix([wanted, blocker], centre, profile.rate_hz, seconds, np.random.default_rng(seed))
    rail = np.quantile(np.abs(iq.view(np.float32)[::31]), 0.999)
    iq /= rail
    np.clip(iq.view(np.float32), -1, 1, out=iq.view(np.float32))
    return iq
