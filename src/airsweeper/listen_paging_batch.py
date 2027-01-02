"""Checked POCSAG-512 batch words and pages across adjacent batches."""

import re
from collections.abc import Iterable, Iterator

import numpy as np
from scipy import ndimage, signal

NAME = "pocsag-512-batch"
VERSION = 4
MODES = (NAME,)
COUNTED_MODES = frozenset(MODES)
CHECK = "BCH and even parity"
_BATCH_BITS = 544
_BATCH_SECONDS = _BATCH_BITS / 512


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
            # Use the standard page identity and keep the checked raw frame.
            decoded.update(
                batch_first_word=words[0]["index"],
                batch_last_word=words[-1]["index"],
                time_basis="address",
                time_window_s=32 / 512,
            )
            # The sync word comes before slot zero and takes 32 bits too.
            delay = at + (1 + words[0]["index"]) * 32 / 512
            yield "pocsag", delay, check, decoded


def _word_int(bits: np.ndarray) -> int:
    return int(np.packbits(bits).view(">u4").ravel()[0])


def _checked_slots(words: list[dict]) -> dict[int, tuple[int, int, int]]:
    """Validate indexed words and repair one wrong bit in each, keeping raw bytes."""
    from airsweeper.detectors.paging import _repair

    by_slot: dict[int, int] = {}
    for item in words:
        if not isinstance(item, dict):
            return {}
        slot, value = item.get("index"), item.get("word_hex")
        if (
            type(slot) is not int
            or not 0 <= slot < 16
            or slot in by_slot
            or not isinstance(value, str)
            or not re.fullmatch(r"[0-9a-fA-F]{8}", value)
        ):
            return {}
        by_slot[slot] = int(value, 16)
    if not by_slot:
        return {}
    slots = sorted(by_slot)
    rows = np.array(
        [[(by_slot[slot] >> (31 - bit)) & 1 for bit in range(32)] for slot in slots],
        dtype=np.uint8,
    )
    fixed, valid = _repair(rows)
    checked: dict[int, tuple[int, int, int]] = {}
    for index, slot in enumerate(slots):
        if not valid[index]:
            continue
        errors = int(np.count_nonzero(fixed[index] != rows[index]))
        checked[slot] = (by_slot[slot], _word_int(fixed[index]), errors)
    return checked


class _Assembler:
    """Carry an active page across adjacent 512 baud batches."""

    def __init__(self) -> None:
        from airsweeper.detectors.paging import pocsag_idle_slots

        self._idle = pocsag_idle_slots
        self.active: dict | None = None

    def _finish(self) -> None:
        from airsweeper.listen_paging import _body

        active = self.active
        self.active = None
        if active is None:
            return
        function = active["function"]
        body = active["body"]
        words = active["words"]
        page = {
            "speed": 512,
            "address": active["address"],
            "function": function,
            "type": ("Alpha" if function else "Numeric") if body else None,
            "text": _body(body, function),
            "address_corrected": active["address_corrected"],
            "corrected_words": active["corrected_words"],
            "corrected_bits": active["corrected_bits"],
            "words": words,
            "frame_hex": "".join(f"{word:08x}" for word in active["frame"]),
        }
        active["batch"].setdefault("pages", []).append(page)

    def flush(self) -> None:
        """End a page with data at end of transmission or after slot 15."""
        if self.active is not None and self.active["body"]:
            self._finish()
        else:
            self.active = None

    def feed_batch(
        self,
        batch: dict,
        slots: list[tuple[int, int, int] | None],
    ) -> None:
        if self.active is not None:
            self.active["batch_offset"] += 16
        fixed_words = [slot[1] if slot is not None else None for slot in slots]
        idle = self._idle(fixed_words)
        for slot, checked in enumerate(slots):
            if checked is None:
                self.active = None
                continue
            raw, fixed, errors = checked
            if fixed >> 31:
                if self.active is not None:
                    active = self.active
                    active["body"].append((fixed >> 11) & 0xFFFFF)
                    active["words"].append(
                        {"index": active["batch_offset"] + slot, "word_hex": f"{raw:08x}"}
                    )
                    active["frame"].append(fixed)
                    active["corrected_bits"] += errors
                    active["corrected_words"] += int(bool(errors))
                continue
            if self.active is not None:
                active = self.active
                active["words"].append(
                    {"index": active["batch_offset"] + slot, "word_hex": f"{raw:08x}"}
                )
                active["frame"].append(fixed)
                active["corrected_bits"] += errors
                active["corrected_words"] += int(bool(errors))
                self._finish()
            if slot in idle:
                continue
            self.active = {
                "batch": batch,
                "batch_offset": 0,
                "address": (fixed >> 13) * 8 + slot // 2,
                "function": (fixed >> 11) & 3,
                "body": [],
                "words": [{"index": slot, "word_hex": f"{raw:08x}"}],
                "frame": [fixed],
                "address_corrected": bool(errors),
                "corrected_words": int(bool(errors)),
                "corrected_bits": errors,
            }


def assemble_words(words: list[dict], *, sync_errors: int) -> list[dict]:
    """Replay one admitted batch's indexed raw words without IQ or guessing missing words.

    A page needs an exact or one-bit-repaired sync, a contiguous address, optional data
    and a checked ending, or the end of slot 15. Its provenance includes the ending
    word, even if it also starts another page.
    """
    if type(sync_errors) is not int or sync_errors not in (0, 1) or not 1 <= len(words) <= 16:
        return []
    checked = _checked_slots(words)
    if len(checked) < 4 or len({value[1] for value in checked.values()}) < 2:
        return []
    batch: dict = {}
    assembler = _Assembler()
    assembler.feed_batch(batch, [checked.get(slot) for slot in range(16)])
    assembler.flush()
    return batch.get("pages", [])


def read(iq, rate, mode):
    """ITU-R M.584. Retain indexed batch words and complete pages across batches."""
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
    previous_at: float | None = None
    assembler = _Assembler()
    pending: list[tuple[float, str, dict]] = []

    def release(*, all_batches: bool = False):
        while pending and (
            all_batches
            or assembler.active is None
            or pending[0][2] is not assembler.active["batch"]
        ):
            event = pending.pop(0)
            if counts is not None:
                exact = event[2]["valid_words"]
                counts[0] += exact
                counts[1] += 16 - exact
            yield event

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
                    if valid.sum() < 4 + errors[index] or len(np.unique(fixed[valid], axis=0)) < 2:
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
            events.append((first / rate + at / fs, CHECK, batch))
        for event in sorted(events):
            if event[0] - previous < 1 / 512:
                continue
            at = event[0]
            if previous_at is not None:
                adjacent = abs((at - previous_at) - _BATCH_SECONDS) <= 1 / 512
                if not adjacent:
                    assembler.flush()
                    yield from release(all_batches=True)
            # Recover checked slots from the admitted batch words.
            checked = _checked_slots(event[2]["words"])
            assembler.feed_batch(event[2], [checked.get(slot) for slot in range(16)])
            previous = at
            previous_at = at
            pending.append(event)
            yield from release()
    assembler.flush()
    yield from release(all_batches=True)
