"""File-only paging readers for POCSAG and FLEX (ITU-R M.584 and ARIB STD-43A)."""

import re
import subprocess
import tempfile
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache

import numpy as np
from scipy import ndimage, signal

from airsweeper import listen_pages
from airsweeper.channel import Channel
from airsweeper.decoder_programs import find
from airsweeper.detectors.paging import Flex, Pocsag, _Frequency, _repair, pocsag_idle_slots
from airsweeper.diagnostics import decoder_env, run_program
from airsweeper.listen_bursts import bounds, spans
from airsweeper.listen_fields import page
from airsweeper.listen_readers import ReaderError
from airsweeper.model import Candidate, Span

NAME = "listen_paging"
VERSION = 8
MODES = ("pocsag", "flex")

TOLERANCE = 0.011
MAX_RATE = 1 + TOLERANCE


def _peak_bound(values, frequency, size, lo, hi):
    """Upper bound on every requested FFT bin, using one point per eight samples."""
    # Use the nominal frequency within each group, but the exact bin frequency
    # between groups. The shorter FFT wraps at size/8, hence the modulo.
    weights = np.exp(-2j * np.pi * frequency * np.arange(8))
    groups = np.pad(values, (0, -len(values) % 8)).reshape(-1, 8)
    coarse = np.fft.fft(np.einsum("ij,j->i", groups, weights), size // 8)
    peak = abs(coarse[np.arange(lo, hi + 1) % len(coarse)]).max()
    # A common phase rotation does not change magnitude. Relative to the
    # group centre the phase error is at most 2*pi*3.5 times the frequency
    # error. Bound the sum by the triangle inequality, with room for float32.
    delta = max(frequency - lo / size, hi / size - frequency)
    return peak + (7 * np.pi * delta + 1e-4) * np.abs(values).sum()


def spectral_peak(samples, frequency, tolerance=TOLERANCE, *, minimum=0.0):
    """Return frequency relative to the expected peak, and its coherent fraction."""
    if len(samples) * frequency < 24 or frequency >= 0.5:
        return 1.0, 0.0
    size = 1 << (8 * len(samples) - 1).bit_length()
    centre = size * frequency
    lo = max(1, round(centre * (1 - tolerance)))
    hi = min(size // 2 - 1, round(centre * (1 + tolerance)))
    if hi < lo:
        return 1.0, 0.0
    values = samples - samples.mean()
    total = np.abs(samples).sum()
    if minimum and _peak_bound(values, frequency, size, lo, hi) < minimum * total:
        return 1.0, 0.0
    spectrum = abs(np.fft.rfft(values, size))
    peak = lo + np.argmax(spectrum[lo : hi + 1])
    left, top, right = spectrum[peak - 1 : peak + 2]
    if top == 0:
        return 1.0, 0.0
    # Interpolate to keep bin rounding from accumulating across long frames.
    shift = 0.5 * (right - left) / (2 * top - left - right) if top > max(left, right) else 0.0
    ratio = np.clip((peak + shift) / centre, 1 - tolerance, 1 + tolerance)
    return float(ratio), float(top / total)


def clock(level, nominal, minimum=0.0):
    """Both directions of tone change contribute energy at the symbol rate."""
    # Bound the FFT on a long continuous channel. This still covers the
    # complete longest packet (the 5376-symbol test train).
    level = level[: round(nominal * 8192)]
    step = max(1, int(nominal / 8))
    delay = max(1, round(nominal / 2))
    edges = (level[delay::step] - level[:-delay:step]) ** 2
    return spectral_peak(edges, step / nominal, minimum=minimum)


def windows(iq, fs, min_symbols, nominal):
    """Separate transmitters with different clocks. Keep continuous channels intact."""
    block = max(1, round(fs * 0.0005))
    count = len(iq) // block
    if count < 4:
        return
    power = (abs(iq[: count * block].reshape(count, block)) ** 2).mean(1)
    # A narrow channel has few independent samples per block. Smooth three
    # blocks before estimating the floor so noise spikes cannot join packets.
    power = np.convolve(np.pad(power, 1, mode="edge"), [0.25, 0.5, 0.25], "valid")
    floor = np.percentile(power, 5)
    if not power.max():
        return
    if power.max() < 5 * floor:
        yield 0, len(iq)
        return
    active = np.flatnonzero(power > 4 * floor)
    for span in np.split(active, np.flatnonzero(np.diff(active) > 6) + 1):
        start = max(0, (span[0] - 1) * block)
        stop = min(len(iq), (span[-1] + 2) * block)
        if stop - start >= min_symbols * nominal / MAX_RATE:
            yield int(start), int(stop)


AUDIO_RATE = 22_050
MAX_DEVIATION_HZ = 8_000  # full scale of the audio handed to the tool
CHANNEL_HZ = 9_000  # low-pass either side of the channel centre
CHUNK_SECONDS = 30  # DSP workspace only. Never restart the decoder at this interval.


@lru_cache(maxsize=6)
def _pager_window(scale, dtype):
    # Match resample_poly's default Kaiser design and input dtype. The three
    # POCSAG rates, FLEX and the two audio precisions use six designs.
    taps = signal.firwin(20 * scale + 1, 1 / scale, window=("kaiser", 5.0)).astype(dtype)
    taps.flags.writeable = False
    return taps


def _resample_audio(x, up_rate, down_rate):
    ratio = Fraction(up_rate, down_rate)
    up, down = ratio.numerator, ratio.denominator
    return signal.resample_poly(x, up, down, window=_pager_window(max(up, down), x.dtype))


def _fit_clock(part, chunk, rate, clock_map):
    """Leave the original samples in place if no burst needs a clock correction."""
    pieces = []
    fitted, real = clock_map
    origin, source = fitted[-1], real[-1]
    shift = 0
    last = 0
    for a, b in windows(chunk, rate, 100, rate / 3200):
        # Choose one clock by transition energy, without trying multiple decodes.
        track = part[a + rate // 500 : min(b - rate // 500, a + rate * 3)]
        best = 0.10
        ratio = 1.0
        for baud in (512, 1200, 1600, 2400, 3200):
            nominal = rate / baud
            smooth = ndimage.uniform_filter1d(track, round(nominal * 0.5))
            candidate, score = clock(smooth, nominal, best)
            if score > best:
                ratio, best = candidate, score
        # A continuous page can fill the cut. Its weakest symbols then look
        # like the noise floor. Use the windows only to fit clocks, never to
        # mute what lies between them or before the first or after the last.
        if abs(ratio - 1) >= 0.0001:
            pieces.append(part[last:a])
            pieces.append(np.interp(np.arange(0, b - a, 1 / ratio), np.arange(b - a), part[a:b]))
            fitted.append(origin + (a + shift) / rate)
            real.append(source + a / rate)
            shift += len(pieces[-1]) - (b - a)
            fitted.append(origin + (b + shift) / rate)
            real.append(source + b / rate)
            last = b
    return np.concatenate([*pieces, part[last:]]) if pieces else part


def _pcm(part, rate):
    audio = _resample_audio(part, AUDIO_RATE, rate)
    return np.clip(audio / MAX_DEVIATION_HZ * 24_000, -32_000, 32_000).astype("<i2")


def _segments(iq, fs, clock_map):
    """Filter with a guard on either side. Retain silence and the phase step across joins."""
    rate = 50_000
    taps = signal.firwin(201, CHANNEL_HZ, fs=rate).astype(np.float32)
    step = rate // 100
    guard = fs // 10
    size = fs * CHUNK_SECONDS
    for pos in range(0, len(iq), size):
        first = max(0, pos - guard)
        x = np.asarray(iq[first : pos + size + guard], np.complex64)
        if fs != rate:
            ratio = Fraction(rate / fs).limit_denominator(5000)
            x = signal.resample_poly(x, ratio.numerator, ratio.denominator).astype(np.complex64)
        x = signal.oaconvolve(x, taps, mode="same")
        left = round((pos - first) * rate / fs)
        x = x[left : left + CHUNK_SECONDS * rate + 1]
        part = np.angle(x[1:] * np.conj(x[:-1])).astype(np.float32) * (rate / (2 * np.pi))
        if not len(part):
            continue
        chunk = x[:-1]
        power = (np.abs(chunk[: len(chunk) // step * step]) ** 2).reshape(-1, step).mean(1)
        fitted_time, real_time = clock_map
        origin = fitted_time[-1]
        if not power.size or not power.max():
            silence = np.zeros(round(len(part) * AUDIO_RATE / rate), "<i2")
            fitted_time.append(origin + len(silence) / AUDIO_RATE)
            real_time.append(pos / fs + len(part) / rate)
            yield silence, silence
            continue
        loud = power >= np.percentile(
            power, 90
        )  # offset comes from the strongest tenth, where any signal is
        live = part[: len(power) * step][loud.repeat(step)]
        offset = float(np.mean(np.percentile(live, [15, 85])))  # midway between the two tones
        offset = float(np.clip(offset, -MAX_DEVIATION_HZ / 2, MAX_DEVIATION_HZ / 2))
        centered = part - offset
        clocked = _fit_clock(centered, chunk, rate, clock_map)
        pcm = _pcm(centered, rate)
        fitted = pcm if clocked is centered else _pcm(clocked, rate)
        fitted_time.append(origin + len(fitted) / AUDIO_RATE)
        real_time.append(pos / fs + len(part) / rate)
        yield fitted, pcm


def codeword(data21):
    """A 32-bit codeword from its 21 information bits."""
    rem = data21 << 10
    for bit in range(30, 9, -1):
        if rem >> bit & 1:
            rem ^= 0x769 << (bit - 10)
    word = (data21 << 10 | rem) << 1
    return word | word.bit_count() & 1


@lru_cache(maxsize=1)
def _syndromes():
    # The extended BCH code has minimum distance six. All radius-two
    # syndromes are distinct, including errors in the parity bit.
    masks = [1 << i for i in range(32)]
    masks += [a | b for a in masks for b in masks if a < b]
    return {mask ^ codeword(mask >> 11): mask for mask in masks}


def _checked(word, *, allow_fill=False):
    syndrome = word ^ codeword(word >> 11)
    mask = _syndromes().get(syndrome, 0)
    fixed = word ^ mask
    if (not allow_fill and fixed in (0, 0xFFFFFFFF)) or codeword(fixed >> 11) != fixed:
        return None
    return fixed, mask.bit_count()


def _batches(pcm, speed):
    # Include neighbouring syncs across joins, even at 512 bit/s.
    step = CHUNK_SECONDS * AUDIO_RATE
    for start in range(0, len(pcm), step):
        left = max(0, start - 2 * AUDIO_RATE)
        block = pcm[left : start + step + 2 * AUDIO_RATE]
        for at, batch in _block(block, speed):
            t = at - 32 + left // AUDIO_RATE * speed
            if start // AUDIO_RATE * speed <= t < (start + step) // AUDIO_RATE * speed:
                yield t + 32, batch


def _block(pcm, speed):
    """Allow damaged sync only one batch either side of an exact match."""
    samples = _resample_audio(pcm.astype("f4"), speed * 8, AUDIO_RATE)
    bits = (ndimage.uniform_filter1d(samples, 8) < 0).astype("u1")
    sync = np.unpackbits(np.frombuffer((0x7CD215D8).to_bytes(4, "big"), "u1"))
    batches = {}
    for phase in range(8):
        hard = bits[phase::8]
        for inv in (0, 1):
            marker = sync ^ inv
            exact_ends = {m.end() for m in re.finditer(marker.tobytes(), hard.tobytes())}
            ends = exact_ends.copy()
            for end in exact_ends:
                for i in (end - Pocsag.BATCH, end + Pocsag.BATCH):
                    if (
                        32 <= i <= len(hard)
                        and i not in ends
                        and np.count_nonzero(hard[i - 32 : i] != marker) <= 2
                    ):
                        ends.add(i)
            for i in sorted(ends):
                n = min(16, (len(hard) - i) // 32)
                rows = (hard[i : i + 32 * n] ^ inv).reshape(n, 32)
                words = [_checked(int(w)) for w in np.packbits(rows, axis=1).view(">u4").ravel()]
                exact = sum(w is not None and not w[1] for w in words)
                valid = sum(w is not None for w in words)
                score = exact, valid, -sum(w[1] for w in words if w)
                j = next((k for k in (i - 1, i + 1) if k in batches), i)
                if j not in batches or score > batches[j][0]:
                    batches[j] = score, words
    yield from sorted(batches.items())


_CONTROLS = [
    "NUL",
    "SOH",
    "STX",
    "ETX",
    "EOT",
    "ENQ",
    "ACK",
    "BEL",
    "BS",
    "HT",
    "LF",
    "VT",
    "FF",
    "CR",
    "SO",
    "SI",
    "DLE",
    "DC1",
    "DC2",
    "DC3",
    "DC4",
    "NAK",
    "SYN",
    "ETB",
    "CAN",
    "EM",
    "SUB",
    "ESC",
    "FS",
    "GS",
    "RS",
    "US",
]


def _body(parts, function):
    bits = "".join(f"{part:020b}" for part in parts)
    width = 7 if function else 4
    text = []
    for i in range(0, len(bits) - width + 1, width):
        value = int(bits[i : i + width][::-1], 2)
        if not function:
            text.append("0123456789.U -)("[value])
        elif value < 32:
            text.append(f"<{_CONTROLS[value]}>")
        else:
            text.append("<DEL>" if value == 127 else chr(value))
    return "".join(text)


def _pocsag(pcm, clock_map):
    """Only a checked address and its contiguous checked message words form a page."""

    def uncertain(item, output, reason, words, body=None):
        item.update(certainty="uncertain", text=None, type=None, _reason=reason)
        if words:
            item["words"] = [f"{word:08x}" if isinstance(word, int) else word for word in words]
            if all(isinstance(word, int) for word in words):
                item["frame_hex"] = "".join(f"{word:08x}" for word in words)
        output.append(item)

    pages = defaultdict(list)
    counts = defaultdict(lambda: [0, 0])
    for speed in (512, 1200, 2400):
        current = None
        last = None
        body = []
        page_words = []
        for at, ((exact, valid, _), words) in _batches(pcm, speed):
            counts[speed][0] += valid if exact >= 3 else 0
            counts[speed][1] += len(words) - (valid if exact >= 3 else 0)
            if current is not None and (exact < 3 or abs(at - last - Pocsag.BATCH) > 1):
                reason = "check_failed" if abs(at - last - Pocsag.BATCH) <= 1 else "truncated"
                uncertain(current, pages[speed], reason, page_words, body)
                current = None
                body = []
                page_words = []
            last = at
            if exact < 3:
                continue
            idle = pocsag_idle_slots([w[0] if w and w[1] < 2 else None for w in words])
            for slot, checked in enumerate(words):
                # A random word falls within one bit in 33/2048 cases, but
                # within two in 529/2048. Never use the latter as a boundary.
                if checked is None or (checked[1] == 2 and not checked[0] >> 31):
                    if current is not None:
                        uncertain(current, pages[speed], "check_failed", [*page_words, None], body)
                        current = None
                        body = []
                        page_words = []
                    continue
                word, errors = checked
                if word >> 31:
                    if current is not None:
                        body.append((word >> 11) & 0xFFFFF)
                        page_words.append(word)
                        current["corrected_bits"] += errors
                        current["corrected_words"] += int(bool(errors))
                    continue
                # The next checked address or idle terminates the message.
                # Never publish a truncated prefix at EOF or after a bad word.
                if current is not None:
                    current["text"] = _body(body, current["function"])
                    current["type"] = (
                        ("Alpha" if current["function"] else "Numeric") if body else None
                    )
                    page_words.append(word)
                    if page_words:
                        current["frame_hex"] = "".join(f"{w:08x}" for w in page_words)
                    pages[speed].append(current)
                current = None
                body = []
                page_words = []
                if slot not in idle:
                    t = (at + slot * 32) / speed
                    current = {
                        "speed": speed,
                        "address": (word >> 13) * 8 + slot // 2,
                        "function": word >> 11 & 3,
                        "at": float(np.interp(t, *clock_map)) if clock_map else t,
                        "address_corrected": bool(errors),
                        "corrected_words": int(bool(errors)),
                        "corrected_bits": errors,
                    }
                    body = []
                    page_words = [word]
        if current is not None:
            uncertain(current, pages[speed], "truncated", page_words)
    return pages, counts


_FLEX_NUMERIC = "0123456789.U -]["
_FLEX_WEIGHTS = 1 << np.arange(21)
_FLEX_BLOCK = 8 * 32
_FLEX_BLOCKS = 11


class _FlexFrequency(_Frequency):
    def __init__(self, pcm):
        # The pager filter has already produced a centred FM discriminator.
        self.rate_hz = AUDIO_RATE
        self.sum = np.r_[0.0, np.cumsum(pcm, dtype=np.float64) * (MAX_DEVIATION_HZ / 24_000)]


def _flex_words(bits, carrier=None):
    """Deinterleave complete blocks independently; silent blocks are missing, not fill."""
    blocks = min(_FLEX_BLOCKS, len(bits) // _FLEX_BLOCK)
    values: list[int | None] = [None] * 88
    errors = [0] * 88
    if not blocks:
        return values, errors, 0
    if carrier is None:
        # Word-level callers have no soft signal: treat a trailing run of
        # constant blocks as silence rather than carrier fill.
        block_bits = bits[: blocks * _FLEX_BLOCK].reshape(blocks, _FLEX_BLOCK)
        constant = np.all(block_bits == block_bits[:, :1], axis=1)
        live = blocks
        while live and constant[live - 1]:
            live -= 1
        live_blocks = [index < live for index in range(blocks)]
        available = live * 8
    else:
        live = next((index for index, flag in enumerate(carrier[:blocks]) if not flag), blocks)
        live_blocks = [index < live for index in range(blocks)]
        available = live * 8
    rows = bits[: blocks * _FLEX_BLOCK].reshape(blocks, 32, 8).transpose(0, 2, 1).reshape(-1, 32)
    fixed, good = _repair(rows)
    word_values = (fixed[:, :21] @ _FLEX_WEIGHTS).tolist()
    word_errors = np.count_nonzero(fixed != rows, axis=1).tolist()
    for block, live in enumerate(live_blocks):
        if not live:
            continue
        start = block * 8
        for index in range(start, start + 8):
            if good[index]:
                values[index] = word_values[index]
                errors[index] = word_errors[index]
                continue
            raw = int.from_bytes(np.packbits(rows[index]).tobytes())
            checked = _checked(raw, allow_fill=True)
            if checked is not None:
                word, errors[index] = checked
                values[index] = int(f"{word >> 11:021b}"[::-1], 2)
    return values, errors, available


def _flex_phases(soft, baud, levels):
    """The sign names phases A/C; inner tones carry C at 1600 baud or B/D at 3200."""
    sign = (soft > 0).astype("u1")
    inner = (abs(soft) < 2 / 3).astype("u1")
    if baud == 1600:
        streams = (("A", sign, soft), ("C", inner, soft)) if levels == 4 else (("A", sign, soft),)
    elif levels == 2:
        streams = (
            ("A", sign[::2], soft[::2]),
            ("C", sign[1::2], soft[1::2]),
        )
    else:
        streams = (
            ("A", sign[::2], soft[::2]),
            ("B", inner[::2], soft[::2]),
            ("C", sign[1::2], soft[1::2]),
            ("D", inner[1::2], soft[1::2]),
        )
    phases = {}
    for name, bits, symbols in streams:
        blocks = min(_FLEX_BLOCKS, len(bits) // _FLEX_BLOCK)
        carrier = []
        for index in range(blocks):
            block = symbols[index * _FLEX_BLOCK : (index + 1) * _FLEX_BLOCK]
            carrier.append(bool(np.count_nonzero(np.abs(block) >= 0.2) >= len(block) // 2))
        phases[name] = _flex_words(bits, carrier)
    return phases


def _flex_sum(word):
    return word is not None and sum((word >> i) & 15 for i in range(0, 21, 4)) & 15 == 15


def _flex_text(words, width, skip):
    # Keep an erased character in place even if only some of its bits are missing.
    bits = [(word >> i & 1) if word is not None else None for word in words for i in range(21)]
    chars = []
    for i in range(skip, len(bits) - width + 1, width):
        group = bits[i : i + width]
        if None in group:
            chars.append(" ")
            continue
        value = sum((bit or 0) << k for k, bit in enumerate(group))
        if width == 4:
            chars.append(_FLEX_NUMERIC[value])
        elif value != 3:  # ETX is fill, not another character
            chars.append(chr(value) if 32 <= value <= 126 else " ")
    return "".join(chars)


def _flex_pack(words) -> str:
    return "".join(f"{word:06x}" for word in words)


def _flex_address(first, second=None):
    """Return capcode and service from a checked short or two-word long address."""
    if first is None:
        return None
    if 0x008001 <= first <= 0x1E0000:
        return first - 0x8000, "S"
    if second is None:
        return None
    if 1 <= first <= 0x008000 and 2064383 <= second <= 2097150:
        return first + (2097151 - second) * 32768 + 2068480, "L"
    if 1 <= first <= 0x008000 and 1966081 <= second <= 2031616:
        return first + (second - 1933312) * 32768 + 2068480, "L"
    if 2064383 <= first <= 2097150 and 1966081 <= second <= 2031616:
        return (first - 2064383) + (second - 1867776) * 32768 + 2068479, "L"
    return None


def _flex_missing_reason(indices, available):
    return "truncated" if any(index >= available for index in indices) else "check_failed"


def _flex_chars(words, skip=0):
    bits = []
    for word in words:
        if word is None:
            return None
        bits.extend((word >> i) & 1 for i in range(21))
    chars = []
    for start in range(skip, len(bits) - 6, 7):
        value = sum(bit << k for k, bit in enumerate(bits[start : start + 7]))
        if value == 3:
            continue
        chars.append(chr(value) if 32 <= value <= 126 else " ")
    return "".join(chars)


def _flex_hex(data_words) -> str:
    def nibbles(words):
        bits = [(word >> bit) & 1 for word in words for bit in range(21)]
        return "".join(
            "0123456789ABCDEF"[bits[i] | bits[i + 1] << 1 | bits[i + 2] << 2 | bits[i + 3] << 3]
            for i in range(0, len(bits) - 3, 4)
        )

    words = list(data_words)
    if len(words) > 1 and words[-1] in (0, 0x1FFFFF):
        return nibbles(words[:-1])
    text = nibbles(words)
    if words:
        last = words[-1]
        top = (last >> 20) & 1
        fill_start = 21
        for bit in range(20, -1, -1):
            if ((last >> bit) & 1) != top:
                break
            fill_start = bit
        if 0 < fill_start < 21:
            real_bits = (len(words) - 1) * 21 + fill_start
            real_nibbles = (real_bits + 3) // 4
            if real_nibbles < len(text):
                text = text[:real_nibbles]
    return text


def _flex_pages(values, frame: dict, *, fragments=None, available=None):
    """Read independently addressed vectors, including long and multipart pages."""
    if fragments is None:
        fragments = {}
    if available is None:
        available = len(values)
    biw = values[0]
    if biw is None or not _flex_sum(biw):
        return
    astart, vstart = 1 + (biw >> 8 & 3), biw >> 10 & 63
    end_vectors = vstart + (vstart - astart)
    if not astart < vstart or end_vectors > len(values):
        return
    i, vec_used = astart, 0
    while i < vstart:
        slot = i
        raw_addr = values[i]
        long = raw_addr is not None and (
            1 <= raw_addr <= 0x008000 or 0x1F7FFF <= raw_addr <= 0x1FFFFE
        )
        if long:
            if i + 1 >= vstart:
                i += 2
                vec_used += 2
                continue
            address_info = _flex_address(raw_addr, values[i + 1])
            i += 2
            j = vstart + vec_used
            vec_used += 2
            if j + 1 >= end_vectors:
                continue
            vector, header_extra = values[j], values[j + 1]
        else:
            address_info = _flex_address(raw_addr, None) if raw_addr is not None else None
            i += 1
            j = vstart + vec_used
            vec_used += 1
            if j >= end_vectors:
                continue
            vector, header_extra = values[j], None
        item: dict = dict(frame, _slot=slot)
        if address_info is not None:
            capcode, service = address_info
            item.update(address=f"{capcode:010}", service=service)
        if vector is None:
            if address_info is not None:
                yield dict(item, _reason="truncated" if j >= available else "check_failed")
            continue
        if vector in (0, 0x1FFFFF):
            # Tone-only addresses can omit the vector. Require checked fill in
            # every remaining vector slot so a missing or broken vector cannot ring.
            if address_info is not None and all(
                word in (0, 0x1FFFFF) for word in values[j:end_vectors]
            ):
                yield dict(item, type="TON", text="", flags="K")
            continue
        if not _flex_sum(vector):
            if address_info is not None:
                yield dict(item, _reason="check_failed")
            continue
        kind = vector >> 4 & 7
        if kind == 0:  # secure payload: never read it
            continue
        if address_info is None:
            yield dict(item, _reason="check_failed")
            continue
        if kind == 1:
            instruction_type = (vector >> 7) & 7
            target = (vector >> 10) & 0x7F
            group_slot = (vector >> 17) & 0xF
            if instruction_type == 0:
                text = f"K.GRP slot={group_slot} deliver_frame={target}"
            elif instruction_type == 1:
                events = (vector >> 9) & 0x7FF
                names = (
                    "traffic_split_ssid",
                    "traffic_split_nid",
                    "chan_setup_change",
                    "new_freq_nid",
                    "new_freq_ssid",
                )
                text = "K.EVT " + (
                    " ".join(name for bit, name in enumerate(names) if events & (1 << bit))
                    or "none"
                )
            else:
                text = f"K.RSV type={instruction_type} data=0x{(vector >> 9) & 0x7FF:03X}"
            yield dict(
                item,
                type="INS",
                text=text,
                flags="K",
                instruction_type=instruction_type,
                target_frame=target,
                group_slot=group_slot,
                frame_hex=_flex_pack([vector]),
            )
            continue
        if kind == 2:
            if vector >> 7 & 3:
                continue
            text = "".join(_FLEX_NUMERIC[vector >> k & 15] for k in (9, 13, 17))
            yield dict(
                item,
                type="NUM" if text.strip() else "TON",
                text=text.rstrip(),
                flags="K",
                frame_hex=_flex_pack([vector]),
            )
            continue
        if kind not in (3, 4, 5, 6, 7):
            continue
        if kind in (3, 4, 7):
            start, count = vector >> 7 & 127, 1 + (vector >> 14 & 7)
            if start < end_vectors:
                continue
            indices = (
                [j + 1, *range(start, start + count - 1)]
                if long
                else list(range(start, start + count))
            )
            if not indices or any(index >= len(values) for index in indices):
                continue
            body = [values[index] for index in indices]
            if kind == 7 and body[0] is not None and body[0] & (1 << 9):
                continue  # numbered numeric with special display format
            reason = None
            if None in body:
                missing = [idx for idx, word in zip(indices, body, strict=True) if word is None]
                reason = _flex_missing_reason(missing, available)
            text = _flex_text(body, 4, 10 if kind == 7 else 2)
            page_type = {3: "NUM", 4: "SPN", 7: "NNM"}[kind]
            if reason:
                yield dict(item, type=page_type, text=text, _reason=reason)
            else:
                yield dict(
                    item,
                    type=page_type,
                    text=text.rstrip(),
                    flags="K",
                    frame_hex=_flex_pack(body),
                )
            continue
        if kind == 5:
            start, count = vector >> 7 & 127, vector >> 14 & 0x7F
            if count < 2 or start < end_vectors:
                continue
            if long:
                stop = start + count - 1
                if stop > len(values):
                    continue
                header = header_extra
                content_indices = list(range(start, stop))
            else:
                stop = start + count
                if stop > len(values):
                    continue
                header = values[start]
                content_indices = list(range(start + 1, stop))
            if header is None:
                reason = "truncated" if (j + 1 if long else start) >= available else "check_failed"
                yield dict(item, type="ALN", _reason=reason)
                continue
            content = [values[index] for index in content_indices]
            frag, cont, msg_n = (header >> 11) & 3, (header >> 10) & 1, (header >> 13) & 0x3F
            initial = frag == 3
            phase = frame.get("routing", "").rsplit(".", 1)[-1]
            key = (item.get("address"), phase, msg_n)
            if initial:
                fragments.pop(key, None)
            reason = None
            if None in content:
                missing = [
                    index
                    for index, word in zip(content_indices, content, strict=True)
                    if word is None
                ]
                reason = _flex_missing_reason(missing, available)
            if initial and not cont:
                text = _flex_text(content, 7, 7)
                if reason:
                    yield dict(item, type="ALN", text=text, _reason=reason)
                else:
                    yield dict(
                        item,
                        type="ALN",
                        text=text,
                        flags="K",
                        frame_hex=_flex_pack([header, *content]),
                    )
                continue
            if reason:
                fragments.pop(key, None)
                continue
            piece = _flex_chars(content, 7 if initial else 0)
            if piece is None:
                fragments.pop(key, None)
                continue
            words_here = [header, *content]
            if cont:
                if initial:
                    fragments[key] = {"parts": [piece], "next_f": 0, "words": list(words_here)}
                else:
                    entry = fragments.get(key)
                    if entry is None or entry["next_f"] != frag:
                        fragments.pop(key, None)
                        continue
                    entry["parts"].append(piece)
                    entry["words"].extend(words_here)
                    entry["next_f"] = (frag + 1) % 3
                continue
            entry = fragments.pop(key, None)
            if entry is None or entry["next_f"] != frag:
                continue
            entry["parts"].append(piece)
            entry["words"].extend(words_here)
            yield dict(
                item,
                type="ALN",
                text="".join(entry["parts"]),
                flags="C",
                frame_hex=_flex_pack(entry["words"]),
            )
            continue
        # kind == 6: binary/hex vector
        start, count = vector >> 7 & 127, vector >> 14 & 0x7F
        if start < end_vectors:
            continue
        if long:
            header = header_extra
            content_indices = list(range(start, start + count - 1))
        else:
            if start >= len(values):
                continue
            header = values[start]
            content_indices = list(range(start + 1, start + count))
        if header is None:
            reason = "truncated" if (j + 1 if long else start) >= available else "check_failed"
            yield dict(item, type="HEX", _reason=reason)
            continue
        frag, cont = (header >> 13) & 3, (header >> 12) & 1
        if frag != 3 or cont:
            continue
        if not content_indices or any(index >= len(values) for index in content_indices):
            continue
        content = [values[index] for index in content_indices]
        if content[0] is None:
            reason = _flex_missing_reason([content_indices[0]], available)
            yield dict(item, type="HEX", _reason=reason)
            continue
        hdr2, data_words = content[0], content[1:]
        if any(word is None for word in data_words):
            missing = [
                index
                for index, word in zip(content_indices[1:], data_words, strict=True)
                if word is None
            ]
            yield dict(item, type="HEX", _reason=_flex_missing_reason(missing, available))
            continue
        yield dict(
            item,
            type="HEX",
            text=_flex_hex(data_words),
            flags="K",
            blocking=(hdr2 >> 4) & 0xF or 16,
            display_rtl=bool((hdr2 >> 2) & 1),
            header_msg=bool((hdr2 >> 3) & 1),
            status_info=bool((hdr2 >> 8) & 1),
            frame_hex=_flex_pack([header, *content]),
        )


def _flex(pcm, clock_map):
    reader = Flex()
    pages = defaultdict(list)
    totals = defaultdict(lambda: [0, 0])
    fragments: dict = {}
    step = CHUNK_SECONDS * AUDIO_RATE
    for pos in range(0, len(pcm), step):
        left = max(0, pos - AUDIO_RATE // 10)
        freq = _FlexFrequency(pcm[left : pos + step + 2 * AUDIO_RATE])
        symbol = AUDIO_RATE / reader.BAUD
        for hit in freq.search(reader.MARKER, reader.BAUD, 0.85):
            at = left + hit.at - symbol / 2
            start = hit.at - 16 * symbol
            if not pos <= at < pos + step or not freq.holds(start, 64, reader.BAUD):
                continue
            mode = reader._mode(freq, hit, start)
            info = reader._information(freq, hit, start + 80 * symbol)
            if mode is None or info is None:
                continue
            baud, levels = reader.MODES[mode]
            speed = baud * (levels // 2)
            data = reader._data(freq, start + 112 * symbol, baud)
            count = _FLEX_BLOCKS * _FLEX_BLOCK * (baud // reader.BAUD)
            period = AUDIO_RATE / baud
            streams = baud // reader.BAUD
            best, score = {}, (-1, -1, -1, -1)
            for shift in (0, -0.17, 0.17, -0.34, 0.34):
                first = data + shift * period
                if first >= freq.sum.size - 1:
                    continue
                available_symbols = int((freq.sum.size - 1 - first) / period) + 1
                use_count = min(count, available_symbols)
                if use_count // streams < _FLEX_BLOCK:
                    continue
                soft = freq.after(hit, first, use_count, baud)
                phases = _flex_phases(soft, baud, levels)
                tail = soft[-_FLEX_BLOCK * streams :]
                carrier = np.count_nonzero(abs(tail) >= 0.2) >= len(tail) // 2
                complete = {
                    name
                    for name, (v, e, avail) in phases.items()
                    if avail == 88
                    and carrier
                    and sum(w is not None and not n for w, n in zip(v[-8:], e[-8:], strict=True))
                    >= 4
                }
                rank = (
                    len(complete),
                    sum(
                        avail - sum(1 for index in range(avail) if values[index] is None)
                        for values, _, avail in phases.values()
                    ),
                    -sum(sum(errors[:avail]) for _, errors, avail in phases.values()),
                    sum(avail for _, _, avail in phases.values()),
                )
                if rank > score:
                    best = {name: (*part, name in complete) for name, part in phases.items()}
                    score = rank
                if rank[0] == len(phases) and rank[1] == 88 * len(phases) and rank[2] == 0:
                    break
            for phase, (values, errors, available, _complete) in best.items():
                bad = sum(1 for index in range(available) if values[index] is None)
                totals[speed][0] += available - bad
                totals[speed][1] += bad
                t = at / AUDIO_RATE
                header = {
                    "speed": speed,
                    "levels": levels,
                    "routing": f"{info >> 4 & 15:02}.{info >> 8 & 127:03}.{phase}",
                    "at": float(np.interp(t, *clock_map)) if clock_map else t,
                    "phase_corrected_words": sum(bool(n) for n in errors[:available]),
                    "phase_corrected_bits": sum(errors[:available]),
                    "_phase_bad": bad,
                }
                if bad:
                    header["phase_failed_words"] = bad
                pages[speed].extend(
                    _flex_pages(values, header, fragments=fragments, available=available)
                )
    return pages, totals


_FLEX = re.compile(
    r"^FLEX(?:_NEXT)?[|:].*?\b(1600|3200|6400)/(\d)\b.*?[| ](ALN|NUM|TON|BIN|HEX|SPN|INS|SIN|NNM|UNK)[| ]"
)
_STATS = re.compile(r"^FLEX_NEXT\|(\d+)/\d+\|[^|]+\|BCH\|[^|]+\|0:(\d+)\|1:(\d+)\|2:(\d+)\|U:(\d+)")


def _flex_times(pcm, limit):
    """FLEX sync A and exact BCH frame information. Match by cycle and frame."""
    samples = _resample_audio(pcm.astype("f4"), 6400, AUDIO_RATE)
    bits = (ndimage.uniform_filter1d(samples, 4) > 0).astype("u1")
    marker = np.unpackbits(np.frombuffer(bytes.fromhex("59395555"), "u1"))
    seen = set()
    for phase in range(4):
        hard = bits[phase::4]
        for inv in (0, 1):
            for match in re.finditer((marker ^ inv).tobytes(), hard.tobytes()):
                # After A come inverse mode (16), reversals (16), then FIW.
                at = match.start()
                start = match.end() + 32
                if at >= limit * 1600 or start + 32 > len(hard):
                    continue
                word = int.from_bytes(np.packbits(hard[start : start + 32] ^ inv).tobytes())
                if codeword(word >> 11) != word:
                    continue
                value = int(f"{word >> 11:021b}"[::-1], 2)
                if sum(value >> k & 15 for k in range(0, 21, 4)) % 16 != 15:
                    continue
                key = (value >> 4 & 15, value >> 8 & 127)
                if not any((key, at + d) in seen for d in (-1, 0, 1)):
                    seen.add((key, at))
                    yield key, at / 1600, inv == 0


def _place(items, anchors, clock_map):
    """Use only unambiguous matches. A FLEX phase can carry multiple pages."""
    for item in items:
        if route := re.fullmatch(r"(\d+)\.(\d+)\..+", item.get("routing", "")):
            times = anchors.get((int(route[1]), int(route[2])), [])
            if len(times) == 1:
                item["at"] = float(np.interp(times[0], *clock_map)) if clock_map else times[0]


def _read_external(pcm, clock_map, executable, *, stream=None, clip=False):
    """Read checked pages from the configured FLEX_NEXT program, when available."""
    pages = defaultdict(list)
    totals = defaultdict(lambda: [0, 0])
    if stream is None:
        pad = np.zeros(AUDIO_RATE // 2, "<i2")
        source = {"input": np.r_[pad, pcm, pad].astype("<i2").tobytes()}
    else:
        stream.seek(0)
        source = {"stdin": stream}
    try:
        result = run_program(
            [
                "multimon-ng",
                "-v",
                "1",
                "-q",
                "-c",
                "-t",
                "raw",
                "-a",
                "FLEX_NEXT",
                "-",
            ],
            **source,
            executable=executable,
            env=decoder_env(),
            capture_output=True,
            check=True,
            timeout=3 if clip else 45 + len(pcm) // AUDIO_RATE,
        )
    except OSError, subprocess.SubprocessError:
        raise ReaderError("multimon-ng failed to read the channel") from None
    # FLEX_NEXT reports the BCH totals after the messages for each phase.
    # Do not transfer a clean phase's evidence to another phase or frame.
    pending = defaultdict(list)
    for line in result.stdout.decode("latin1").splitlines():
        if m := _STATS.match(line):
            baud, exact, one, two, bad = map(int, m.groups())
            totals[baud][0] += exact + one + two
            totals[baud][1] += bad
            group = pending.pop((line.split("|")[1], line.split("|")[2]), [])
            if not bad and exact + one + two == 88:
                for item in group:
                    item.update(phase_corrected_words=one + two, phase_corrected_bits=one + 2 * two)
                    pages[baud].append(item)
        elif _FLEX.match(line) and line.startswith("FLEX_NEXT|"):
            item = page(line)
            # Do not return opaque or protected payload types, even from a clean phase.
            if "address" in item and item["type"] in (
                "ALN",
                "NUM",
                "TON",
                "SPN",
                "INS",
                "SIN",
                "NNM",
                "HEX",
                "BIN",
            ):
                pending[line.split("|")[2], item["routing"]].append(item)
    if not pages:
        return pages, totals
    found = defaultdict(list)
    step = CHUNK_SECONDS * AUDIO_RATE
    for start in range(0, len(pcm), step):
        left = max(0, start - AUDIO_RATE // 10)
        for key, t, positive in _flex_times(
            pcm[left : start + step + AUDIO_RATE], (start + step - left) / AUDIO_RATE
        ):
            if t * AUDIO_RATE >= start - left:
                found[key].append((t + left / AUDIO_RATE, positive))
    # Viewer clips expose only text in the selected polarity. Batch reads
    # can keep checked messages with ambiguous anchors, dated as a range.
    anchors = {
        key: [t for t, _ in hits]
        for key, hits in found.items()
        if not clip or (len(hits) == 1 and hits[0][1])
    }
    for items in pages.values():
        _place(items, anchors, clock_map)
        if clip:
            items[:] = [item for item in items if "at" in item]
    return pages, totals


def _read(pcm, mode, clock_map=None):
    return _pocsag(pcm, clock_map) if mode == "pocsag" else _flex(pcm, clock_map)


def _variants(iq, rate, mode, executable=None, *, retry_on_tool_failure=False):
    def checked(pcm, timing=None, stream=None):
        native = _read(pcm, mode, clock_map=timing)
        compatibility = None
        if executable is not None:
            try:
                compatibility = _read_external(pcm, timing, executable, stream=stream)
            except ReaderError:
                # A saved window must be retried: native results need not cover
                # every long address or multipart page the selected tool can read.
                if retry_on_tool_failure:
                    raise
        return native, compatibility

    clock_map = ([0.0], [0.0])
    if len(iq) <= rate * CHUNK_SECONDS:
        for fitted, fixed in _segments(iq, rate, clock_map):
            yield checked(fitted, clock_map)
            if fitted is not fixed and not np.array_equal(fitted, fixed):
                yield checked(fixed)
        return
    # Keep both clocks continuous across processing joins without holding all PCM in RAM.
    # Share the same PCM with the optional program, without the acquisition padding in native.
    with tempfile.TemporaryFile() as fitted_file, tempfile.TemporaryFile() as fixed_file:
        pad = bytes(AUDIO_RATE) if executable is not None else b""
        for stream in (fitted_file, fixed_file):
            stream.write(pad)
        distinct = False
        for fitted, fixed in _segments(iq, rate, clock_map):
            if not distinct and fitted is not fixed:
                distinct = not np.array_equal(fitted, fixed)
            fitted_file.write(fitted)
            fixed_file.write(fixed)
        for stream in (fitted_file, fixed_file) if distinct else (fitted_file,):
            count = (stream.tell() - len(pad)) // 2
            if count:
                stream.write(pad)
                stream.flush()
                pcm = np.memmap(stream, dtype="<i2", mode="r", offset=len(pad), shape=(count,))
                yield checked(pcm, clock_map if stream is fitted_file else None, stream)


def _combine(choices, mode):
    """Merge independent clocks at address slots or FLEX phases, never by window count."""
    if mode == "flex":
        phases = defaultdict(list)
        for items in choices:
            groups = defaultdict(list)
            for item in items:
                groups[item["routing"], item.get("at", -float("inf"))].append(item)
            for (route, _), group in groups.items():
                phases[route].append(group)
        for groups in phases.values():
            times = []

            def start(group):
                return group[0].get("at", -float("inf"))

            for group in sorted(groups, key=start):
                if not times or start(group) > start(times[-1][0]) + 0.005:
                    times.append([])
                times[-1].append(group)
            for copies in times:
                # Do not merge words from separately fitted clocks into a page.
                yield from min(copies, key=_flex_score)
        return
    slots = []
    for item in sorted((v for values in choices for v in values), key=lambda v: v["at"]):
        # The fastest address slots are 13.3 ms apart.
        if not slots or item["at"] - slots[-1][0]["at"] > 0.005:
            slots.append([])
        slots[-1].append(item)
    for slot in slots:
        checked = [v for v in slot if "certainty" not in v]
        if not checked:
            if len({(v["address"], v["function"]) for v in slot}) == 1:
                yield min(slot, key=lambda v: v["corrected_bits"])
            continue
        labels = listen_pages.decisions(checked)
        seen = set()
        for item in sorted(checked, key=lambda v: v["corrected_bits"]):
            key = listen_pages.reading(item)
            if key not in seen:
                yield dict(item, certainty=labels[key]) if labels else item
                seen.add(key)


def flex_clip_text(iq: np.ndarray, rate: int, executable: str | None) -> tuple[str, ...]:
    """Checked FLEX text in normal IQ from a short clip, without addresses or raw bodies."""
    if len(iq) > rate * CHUNK_SECONDS:
        raise ValueError("FLEX clip exceeds one decoder chunk")
    clock_map = ([0.0], [0.0])
    variants = []
    for fitted, fixed in _segments(iq, rate, clock_map):
        for pcm, timing in ((fitted, clock_map), (fixed, None)):
            if timing is None and (fitted is fixed or np.array_equal(fitted, fixed)):
                continue
            native, _ = _flex(pcm, timing)
            variants.append([item for items in native.values() for item in items])
            if executable is not None:
                pages, _ = _read_external(pcm, timing, executable, clip=True)
                variants.append([item for items in pages.values() for item in items])
    pages = sorted(_combine(variants, "flex"), key=lambda item: item["at"])
    return tuple(
        item["text"].replace("\0", "\ufffd")
        for item in pages
        if item.get("_reason") is None and item["type"] in ("ALN", "NUM") and item["text"]
    )


def _flex_score(group):
    first = group[0]
    if "_phase_bad" not in first:  # externally checked viewer clips
        return 0, first["phase_corrected_bits"], -len(group)
    return (
        -sum("_reason" not in item for item in group),
        first["_phase_bad"],
        first["phase_corrected_bits"],
    )


def read(iq, rate, mode, *, owned=None, retry_on_tool_failure=False):
    """Locate checked pages; saved reads must surface a failed optional tool."""
    rows, stats = _locate(iq, rate, mode, owned, retry_on_tool_failure=retry_on_tool_failure)
    return [
        (at, check, _page_fields(item))
        for at, check, item in rows
        if mode == "pocsag" or "_reason" not in item
    ], stats


def read_with_partials(iq, rate, mode, *, owned=None, retry_on_tool_failure=False):
    """Locate pages and private near misses, with the same retry policy as read."""
    rows, stats = _locate(iq, rate, mode, owned, retry_on_tool_failure=retry_on_tool_failure)
    output = []
    for at, check, item in rows:
        fields = _page_fields(item)
        if reason := item.get("_reason"):
            fields.pop("certainty", None)
            if isinstance(raw := fields.get("frame_hex"), str):
                fields["bytes"] = list(bytes.fromhex(raw))
                fields["bytes_hex"] = raw.lower()
            readable = [
                k
                for k in (
                    "address",
                    "function",
                    "routing",
                    "type",
                    "text",
                    "words",
                    "frame_hex",
                    "bytes",
                    "bytes_hex",
                    "speed",
                )
                if fields.get(k) is not None
            ]
            marker = {"reason": reason, "fields": readable}
            if "corrected_bits" in fields:
                marker["corrected"] = fields["corrected_bits"]
            result = {
                "passed": False if reason == "check_failed" else None,
                "check": None,
                "certainty": "measured",
                "partial_decode": marker,
                "decoded": fields,
                "event_index": item.get("_slot", 0)
                + 88 * "ABCD".find(fields.get("routing", "A")[-1]),
                "time_basis": fields["time_basis"],
            }
            output.append((at, None, result))
        else:
            output.append((at, check, fields))
    return output, stats


def _page_fields(item):
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _locate(iq, rate, mode, owned, *, retry_on_tool_failure):
    if mode not in MODES or rate <= 0:
        raise ValueError("expected paging mode and positive sample rate")
    if len(iq) < rate // 10:
        return [], (0, 0)
    cuts = list(spans(iq, rate, paging=True))
    if owned is not None and mode == "pocsag":
        # Locate bursts on the whole seam, then omit independent cuts that
        # cannot own an address. Rounding can move the last sample up to b.
        # FLEX also needs the other routes to reconcile its continuous pass.
        first, stop = owned
        cuts = [(a, b) for a, b in cuts if b >= first and a < stop]
    executable = find("multimon-ng") if mode == "flex" else None
    rows, legacy, stats = _read_cuts(
        iq, rate, mode, cuts, executable, retry_on_tool_failure=retry_on_tool_failure
    )
    if mode == "flex":
        # Keep a continuous pass in case the burst finder splits one frame.
        # Track the frame time as well as its route: the route eventually repeats.
        whole = bounds(iq, rate)
        if cuts != [whole] and whole[1] - whole[0] >= rate:
            stream, old_stream, totals = _read_cuts(
                iq, rate, mode, [whole], executable, retry_on_tool_failure=retry_on_tool_failure
            )
            rows = [
                (item.pop("at"), item.pop("_check"), item)
                for item in _combine(
                    [
                        [dict(item, at=t, _check=check) for t, check, item in group]
                        for group in (rows, stream)
                    ],
                    "flex",
                )
            ]
            # Preserve the compatibility reader's continuity across phases and its
            # existing route/window semantics, independent of the native merge.
            routes = {item["routing"] for _, _, item in legacy}
            legacy.extend(row for row in old_stream if row[2]["routing"] not in routes)
            stats = max(stats, totals, key=lambda pair: pair[0])
        rows = _prefer_legacy(rows, legacy)
        named = defaultdict(list)
        for t, _, item in rows:
            named[item["routing"][:6]].append(t)
        rows.extend(
            row
            for row in _idle(iq, rate)
            if not any(abs(t - row[0]) <= 0.005 for t in named[row[2]["routing"]])
        )
        rows.sort(key=lambda row: row[0])
    return rows, stats


def _prefer_legacy(native, legacy):
    """Keep installed-reader results and fill gaps with independent native pages."""
    if not legacy:
        return native
    by_route = defaultdict(list)
    for at, _, fields in legacy:
        by_route[fields["routing"]].append((at, fields))
    kept = list(legacy)
    for row in native:
        at, check, fields = row
        same_frame = [
            old
            for t, old in by_route.get(fields["routing"], ())
            if old["time_basis"] == "frame" and abs(at - t) <= 0.005
        ]
        # A checked legacy phase had no erasure, so a competing native
        # sampling choice cannot add damaged pages at that same frame.
        if not check and same_frame:
            continue
        if any(
            (old["address"], old["type"]) == (fields.get("address"), fields.get("type"))
            for old in same_frame
        ):
            continue
        kept.append(row)
    return kept


def _idle(iq, rate):
    """Name frames that say themselves that they hold no page.

    A system with nothing to send can stop after the first of the eleven blocks, so the frame
    is on the air for 0.3 s. It does not contain a complete phase.
    """
    taps = signal.firwin(201, min(CHANNEL_HZ, 0.45 * rate), fs=rate).astype(np.float32)
    guard, size = rate, rate * CHUNK_SECONDS
    for pos in range(0, len(iq), size):
        first = max(0, pos - guard)
        part = np.asarray(iq[first : pos + size + guard], np.complex64)
        if len(part) < rate // 4:
            continue
        part = signal.oaconvolve(part, taps, mode="same").astype(np.complex64)
        times = (Span(0, len(part) / rate),)
        source = Candidate(0, -CHANNEL_HZ, CHANNEL_HZ, 0, 0, 0, 1, times)
        reader = Flex()
        for at, mode, cycle, frame in reader.empty_frames(Channel(source, rate, part, times, 0)):
            if not pos <= round(first + at * rate) < pos + size:
                continue
            baud, levels = reader.MODES[mode]
            yield (
                first / rate + at,
                "BCH and checksums",
                {
                    "speed": baud * (levels // 2),
                    "levels": levels,
                    "routing": f"{cycle:02}.{frame:03}",
                    "type": "idle",
                    # From the sync word to the end of the first block: 96 bits, then the
                    # second sync and the block. This is a measured length, not a window.
                    "duration_s": 96 / 1600 + 0.025 + 0.16,
                    "time_basis": "",
                },
            )


def _read_cuts(iq, rate, mode, cuts, executable, *, retry_on_tool_failure):
    rows, legacy = [], []
    good = bad = 0
    native_check = "BCH and parity" if mode == "pocsag" else "BCH and header checksums"
    for a, b in cuts:
        fitted, compatible = [], []
        for native, prior in _variants(
            iq[a:b], rate, mode, executable, retry_on_tool_failure=retry_on_tool_failure
        ):
            fitted.append(native)
            if prior is not None:
                compatible.append(prior)
        both = fitted + compatible
        for speed in sorted(set().union(*(set(x) | set(y) for x, y in both))):
            # The same words from two clocks or programs are not independent evidence.
            valid, invalid = max((stats[speed] for _, stats in both), key=lambda x: x[0])
            good += valid
            bad += invalid
            for output, variants, kind in (
                (rows, fitted, native_check),
                (legacy, compatible, "multimon-ng BCH"),
            ):
                for item in _combine([pages[speed] for pages, _ in variants], mode):
                    fields = item.copy()
                    at = fields.pop("at", None)
                    check = None if "_reason" in fields else kind
                    duration = (b - a) / rate
                    if at is None or not 0 <= at < duration:
                        at, window, basis = 0, duration, "range"
                    else:
                        window, basis = (
                            min(1.0, duration - at),
                            "address" if mode == "pocsag" else "frame",
                        )
                    output.append(
                        (a / rate + at, check, dict(fields, time_window_s=window, time_basis=basis))
                    )
    return rows, legacy, (good, bad)
