"""Motorola SmartNet outbound signalling words, as framed by OP25."""

from collections.abc import Iterator

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.detectors import trunking as trunk

VERSION = 2

OSW_SYMBOLS = 84


def _radio_party(value: int, role: str) -> dict:
    return {"scheme": "smartnet-radio", "role": role, "value": str(value)}


def _group_party(value: int) -> dict:
    return {"scheme": "smartnet-group", "role": "group", "value": str(value)}


def _adjacent(at: float, after: float) -> bool:
    return abs((after - at) * trunk.SMARTNET.baud - OSW_SYMBOLS) <= 0.5


def _set_system(word: dict, system: int, message: str, **fields) -> None:
    word.update(
        message=message,
        system=system,
        parties=[{"scheme": "smartnet-system", "role": "network", "value": str(system)}],
        **fields,
    )


def _signalling(
    found: list[tuple[float, dict]],
    receive_channels: range,
    transmit_channels: range | None,
) -> None:
    """Interpret complete OSW sequences using OP25's SmartNet wire layouts."""
    i = 0
    while i < len(found):
        at, lead = found[i]
        i += 1
        op, address, group = lead["command"], lead["address"], lead["group"]
        if op == 0x32B and not group:
            _set_system(lead, address, "system-id")
        if i == len(found) or not _adjacent(at, found[i][0]):
            continue  # A missed or bad word breaks the sequence.
        after, word = found[i]
        command, target, target_group = word["command"], word["address"], word["group"]
        explicit = transmit_channels is not None and op in transmit_channels
        if op not in (0x308, 0x321) and not explicit:
            continue
        if (
            op != 0x321
            and command == 0x320
            and group
            and target_group
            and i + 1 < len(found)
            and _adjacent(after, found[i + 1][0])
        ):
            _, tail = found[i + 1]
            if tail["command"] == 0x30B and tail["address"] & 0xFC00 == 0x6000:
                _set_system(
                    tail,
                    address,
                    "system-information",
                    site=(target >> 10) + 1,
                    control_channel=tail["address"] & 1023,
                    adjacent=tail["group"],
                )
                if explicit:
                    tail["transmit_channel"] = op
                lead["parties"] = word["parties"] = []
                i += 2
                continue
        if op == 0x308 and command == 0x30B:
            marker = target & 0xFC00
            if (marker == 0x2800 and target_group) or marker == 0x6000:
                _set_system(word, address, "system-id", control_channel=target & 1023)
            elif not group and not target_group and target == 0x26E8:
                word.update(
                    message="emergency-alarm-ack",
                    source=address,
                    emergency=True,
                    parties=[_radio_party(address, "sender")],
                )
            elif not group and not target_group and target == 0x261C:
                word.update(
                    message="deaffiliation",
                    source=address,
                    parties=[_radio_party(address, "sender")],
                )
            else:
                continue
        elif op == 0x308 and command == 0x310 and not group and not target_group:
            talkgroup = target & 0xFFF0
            word.update(
                message="affiliation",
                source=address,
                talkgroup=talkgroup,
                parties=[_radio_party(address, "sender"), _group_party(talkgroup)],
            )
        elif (
            op == 0x308
            and command == 0x340
            and group
            and target_group
            and address & 7 in (3, 4, 5, 7)
        ):
            talkgroup, member = (target & 4095) << 4, address & 0xFFF0
            word.update(
                message="patch-add",
                talkgroup=talkgroup,
                member_group=member,
                call_options=address & 15,
                parties=[_group_party(talkgroup), _group_party(member)],
            )
        elif command in receive_channels and address and target:
            if target_group:
                if op == 0x321 and not group:
                    continue
                talkgroup = target & 0xFFF0
                word.update(
                    grant="voice-group",
                    channel=command,
                    source=address,
                    talkgroup=talkgroup,
                    parties=[_radio_party(address, "sender"), _group_party(talkgroup)],
                )
            elif target >> 8 != 0x1F:  # Not a control-channel broadcast.
                word.update(
                    grant="voice-private",
                    channel=command,
                    source=target,
                    destination=address,
                    parties=[_radio_party(target, "sender"), _radio_party(address, "receiver")],
                )
            else:
                continue
            if explicit:
                word["transmit_channel"] = op
        else:
            continue
        lead["parties"] = []
        i += 1


def frames(
    bank: radio.Bank,
    *,
    receive_channels: range = range(0x1DF),
    transmit_channels: range | None = None,
) -> Iterator[tuple[float, dict]]:
    """Read checked OSWs. VHF/UHF explicit grants need the site's configured channel ranges."""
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
        _signalling(found, receive_channels, transmit_channels)
        yield from found
