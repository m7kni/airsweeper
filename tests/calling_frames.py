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


def fleet_gps(
    unit,
    *,
    destination=1022,
    from_fleet=102,
    latitude=51.5083333,
    longitude=0.1166667,
    speed=12,
    heading=90.5,
):
    """Invented FleetSync 0xF4 GPS position using the LocationReport field map."""
    info = bytearray(8 * 6)
    info[0], info[1], info[2] = 0xF4, 0x42, from_fleet - 99
    pair = ((unit - 999) << 12) | (destination - 999)
    info[3:6] = pair.to_bytes(3, "big")

    def message_bit(index):
        offset = index - 21
        block, within = divmod(offset, 64)
        return block * 48 + within

    def set_info(first, last, value):
        width = last - first + 1
        for k in range(width):
            bit = (value >> (width - 1 - k)) & 1
            index = first + k
            info[index // 8] |= bit << (7 - index % 8)

    def ddm(value):
        negative = value < 0
        value = abs(value)
        degrees = int(value)
        minutes = (value - degrees) * 60
        whole = int(minutes)
        fraction = round((minutes - whole) * 10_000)
        if fraction >= 10_000:
            whole += 1
            fraction -= 10_000
        return degrees * 100 + whole, fraction, negative

    lat_dm, lat_frac, south = ddm(latitude)
    lon_dm, lon_frac, west = ddm(longitude)
    set_info(message_bit(221), message_bit(236), lat_dm)
    set_info(message_bit(237), message_bit(237), int(south))
    set_info(message_bit(238), message_bit(251), lat_frac)
    set_info(message_bit(301), message_bit(316), lon_dm)
    set_info(message_bit(317), message_bit(317), int(west))
    set_info(message_bit(318), message_bit(324), (lon_frac >> 7) & 0x7F)
    set_info(message_bit(341), message_bit(347), lon_frac & 0x7F)
    set_info(message_bit(353), message_bit(365), round(heading * 10))
    set_info(message_bit(484), message_bit(491), speed)
    set_info(message_bit(492), message_bit(499), 128)
    blocks = [bytes(info[index * 6 : (index + 1) * 6]) for index in range(8)]
    encoded = [bits_of(0xAAAA23EB, 32)]
    for block in blocks:
        word = int.from_bytes(block)
        encoded.extend((bits_of(word, 48), bits_of(mpt_checks(word), 16)))
    return np.concatenate(encoded)
