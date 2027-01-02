"""Stage unverified DMR data announcements (ETSI TS 102 361 parts 1 and 3).

Only standard data preambles and a narrow subset of IP packet headers whose
BPTC(196,96) product code passes with zero errors can produce partial rows,
and only when corroborated on the same slot by an adjacent repeat, a preamble
countdown or a matching preamble and header pair. Reserved bits must be clear
(0, 0, 0) or carry Motorola's Restricted Access to System mark (1, 0, 0) from
US patent 8,914,699 B2 and DSD-FME. Addresses and following data blocks are
never unpacked.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np

from . import listen_dmr, listen_metadata
from .detectors.fourfsk import HAMMING_COLUMNS, HAMMING_ROWS

_RESTRICTED = (1, 0, 0)  # R(2), R(1) and R(0)
# ETSI TS 102 361-1: 78 symbols (16.25 ms) follow sync start, plus one sample
# dropped by the FM phase difference in listen_dmr._bursts().
BURST_TAIL = 781


@dataclass(frozen=True, eq=False)
class PublicBurst:
    """One announcement candidate at an absolute sync sample on the 48 kHz clock.

    Use the same origin for overlapping windows and a distinct tuning number
    for each tuning. Supply the original slot observations and 98 dibits.
    """

    sample: int
    tuning: int
    slot: int | None
    colour: int
    kind: int
    slot_check: str
    sync_errors: int
    dibits: np.ndarray = field(repr=False)


def _clean_word(dibits: np.ndarray) -> tuple[bytes, bool] | None:
    """Return (12-byte block, restricted) only with zero BPTC(196,96) errors.

    ETSI TS 102 361-1 B.1.1: check both dimensions before any repair, including
    parity-only errors. Accept only clear reserved bits (0, 0, 0) or the
    restricted-access mark (1, 0, 0), with R(3) clear.
    """
    bits = np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel()
    word = bits[np.arange(196) * 181 % 196]
    reserved = (int(word[1]), int(word[2]), int(word[3]))
    grid = word[1:].reshape(13, 15)
    if (
        word[0]
        or reserved not in ((0, 0, 0), _RESTRICTED)
        or np.bitwise_xor.reduce(grid * HAMMING_ROWS, axis=1).any()
        or np.bitwise_xor.reduce(grid.T * HAMMING_COLUMNS, axis=1).any()
    ):
        return None
    return np.packbits(grid[:9, :11].ravel()[3:]).tobytes(), reserved == _RESTRICTED


def _fields_for_public_word(burst: PublicBurst, word: bytes, restricted: bool) -> dict | None:
    data: dict[str, object] = {"slot": burst.slot, "colour": burst.colour}
    if restricted:
        data["access_restricted"] = True
    if burst.kind == 3:
        # Final standard data preamble (CSBKO 61, FID 0), data follows, reserved bits clear.
        if word[:2] != b"\xbd\x00" or word[2] not in (0x80, 0xC0) or word[3] < 1:
            return None
        return dict(
            data,
            type="data preamble",
            group=bool(word[2] & 64),
            blocks=word[3],
            bytes=list(word),
            bytes_hex=word.hex(),
        )
    # Narrow subset: full unconfirmed or confirmed packet header, ordinary IP SAP.
    fmt = word[0] & 15
    blocks = word[8] & 127
    if (
        fmt not in (2, 3)
        or bool(word[0] & 64) != (fmt == 3)
        or word[0] & 32
        or word[1] >> 4 != 4
        or not word[8] & 128
        or not blocks
        or (fmt == 2 and word[9] & 0xF0)
    ):
        return None
    return dict(
        data,
        type="packet header",
        group=bool(word[0] & 128),
        blocks=blocks,
        packet_format=fmt,
        sap=4,
        bytes=list(word),
        bytes_hex=word.hex(),
    )


def _matches(
    a: tuple[PublicBurst, bytes, bool, dict],
    b: tuple[PublicBurst, bytes, bool, dict],
) -> bool:
    first, word, restricted, fields = a
    second, other, other_restricted, following = b
    if (first.tuning, first.slot, first.colour, restricted) != (
        second.tuning,
        second.slot,
        second.colour,
        other_restricted,
    ):
        return False
    # Two adjacent occurrences of the same TDMA slot, within one millisecond.
    if abs(second.sample - first.sample - 2880) > 48:
        return False
    if first.kind == second.kind:
        return word == other or (
            first.kind == 3
            and word[:3] == other[:3]
            and word[4:10] == other[4:10]
            and word[3] == other[3] + 1
        )
    # Compare the common address spans in place. Never unpack them into party fields.
    # ETSI TS 102 361-1 preamble: the final preamble before a data header has CBF=1;
    # also accept CBF = blocks + 1 where a transmitter counts data blocks instead.
    return (
        first.kind == 3
        and fields["group"] == following["group"]
        and fields["blocks"] in (1, following["blocks"] + 1)
        and word[4:10] == other[2:8]
    )


def _ordinary_check(dibits: np.ndarray, kind: int, word: bytes | None = None) -> bytes | None:
    """Any check the reader accepts (standard, default or keyring RAS) vetoes a partial."""
    checked = listen_dmr._checked(dibits, kind, word)
    if checked is not None:
        return checked
    # A zero-error BPTC RAS LC header or CSBK is unpacked by the checked reader
    # without a non-default word. A data preamble stays an announcement candidate.
    if kind in (1, 2, 3):
        clean = listen_dmr._zero_error(dibits)
        if clean is not None and not (kind == 3 and clean[:2] == b"\xbd\x00"):
            return clean
    return None


def partials(
    bursts: list[PublicBurst],
    *,
    words: Mapping[int, bytes] | None = None,
    owned: int = 0,
) -> list[dict]:
    """Return only corroborated failed announcement rows from one channel.

    Checked bursts belong to the existing reader. They veto duplicate reads
    of the same slot or announcement, even when the checked copy needed a repair.
    When owned > 0, emit only announcements whose earliest corroborating burst
    could not be read whole before owned, stamped at a sample >= owned.
    """
    checked: set[tuple[int, int]] = set()
    checked_words: set[tuple[int, int | None, int, int, bytes]] = set()
    candidates: list[tuple[PublicBurst, bytes, bool, dict]] = []
    for burst in sorted(bursts, key=lambda b: b.sample):
        d = burst.dibits
        if burst.kind not in (3, 6) or d.shape != (98,) or d.dtype != np.uint8 or (d > 3).any():
            continue
        access = words.get(burst.colour) if words else None
        if (result := _ordinary_check(d, burst.kind, access)) is not None:
            checked.add((burst.tuning, burst.sample))
            checked_words.add((burst.tuning, burst.slot, burst.colour, burst.kind, result[:10]))
            continue
        if (
            burst.slot_check != "pass"
            or burst.sync_errors != 0
            or burst.slot not in (1, 2)
            or not 0 <= burst.colour <= 15
        ):
            continue
        clean = _clean_word(d)
        if clean is not None:
            word, restricted = clean
            if fields := _fields_for_public_word(burst, word, restricted):
                candidates.append((burst, word, restricted, fields))

    # A checked copy wins over the same announcement even with different
    # check bits. Coalesce overlapping windows before looking for repeats.
    usable: list[tuple[PublicBurst, bytes, bool, dict]] = []
    last: dict[tuple[int, int | None, int, int], int] = {}
    for burst, word, restricted, fields in candidates:
        channel = (burst.tuning, burst.slot, burst.colour, burst.kind)
        if (*channel, word[:10]) in checked_words:
            continue
        if any((burst.tuning, burst.sample + delta) in checked for delta in range(-48, 49)):
            continue
        if channel in last and burst.sample - last[channel] <= 48:
            continue
        last[channel] = burst.sample
        usable.append((burst, word, restricted, fields))
    root: dict[int, int] = {}
    witness: dict[int, PublicBurst] = {}
    for i, first in enumerate(usable):
        root.setdefault(i, i)
        for j in range(i + 1, len(usable)):
            second = usable[j]
            if second[0].sample - first[0].sample > 2928:
                break
            if not _matches(first, second):
                continue
            if first[0].kind == second[0].kind:
                root.setdefault(j, root[i])
            for chain in (root[i], root.setdefault(j, j)):
                earlier = witness.get(chain)
                if earlier is None or second[0].sample < earlier.sample:
                    witness[chain] = second[0]
    selected: list[tuple[int, int, dict]] = []
    for i, corroborator in witness.items():
        if owned > 0 and corroborator.sample + BURST_TAIL < owned:
            continue
        burst, _, _, fields = usable[i]
        sample = burst.sample if burst.sample >= owned else max(owned, corroborator.sample)
        selected.append((sample, i, fields))
    selected.sort(key=lambda item: (item[0], item[1]))
    seen_at: dict[int, int] = {}
    rows = []
    for sample, _, fields in selected:
        count = seen_at.get(sample, 0)
        seen_at[sample] = count + 1
        row: dict[str, object] = {
            "sample_offset": sample,
            "passed": False,
            "partial_decode": {"reason": "check_failed", "corrected": 0},
            "decoded": fields,
        }
        if count:
            row["event_index"] = count
        rows.append(listen_metadata.partial_event(row))
    return rows
