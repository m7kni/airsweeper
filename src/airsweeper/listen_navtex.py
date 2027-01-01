"""Checked NAVTEX bulletins. ITU-R M.540 framing and M.476-5 table 1."""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

from airsweeper.channel import Channel
from airsweeper.detectors import navtex
from airsweeper.detectors.hdlc import to_rate
from airsweeper.model import Candidate, Span

NAME = "listen_navtex"
VERSION = 2
MODES = ("navtex",)
CHECK = "SITOR-B repeated symbols and NAVTEX envelope"
MAX_SECONDS = navtex.MAX_SECONDS
SEAM_S = 0.01
_LETTERS = dict(zip(navtex.LETTERS, "ABCDEFGHIJKLMNOPQRSTUVWXYZ", strict=True))
# Unassigned, optional pictorial and audible characters are not printable text.
_FIGURES = dict(zip(navtex.LETTERS, "-?:�3���8�().,9014'57=2/6+", strict=True))


def _text(traffic: bytes, figures: bool) -> str:
    out = []
    for word in traffic:
        if word in (0x36, 0x5A):
            figures = word == 0x36
        elif word != 0x78:  # CR; NAVTEX line breaks include LF.
            fixed = {0x5C: " ", 0x6C: "\n"}.get(word)
            out.append(fixed or (_FIGURES if figures else _LETTERS).get(word, "�"))
    return "".join(out).strip()


def _read(channel: Channel, retain: bool):
    found = []
    for offset, bits in navtex.decisions(channel):
        for start, header, traffic, stop in navtex.checked_bulletins(bits):
            # A broken first message cannot take the terminator of the next one.
            # The last transmitted copy ends 28 bits after the exclusive DX stop.
            duration = (stop - start + 28) / 100
            if duration > MAX_SECONDS or navtex.HEADER.search(traffic):
                continue
            if not any(word not in (0x36, 0x5A, 0x5C, 0x6C, 0x78) for word in traffic):
                continue
            item: dict = {"duration_s": duration}
            if retain:
                station, subject = (_LETTERS[word] for word in header[5:7])
                item.update(
                    b1_station=station,
                    b2_subject=subject,
                    serial="".join(_FIGURES[word] for word in header[8:10]),
                    text=_text(traffic, figures=header[10] != 0x5A),
                    parties=[{"role": "sender", "scheme": "navtex", "value": station}],
                    frame_hex=(header + traffic).hex(),
                    layout="NAVTEX heading and body, one CCIR 476 seven-bit word per octet",
                )
            found.append((offset + start / 100, item))
    last = -1.0
    for at, item in sorted(found, key=lambda row: row[0]):
        if at - last < SEAM_S:
            continue  # The four symbol timings can see the very same bulletin.
        last = at
        yield at, CHECK, item


def read(
    iq: NDArray[np.complex64],
    rate: int,
    mode: str,
    *,
    retain: bool = True,
    owned: tuple[int, int] | None = None,
) -> Iterator[tuple[float, str, dict]]:
    """Read a contiguous tuned cut. Own headings by onset and look ahead for their ends."""
    if mode not in MODES or rate < 3200:
        return
    target = min(rate, 6000)
    step = 20 * rate
    head, end = owned or (0, iq.size)
    last = -1.0
    for first in range(head, end, step):
        stop = min(end, first + step)
        start = max(0, first - rate)
        cut = iq[start : stop + MAX_SECONDS * rate]
        if cut.size < 3 * rate:
            continue
        samples = to_rate(cut, rate, target)
        times = (Span(0, len(samples) / target),)
        candidate = Candidate(0, -1500, 1500, 0, 0, 0, 1, times)
        channel = Channel(candidate, target, samples, times, 0)
        for delay, check, fields in _read(channel, retain):
            at = start / rate + delay
            lower = first / rate - (SEAM_S if first > head else 0)
            if lower <= at < stop / rate and at - last >= SEAM_S:
                last = at
                yield at, check, fields
