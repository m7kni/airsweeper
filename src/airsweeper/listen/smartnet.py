"""Motorola SmartNet outbound signalling words, as framed by OP25."""

from collections.abc import Iterator
from itertools import pairwise

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.detectors import trunking as trunk

OSW_SYMBOLS = 84


def _voice_grants(found: list[tuple[float, dict]]) -> None:
    """Label adjacent two-word assignments documented by OP25's SmartNet reader."""
    baud = trunk.SMARTNET.baud
    for (at, lead), (after, word) in pairwise(found):
        if abs((after - at) * baud - OSW_SYMBOLS) > 0.5:
            continue  # A missed or bad word breaks the pair.
        if lead["command"] not in (0x308, 0x321) or not lead["address"] or not word["address"]:
            continue
        channel = word["command"]
        # Without a band plan, use only the common 800/900 MHz channel range.
        if channel > 0x1DE:
            continue
        if word["group"]:
            if lead["command"] == 0x321 and not lead["group"]:
                continue
            word.update(grant="voice-group", channel=channel)
        elif word["address"] >> 8 != 0x1F:  # Not a control-channel broadcast.
            word.update(grant="voice-private", channel=channel)


def frames(bank: radio.Bank) -> Iterator[tuple[float, dict]]:
    symbols = bank.symbols(trunk.SMARTNET)
    hits = symbols.fold(trunk._signs(0xAC, 8), OSW_SYMBOLS)
    if len(hits) < 6:
        return
    found = []
    for hit in hits:
        levels = symbols.read(hit, 8, 76)
        if levels is None or not bank.on_channel(hit, 2000):
            continue
        bits = (levels > 0).astype(np.int64)
        if not trunk._smartnet_passes(bits):
            continue
        # Recover the same checked data bits after differential parity correction.
        pairs = bits.reshape(4, 19).T.reshape(-1, 2)
        data = pairs[:, 0].copy()
        wrong = pairs[:, 1] ^ data ^ np.append(0, data[:-1])
        data[:-1] ^= wrong[:-1] & wrong[1:]
        # OP25 rx_smartnet.h and rx_smartnet.cc: the fields are inverted on air.
        # Complement 0x33C7 over 16 bits and 0x32A over 10. Keep the corrected
        # wire bits in frame_hex, including the active-low group flag and CRC.
        address = int(radio.number(data[:16])) ^ 0xCC38
        group = not bool(data[16])
        found.append(
            (
                hit.at / trunk.SMARTNET.rate,
                {
                    "type": "osw",
                    "address": address,
                    "group": group,
                    "command": int(radio.number(data[17:27])) ^ 0x0D5,
                    "frame_hex": np.packbits(data[:37]).tobytes().hex(),
                    "frame_bits": 37,
                    "parties": [
                        {
                            "scheme": "smartnet-group" if group else "smartnet-radio",
                            "role": "address",
                            "value": str(address),
                        }
                    ],
                },
            )
        )
    if len(found) >= max(4, 0.3 * len(hits)):
        _voice_grants(found)
        yield from found
