"""Invented UAT uplinks with independently known payload octets."""

from airsweeper.synth import uat

# Slot 7, valid application data, one complete FIS-B APDU (product 413).
FIS_B_FRAME = bytes.fromhex("0000000000002700 0300 067400000000").ljust(432, b"\0")


def ground_bytes(*, valid=True, overrun=False) -> bytes:
    """Return the invented ground frame bytes matching airsweeper.synth.uat.ground."""
    frame = bytearray(432)
    frame[6] = (0x20 if valid else 0) | 7
    frame[8:12] = bytes([1, 1, 0, 0])
    frame[12:20] = bytes([3, 0, 6, 0x74, 0, 0, 0, 0])
    if overrun:
        frame[20] = 0xFF
    return bytes(frame)


def ground_frame(frame: bytes, *, errors: int = 0):
    blocks = [frame[i : i + 72] for i in range(0, 432, 72)]
    words = [block + uat.rs_parity(block, 20) for block in blocks]
    interleaved = bytearray(b for column in zip(*words, strict=True) for b in column)
    for i in range(errors):
        interleaved[6 * i + 5] ^= 0xAA
    return uat._burst(uat.UAT_GROUND, bytes(interleaved))
