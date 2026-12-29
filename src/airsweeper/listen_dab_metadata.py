"""Offline DAB Mode I ensemble and service names, ETSI EN 300 401, clauses 5 and 8.

Only FIG 0/0 and FIG 1/0, 1/1 and 1/5 in checked FIBs. Never follow a
service into the Main Service Channel or export service identifiers.
"""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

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


def _metadata(frame: NDArray[np.complex64]) -> dict[str, object]:
    blocks = tuple(dab_fic.checked_blocks(frame))
    if len(blocks) < 2:
        return {}
    ensembles: set[bytes] = set()
    names: dict[bytes, set[str]] = {}
    services: set[str] = set()
    for block in blocks:
        for kind, group in dab_fic._groups(block):
            if kind == 0 and group[0] == 0 and len(group) in (5, 6):
                ensembles.add(group[1:3])
            if kind != 1 or (label := dab_fic._label(group)) is None:
                continue
            extension, reference, text = label
            if name := _name(group[0] >> 4, text):
                if extension == 0:
                    names.setdefault(reference, set()).add(name)
                else:
                    services.add(name)
    if len(ensembles) != 1:
        return {}
    (eid,) = ensembles
    fields: dict[str, object] = {"eid": int.from_bytes(eid, "big")}
    if eid in names and len(names[eid]) == 1:
        (fields["ensemble_label"],) = names[eid]
    if services:
        fields["service_labels"] = sorted(services)
    return fields


def read_dab_broadcast(iq: NDArray[np.complex64]) -> dict[str, object] | None:
    """Inspect the first complete null and FIC in one station-command window."""
    first = next(read(iq, RATE, NAME), None)
    return first[2] if first else None


def read(
    iq: NDArray[np.complex64], rate: int, mode: str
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
        if fields := _metadata(window[offset : offset + dab_fic.PREFIX]):
            yield (start + offset) / rate, "FIB CRC", fields
