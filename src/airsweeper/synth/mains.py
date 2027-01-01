"""Invented binary FSK energy device frames, with an independent bitwise CRC."""

import numpy as np

from airsweeper.synth.base import IQ, Generator, fm

RATE = 640000


def frame(payload: bytes) -> bytes:
    """Apply the myenergi counting XOR mask and prepend the unmasked length octet."""
    length = len(payload)
    return bytes([length]) + bytes(v ^ (126 - i) for i, v in enumerate(payload))


def wave(data: bytes, *, padding: int = 12, flip: int | None = None) -> IQ:
    """Make an FSK burst from one checked length-and-payload frame."""
    crc = 0x1D0F
    for octet in data:
        crc ^= octet << 8
        for _ in range(8):
            crc = (crc << 1 ^ (0x1021 if crc & 0x8000 else 0)) & 0xFFFF
    wire = b"\xaa" * 3 + bytes.fromhex("69817e96") + data + (65535 - crc).to_bytes(2, "big")
    bits = np.unpackbits(np.frombuffer(wire + b"\x55" * padding, dtype=np.uint8))
    if flip is not None:
        bits[flip] ^= 1
    # Fifty samples at the crystal clock make one output sample.
    indices = np.arange(len(bits) * 417 // 50) * 50 // 417
    return fm(np.where(bits[indices], 38400.0, -38400.0), RATE)


def burst(
    rng: np.random.Generator,
    length: int = 61,
    *,
    readings: tuple[int, ...] = (2301, 2299, 2310, 5002),
    short_frequency: int | None = None,
    padding: int = 12,
    flip: int | None = None,
) -> IQ:
    """Make one packet, optionally damaging a transmitted bit after checking."""
    payload = bytearray(rng.bytes(length))
    if short_frequency is not None:
        payload[1:3] = (0x3510).to_bytes(2, "little")
        payload[9:11] = short_frequency.to_bytes(2, "little")
    if length in (30, 61):
        offset = 25 if length == 30 else 35
        for value in readings[: 1 if length == 30 else 4]:
            payload[offset : offset + 2] = value.to_bytes(2, "little")
            offset += 2
    return wave(frame(bytes(payload)), padding=padding, flip=flip)


def bursts(rng: np.random.Generator, seconds: float) -> IQ:
    out = np.zeros(round(RATE * seconds), np.complex64)
    for start in range(RATE // 20, len(out), RATE // 7):
        wave = burst(rng, int(rng.choice([30, 34, 61])))
        out[start : start + len(wave)] = wave[: len(out) - start]
    return out


GENERATORS = (Generator("mains-energy", RATE, 155000, (863000000, 870000000), bursts),)
