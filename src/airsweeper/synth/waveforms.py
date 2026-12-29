"""Invented baseband shapes, not messages, for waveform retrieval trials."""

import numpy as np
from scipy.signal import resample_poly

from .base import IQ, dibits_to_levels, fm, fsk4, gfsk, random_bits, rrc_taps, shape, unit

# Each shape fixes the modulation and its physical settings, never the payload.
SHAPES = (
    ("carrier", 16, 0),
    ("am", 16, 1800),
    ("am", 16, 4200),
    ("sweep", 16, 3500),
    ("sweep", 16, 8000),
    ("gfsk", 32, 1000),
    ("gfsk", 32, 2600),
    ("gfsk", 16, 4100),
    ("gfsk", 8, 6200),
    ("fsk4", 32, 700),
    ("fsk4", 16, 1450),
    ("fsk4", 8, 2600),
    ("qpsk", 32, 0),
    ("qpsk", 16, 0),
    ("qpsk", 8, 0),
    ("qpsk", 4, 0),
)
PROFILES = ("reference", "shift", "drift", "fade", "level", "rate", "ci8", "combined")


def cut(index: int, seed: int, profile: str) -> IQ:
    """Generate an independent 10 dB cut, always returned at 48 kS/s."""
    if profile not in PROFILES:
        raise ValueError("unknown waveform profile")
    rng = np.random.default_rng([seed, index])
    combined = profile == "combined"
    factor = 2 if combined or profile == "rate" else 1
    rate = 48_000 * factor
    n = 8192 * factor
    t = np.arange(n) / rate
    phase = rng.random()
    kind, period, deviation = SHAPES[index]
    sps = period * factor
    bits = random_bits(rng, 2 * n // sps)
    if kind == "gfsk":
        iq = gfsk(bits[: n // sps], sps, rate, deviation, 0.5)
    elif kind == "fsk4":
        iq = fsk4(dibits_to_levels(bits), sps, rate, deviation, 0.35)
    elif kind == "qpsk":
        symbols = (2 * bits.astype(float) - 1).reshape(-1, 2)
        iq = shape(symbols[:, 0] + 1j * symbols[:, 1], sps, rrc_taps(sps, 0.35))
    elif kind == "sweep":
        iq = fm(deviation * (2 * ((t * 120 + phase) % 1) - 1), rate)
    else:
        iq = (1 + 0.85 * np.cos(2 * np.pi * (deviation * t + phase))).astype(complex)
    shift = rng.uniform(-9000, 9000) if combined or profile == "shift" else 0
    drift = 450 if combined or profile == "drift" else 0
    iq = unit(iq) * fm(shift + drift * np.linspace(-0.5, 0.5, n), rate)
    if combined or profile == "fade":
        iq = unit(iq * (1 + 0.55 * np.sin(2 * np.pi * (17 * t + phase))))
    if factor > 1:
        iq = resample_poly(iq, 1, factor)
    noise = rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)
    iq = iq + noise * np.sqrt(np.mean(abs(iq) ** 2) / 20)
    iq *= 0.08 if combined or profile == "level" else 0.25
    if combined or profile == "ci8":
        pairs = np.stack([iq.real, iq.imag])
        i, q = np.clip(np.rint(127 * pairs), -128, 127).astype(np.int8)
        iq = (i + 1j * q) / 127
    return iq.astype(np.complex64)
