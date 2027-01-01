"""Checked NAVTEX bulletins. ITU-R M.540 framing and M.476-5 table 1."""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

from airsweeper.channel import Channel
from airsweeper.detectors import navtex
from airsweeper.detectors.hdlc import to_rate
from airsweeper.model import Candidate, Span

NAME = "listen_navtex"
VERSION = 1
MODES = ("navtex",)
CHECK = "SITOR-B repeated symbols and NAVTEX envelope"
MAX_SECONDS = 60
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


def _read(channel: Channel):
    found = []
    for offset, bits in navtex.decisions(channel):
        for start, header, traffic, stop in navtex.checked_bulletins(bits):
            # A broken first message cannot take the terminator of the next one.
            # The last transmitted copy ends 28 bits after the exclusive DX stop.
            duration = (stop - start + 28) / 100
            if duration > MAX_SECONDS or navtex.HEADER.search(traffic):
                continue
            text = _text(traffic, figures=header[10] != 0x5A)
            if not text:
                continue
            at = offset + start / 100
            b1, b2 = (_LETTERS[word] for word in header[5:7])
            serial = "".join(_FIGURES[word] for word in header[8:10])
            found.append((at, b1, b2, serial, text, duration))
    last = -1.0
    for at, station, subject, serial, text, duration in sorted(found):
        if at - last < 0.01:
            continue  # The four symbol timings can see the very same bulletin.
        last = at
        yield (
            at,
            CHECK,
            {
                "b1_station": station,
                "b2_subject": subject,
                "serial": serial,
                "text": text,
                "duration_s": duration,
                "parties": [{"role": "sender", "scheme": "navtex", "value": station}],
            },
        )


def read(iq: NDArray[np.complex64], rate: int, mode: str) -> Iterator[tuple[float, str, dict]]:
    """Read a contiguous tuned cut. Own headings by onset and look ahead for their ends."""
    if mode not in MODES or rate < 3200:
        return
    target = min(rate, 6000)
    step = 20 * rate
    for first in range(0, iq.size, step):
        start = max(0, first - rate)
        cut = iq[start : first + step + MAX_SECONDS * rate]
        if cut.size < 3 * rate:
            continue
        samples = to_rate(cut, rate, target)
        times = (Span(0, len(samples) / target),)
        candidate = Candidate(0, -1500, 1500, 0, 0, 0, 1, times)
        channel = Channel(candidate, target, samples, times, 0)
        for delay, check, fields in _read(channel):
            at = start / rate + delay
            if first / rate <= at < (first + step) / rate:
                yield at, check, fields
