"""Invented protocol-only recordings for the offline decoder image checks."""

import binascii

import numpy as np
from scipy import signal

from airsweeper.synth import amateur, broadcast, lora, weak_modes
from airsweeper.synth.base import IQ, fm


def tones(mode: str) -> IQ:
    """One slot centred at 1500 Hz above the USB dial."""
    make, seconds = (amateur.ft8, 15.0) if mode == "ft8" else (weak_modes.ft4, 7.5)
    x = make(np.random.default_rng(3), seconds)
    return (x * np.exp(2j * np.pi * np.arange(len(x)) / 8)).astype(np.complex64)


def rds() -> IQ:
    """IEC 62106 data without programme audio on the main and an additional subcarrier."""
    samples = broadcast._rds(4)[: 4 * int(broadcast.RATE)]
    t = np.arange(len(samples)) / broadcast.RATE
    multiplex = samples * (np.cos(2 * np.pi * 57000 * t) + np.cos(2 * np.pi * 66500 * t))
    return fm(broadcast.RDS_DEVIATION_HZ * multiplex, broadcast.RATE)


def meshcore() -> IQ:
    """A private-sync PHY burst with a synthetic payload and its CRC."""
    burst = lora.packet(list(range(20)), 8, 62500, 0x12, 16, 4)
    return np.pad(signal.resample_poly(burst, 2, 1), 12500).astype(np.complex64)


def arinc622(*, cpdlc: bool = False) -> str:
    """ADS-C acknowledgement of contract 7 or FANS-1/A downlink dM0 (UPER)."""
    prefix = b"AT1.TEST01" if cpdlc else b"ADS.TEST01"
    payload = bytes(3) if cpdlc else bytes([3, 7])
    crc = binascii.crc_hqx(prefix + payload, 0xFFFF) ^ 0xFFFF
    return "TEST." + prefix.decode() + payload.hex().upper() + f"{crc:04X}"
