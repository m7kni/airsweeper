"""Synthetic calling frames built with the existing wire encoders."""

import numpy as np

from airsweeper.synth import calling
from airsweeper.synth.base import bits_of
from airsweeper.synth.trunking import mpt_checks


def mdc_call(opcode, unit, extra, *, argument):
    first = calling._mdc_block(bytes([opcode, argument]) + unit.to_bytes(2))
    return calling._mdc_symbols(first, calling._mdc_block(extra))


def fleet_extended(
    unit,
    *,
    flags0=0,
    flags1=0x81,
    from_fleet=102,
    to_fleet=105,
    destination=1022,
    text=None,
    paylen=None,
    truncate=0,
    damage_index=None,
):
    pair = ((unit - 999) << 12) | (destination - 999)
    blocks = [bytes([flags0, flags1, from_fleet - 99]) + pair.to_bytes(3)]
    if flags1 & 1 or flags1 & 0xFE == 0x42:
        length = len(text or b"") if paylen is None else paylen
        fleet = to_fleet - 99 if flags1 & 1 else 0
        blocks.append(bytes([fleet, 0, 0]) + length.to_bytes(2) + b"\x00")
    if text:
        for start in range(0, len(text), 6):
            blocks.append(text[start : start + 6].ljust(6, b"\x00")[::-1])
    encoded = [bits_of(0xAAAA23EB, 32)]
    for index, block in enumerate(blocks[: len(blocks) - truncate]):
        word = int.from_bytes(block)
        encoded.extend((bits_of(word, 48), bits_of(mpt_checks(word) ^ (index == damage_index), 16)))
    return np.concatenate(encoded)
