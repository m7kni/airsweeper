"""Offline DAB Mode I ensemble and service names, ETSI EN 300 401, clauses 5 and 8.

Only checked Fast Information Blocks. Never follow services into the Main
Service Channel. The harvest reader can request additional public FIG fields.
"""

from collections.abc import Iterator
from math import gcd

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from airsweeper import dab_fic

NAME = "dab-metadata"
VERSION = 1
RATE = dab_fic.RATE
_COMMON = b" !\"#%&'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _name(charset: int, text: bytes) -> str | None:
    # ETSI TS 101 756, table 1. For EBU Latin use only the common ASCII
    # subset. In particular several ASCII punctuation positions are letters.
    if charset == 0 and any(c not in _COMMON for c in text):
        return None
    codec = {0: "ascii", 6: "utf-16-be", 15: "utf-8"}.get(charset)
    if codec is None:
        return None
    try:
        name = text.decode(codec).strip(" ")
    except UnicodeDecodeError:
        return None
    if charset == 6 and any(ord(c) > 0xFFFF for c in name):  # UCS-2 has no surrogate pairs
        return None
    return name if name and name.isprintable() else None


def _metadata(frame: NDArray[np.complex64], public_fields: bool) -> dict[str, object]:
    blocks = tuple(dab_fic.checked_blocks(frame))
    if len(blocks) < 2:
        return {}
    ensembles: set[bytes] = set()
    names: dict[bytes, set[str]] = {}
    services: dict[int, set[str]] = {}
    subchannels: dict[int, dict[str, int]] = {}
    programme_types: dict[int, int] = {}
    transmitters: dict[int, dict[str, int | float]] = {}
    utc = None
    for block in blocks:
        for kind, group in dab_fic._groups(block):
            if kind == 0:
                extension = group[0]
                if extension == 0 and len(group) in (5, 6):
                    ensembles.add(group[1:3])
                if public_fields and extension == 1:
                    for info in dab_fic.subchannels(group[1:]):
                        subchannels[info["id"]] = info
                elif public_fields and extension == 10:
                    utc = dab_fic.clock(group[1:]) or utc
                elif public_fields and extension == 17:
                    programme_types.update(dab_fic.programme_types(group[1:]))
                elif public_fields and extension == 22:
                    for info in dab_fic.transmitters(group[1:]):
                        transmitters[int(info["main_id"])] = info
            if kind != 1 or (label := dab_fic._label(group)) is None:
                continue
            extension, reference, text = label
            if name := _name(group[0] >> 4, text):
                if extension == 0:
                    names.setdefault(reference, set()).add(name)
                else:
                    services.setdefault(int.from_bytes(reference, "big"), set()).add(name)
    if len(ensembles) != 1:
        return {}
    (eid,) = ensembles
    fields: dict[str, object] = {"eid": int.from_bytes(eid, "big")}
    if eid in names and len(names[eid]) == 1:
        (fields["ensemble_label"],) = names[eid]
    if services:
        fields["service_labels"] = sorted(
            {label for labels in services.values() for label in labels}
        )
    if public_fields:
        fields["fic_blocks"] = len(blocks)
        if services:
            fields["services"] = [
                {"id": sid, "labels": sorted(labels)} for sid, labels in sorted(services.items())
            ]
        if subchannels:
            fields["subchannels"] = [subchannels[sid] for sid in sorted(subchannels)]
        if programme_types:
            fields["programme_types"] = [
                {"service_id": sid, "pty": pty} for sid, pty in sorted(programme_types.items())
            ]
        if transmitters:
            fields["transmitters"] = [transmitters[main] for main in sorted(transmitters)]
        if utc:
            fields["ct_utc"] = utc
    return fields


def read_dab_broadcast(
    iq: NDArray[np.complex64], *, public_fields: bool = False
) -> dict[str, object] | None:
    """Inspect the first complete null and FIC in one station-command window."""
    first = next(read(iq, RATE, NAME, public_fields=public_fields), None)
    return first[2] if first else None


def read(
    iq: NDArray[np.complex64], rate: int, mode: str, *, public_fields: bool = False
) -> Iterator[tuple[float, str, dict[str, object]]]:
    """Report each checked frame at its null onset on the supplied channel clock."""
    if mode != NAME or rate != RATE:
        raise ValueError("expected a dab-metadata channel at 2048000 Hz")
    # Each possible null start belongs to one window. Include the reference
    # and FIC even for a null starting at the window's final sample.
    for start in range(0, iq.size, dab_fic.FRAME):
        window = iq[start : start + dab_fic.FRAME + dab_fic.PREFIX - 1]
        offset = dab_fic.null_offset(window)
        if offset is None:
            break
        frame = window[offset : offset + dab_fic.PREFIX]
        if public_fields and not dab_fic.has_mode_i_prefix(frame):
            continue
        if fields := _metadata(frame, public_fields):
            yield (start + offset) / rate, "FIB CRC", fields


def search_dab_broadcast(
    iq: NDArray[np.complex64], rate: int
) -> tuple[float, dict[str, object]] | None:
    """Acquire Mode I from a centred wide channel, with a bounded FIC search."""
    if rate < 1_600_000:
        return None
    # Cover a whole harvest window, including its overlap, without accepting
    # an unbounded station-command input here.
    probe = iq[: 3 * rate]
    if probe.size * RATE < dab_fic.PREFIX * rate or not np.isfinite(probe).all():
        return None
    if rate != RATE:
        divisor = gcd(rate, RATE)
        up, down = RATE // divisor, rate // divisor
        if max(up, down) > 10_000:
            return None
        probe = resample_poly(probe, up, down)
    best = None
    # The bank makes one continuous cut per time window. A 96 ms step bounds
    # the number of reference/FIC attempts even on wide noise.
    for delay, _, fields in read(probe, RATE, NAME, public_fields=True):
        if best is None:
            best = delay, fields
            continue
        # The checked ensemble ID is the join key. Never combine two ensembles.
        _, merged = best
        if fields["eid"] != merged["eid"]:
            continue
        for key in ("ensemble_label", "ct_utc"):
            if key in fields and key not in merged:
                merged[key] = fields[key]
        for key, identity in (
            ("services", "id"),
            ("subchannels", "id"),
            ("programme_types", "service_id"),
            ("transmitters", "main_id"),
        ):
            current, incoming = merged.get(key, []), fields.get(key)
            if isinstance(current, list) and isinstance(incoming, list):
                rows = {row[identity]: row for row in current}
                for row in incoming:
                    rows.setdefault(row[identity], row)
                merged[key] = [rows[k] for k in sorted(rows)]
        current, incoming = merged.get("service_labels", []), fields.get("service_labels")
        if isinstance(current, list) and isinstance(incoming, list):
            merged["service_labels"] = sorted(set(current) | set(incoming))
    return best
