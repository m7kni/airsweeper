"""Checked POCSAG-512 batch words and pages with an intact ending."""

import re
from collections.abc import Iterable, Iterator

import numpy as np
from scipy import ndimage, signal

NAME = "pocsag-512-batch"
VERSION = 3
MODES = (NAME,)
COUNTED_MODES = frozenset(MODES)
CHECK = "BCH and even parity"


def report_rows(
    batches: Iterable[tuple[float, str | None, dict]], *, retain: bool
) -> Iterator[tuple[str, float, str | None, dict]]:
    """Route complete pages as standard reports, keeping checked words on the batch only."""
    for at, check, fields in batches:
        if "pages" not in fields:
            yield NAME, at, check, fields
            continue
        batch = fields.copy()
        pages = batch.pop("pages")
        yield NAME, at, check, batch
        if not retain or check != CHECK:
            continue
        for page in pages:
            decoded = page.copy()
            words = decoded.pop("words")
            decoded.pop("frame_hex")
            # Use the standard page identity and leave its raw column empty so
            # the writer can reconcile the same address slot from both readers.
            decoded.update(
                batch_first_word=words[0]["index"],
                batch_last_word=words[-1]["index"],
                time_basis="address",
                time_window_s=32 / 512,
            )
            # The sync word comes before slot zero and takes 32 bits too.
            delay = at + (1 + words[0]["index"]) * 32 / 512
            yield "pocsag", delay, check, decoded


def assemble_words(words: list[dict], *, sync_errors: int) -> list[dict]:
    """Replay one admitted batch's indexed raw words without IQ or guessing missing words.

    A page needs exact sync, a contiguous exact address, optional data and a checked ending.
    Its provenance includes the ending word, even if it also starts another page.
    """
    from airsweeper.detectors.paging import _repair, pocsag_idle_slots
    from airsweeper.listen_paging import _body

    if type(sync_errors) is not int or sync_errors != 0 or not 1 <= len(words) <= 16:
        return []
    by_slot: dict[int, int] = {}
    for item in words:
        if not isinstance(item, dict):
            return []
        slot, value = item.get("index"), item.get("word_hex")
        if (
            type(slot) is not int
            or not 0 <= slot < 16
            or slot in by_slot
            or not isinstance(value, str)
            or not re.fullmatch(r"[0-9a-fA-F]{8}", value)
        ):
            return []
        by_slot[slot] = int(value, 16)
    raw = np.array(list(by_slot.values()), dtype=">u4")
    bits = np.unpackbits(raw.view("u1")).reshape(-1, 32)
    fixed, valid = _repair(bits)
    valid &= (bits == fixed).all(axis=1)
    checked = {
        slot: value for (slot, value), exact in zip(by_slot.items(), valid, strict=True) if exact
    }
    if len(checked) < 4 or len(set(checked.values())) < 2:
        return []
    slots = [checked.get(i) for i in range(16)]
    idle = pocsag_idle_slots(slots)
    pages = []
    start = None
    body: list[int] = []
    for slot, word in enumerate(slots):
        if word is None:
            start = None
        elif word >> 31:
            if start is not None:
                body.append((word >> 11) & 0xFFFFF)
        else:
            if start is not None:
                address = checked[start]
                function = (address >> 11) & 3
                hex_words = [f"{checked[i]:08x}" for i in range(start, slot + 1)]
                pages.append(
                    {
                        "speed": 512,
                        "address": (address >> 13) * 8 + start // 2,
                        "function": function,
                        "type": ("Alpha" if function else "Numeric") if body else None,
                        "text": _body(body, function),
                        "address_corrected": False,
                        "corrected_words": 0,
                        "corrected_bits": 0,
                        "words": [
                            {"index": i, "word_hex": value}
                            for i, value in enumerate(hex_words, start)
                        ],
                        "frame_hex": "".join(hex_words),
                    }
                )
            start = None if slot in idle else slot
            body = []
    return pages


def read(iq, rate, mode):
    """ITU-R M.584. Retain indexed exact batch words and any complete pages."""
    yield from _batches(iq, rate, mode)


def read_counted(iq, rate, mode, **options):
    """Count exact and non-exact words only in admitted 16-word batches."""
    counts = [0, 0]
    rows = list(_batches(iq, rate, mode, counts, **options))
    return rows, (counts[0], counts[1])


def _batches(iq, rate, mode, counts=None):
    from airsweeper.detectors.paging import Pocsag, _repair

    if mode not in MODES:
        raise ValueError("expected pocsag-512-batch")
    if rate < 12000:
        raise ValueError("512 baud paging requires at least 12 kS/s")
    fs = 48000
    period = fs / 512
    sync = np.array([int(c) for c in Pocsag.SYNC], np.int8) * 2 - 1
    previous = -1.0
    for base in range(0, len(iq), 4 * rate):
        first = max(0, base - rate // 50)
        x = signal.resample_poly(iq[first : base + 6 * rate], fs, rate)
        if x.size < 544 * period:
            continue
        candidates = []
        for deviation in (3800, 3300, 4000):
            tone = np.exp(2j * np.pi * deviation / fs * np.arange(x.size)).astype("c8")
            hi, lo = (
                abs(ndimage.uniform_filter1d(x * wave, 35)) ** 2 for wave in (tone.conj(), tone)
            )
            difference = ndimage.uniform_filter1d(hi - lo, 32)
            power = ndimage.uniform_filter1d(hi + lo, 32)
            soft = difference / np.maximum(power, 1e-20)
            size = x.size - round(31 * period)
            score = sum(
                sign * soft[j : j + size]
                for sign, j in zip(sync, np.rint(np.arange(32) * period).astype(int), strict=True)
            )
            for peak in signal.find_peaks(abs(score), height=11, distance=2000)[0]:
                starts = np.arange(peak - 48, peak + 49, 3)
                starts = starts[(starts >= 0) & (starts + 543 * period < x.size - 1)]
                if not starts.size:
                    continue
                bits = (
                    soft[np.rint(starts[:, None] + np.arange(544) * period).astype(int)]
                    * np.sign(score[peak])
                    > 0
                )
                errors = np.count_nonzero(bits[:, :32] != (sync > 0), axis=1)
                for index in np.flatnonzero(errors <= 1):
                    rows = bits[index, 32:].astype("u1").reshape(16, 32)
                    fixed, valid = _repair(rows)
                    valid &= (rows == fixed).all(axis=1)
                    if valid.sum() < 4 + errors[index] or len(np.unique(rows[valid], axis=0)) < 2:
                        continue
                    at = int(starts[index])
                    if not base / rate <= first / rate + at / fs < (base + 4 * rate) / rate:
                        continue
                    words = np.packbits(rows, axis=1).view(">u4").ravel()
                    candidates.append((at, int(valid.sum()), int(errors[index]), words, valid))
        claimed = []
        events: list[tuple[float, str, dict]] = []
        for at, n, errors, words, valid in sorted(
            candidates, key=lambda item: (-item[1], item[2], item[0])
        ):
            if any(abs(at - other) < period for other in claimed):
                continue
            freq, power = signal.welch(x[at : at + 51000], fs, nperseg=1024, return_onesided=False)
            if min(power[abs(freq - f) <= 1500].sum() for f in (-3800, 3800)) < 0.02 * power.sum():
                continue
            claimed.append(at)
            indexed_words = [
                {"index": int(k), "word_hex": f"{int(words[k]):08x}"} for k in np.flatnonzero(valid)
            ]
            batch = {
                "type": "batch",
                "speed": 512,
                "sync_errors": errors,
                "valid_words": n,
                "words": indexed_words,
            }
            if pages := assemble_words(indexed_words, sync_errors=errors):
                batch["pages"] = pages
            events.append((first / rate + at / fs, CHECK, batch))
        for event in sorted(events):
            if event[0] - previous >= 1 / 512:
                previous = event[0]
                if counts is not None:
                    exact = event[2]["valid_words"]
                    counts[0] += exact
                    counts[1] += 16 - exact
                yield event
