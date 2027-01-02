"""EDACS control channel words, as framed by DSD-FME."""

from collections.abc import Iterator

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.detectors import trunking as trunk

VERSION = 3


def _standard(first: int, second: int) -> dict:
    """EDACS standard addressing (TSB-69.3). Extended addressing has a different layout."""
    kind = first >> 25
    info: dict = {"variant": "standard", "message_type": kind}
    if kind <= 3:
        info.update(
            grant="voice-group",
            digital=bool(kind & 2),
            emergency=bool(kind & 1),
            channel=first >> 12 & 31,
            transmission_trunking=bool(first & 2048),
            talkgroup=first & 2047,
            source=((first >> 18 & 127) << 7) | (second >> 17 & 127),
        )
    elif kind == 5:
        info.update(
            grant="data",
            individual_call=bool(first >> 24 & 1),
            from_radio=bool(first >> 23 & 1),
            port=((first >> 20 & 7) << 3) | (second >> 20 & 7),
            channel=first >> 15 & 31,
        )
        info["destination" if first & 16384 else "talkgroup"] = first & (
            16383 if first & 16384 else 2047
        )
    elif kind == 7 and first >> 22 & 7 == 3:
        info.update(
            grant="voice-update",
            digital=bool(first >> 20 & 1),
            transmission_trunking=bool(first >> 21 & 1),
            channel=first >> 15 & 31,
        )
        if first & 16384:
            info.update(destination=first & 16383, source=second & 16383)
        else:
            info.update(talkgroup=first & 2047, emergency=bool(first & 8192))
    else:
        return {}
    return _with_parties(info)


def _with_parties(info: dict) -> dict:
    info["parties"] = [
        {"role": role, "scheme": scheme, "value": str(info[k])}
        for k, role, scheme in (
            ("source", "sender", "edacs-radio"),
            ("destination", "receiver", "edacs-radio"),
            ("talkgroup", "group", "edacs-group"),
        )
        if k in info
    ]
    return info


def _extended(first: int, second: int) -> dict:
    """Extended Addressing MT1/MT2, cross-checked against DSD-FME edacs-fme.c."""
    kind = first >> 23
    info = {"variant": "extended", "message_type": kind}
    if kind in (2, 3, 6):
        channel = first >> 17 & 31
        if not 1 <= channel <= 25:  # Other values include busy and deny, not assignments.
            return {}
        info.update(channel=channel, talkgroup=first & 0xFFFF, source=second & 0xFFFFF)
        if kind == 2:
            info["grant"] = "data"
        else:
            info.update(
                grant="voice-update" if first & (1 << 16) else "voice-group",
                digital=kind == 3,
                transmission_trunking=bool(second & (1 << 21)),
                emergency=bool(second & (1 << 20)),
            )
    elif kind == 0x10:
        channel = second >> 20 & 31
        target, source = first & 0xFFFFF, second & 0xFFFFF
        if not (1 <= channel <= 25 and target and source):
            return {}  # Test calls do not identify two parties.
        info.update(
            grant="voice-update" if first & (1 << 20) else "voice-private",
            digital=bool(first & (1 << 21)),
            channel=channel,
            destination=target,
            source=source,
        )
    elif kind == 0x1F and first >> 19 & 15 == 0xA:
        info.update(
            message="site-id", site=(first >> 7 & 0xE0) | (first & 31), area=first >> 5 & 127
        )
    else:
        return {}
    return _with_parties(info)


def frames(bank: radio.Bank, *, extended: bool | None = False) -> Iterator[tuple[float, dict]]:
    """Read a provisioned addressing mode; None tries standard then extended."""
    parse = _extended if extended else _standard
    for wave in trunk.EDACS:
        symbols = bank.symbols(wave)
        hits = radio.evenly(
            symbols.hits(trunk._signs(trunk.EDACS_SYNC, 48), 0.8), 288 * wave.sps, wave.sps
        )
        if len(hits) < 3:
            continue
        found = []
        for hit in hits:
            if not bank.on_channel(hit, 2500):
                continue
            levels = symbols.read(hit, 48, 240)
            if levels is None:
                continue
            copies = np.clip(levels, -1.5, 1.5).reshape(2, 3, 40)
            words = [int(n) for n in radio.number(copies[:, 0] - copies[:, 1] + copies[:, 2] > 0)]
            valid = [bool(w) and trunk._edacs_passes(w) for w in words]
            for index, value in enumerate(words):
                if not valid[index]:
                    continue
                details = {}
                if index == 0 and all(valid):
                    details = parse(words[0] >> 12, words[1] >> 12)
                    if not details and extended is None:
                        details = _extended(words[0] >> 12, words[1] >> 12)
                    if details:
                        details["second_word_hex"] = words[1].to_bytes(5).hex()
                found.append(
                    (
                        (hit.at + (48 + 120 * index) * wave.sps) / wave.rate,
                        {
                            **details,
                            "type": "control-word",
                            "word_index": index,
                            "data": value >> 12,
                            "frame_hex": value.to_bytes(5).hex(),
                            "measurements": [
                                {"name": "symbol_rate", "unit": "Bd", "value": wave.baud}
                            ],
                        },
                    )
                )
        if len(found) >= max(4, len(hits) / 2):
            yield from found
