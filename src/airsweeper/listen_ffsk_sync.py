"""Measure 1200 baud FFSK bursts and check the empirical telemetry format after 3B28.

The FM tones (1200 Hz for one, 1800 Hz for zero), alternating lead and traffic sync
follow MPT 1327. The blocks that follow are observed, not MPT codewords. They use
Hamming(31,26) with x^5 + x^2 + 1, a fixed zero bit and a two-bit length marker.
We detect errors without correcting any. The packet ends in CRC-16/XMODEM (0x1021,
initial zero, big endian). The separate mpt reader checks MPT 1327 codewords.

For independent fair noise bits, at most 529/2^32 match training and sync within
two errors. Each specified marker and its six check bits cost 1/256 per block.
Six bytes require two blocks with markers 0,3. For n >= 3 there are three possible
final markers. Including the CRC, the conditional chance is bounded by
(256^-2 + 3 * 256^-3 / (1 - 1/256)) / 65536 < 2.36e-10.
Timing retries still test at most every sample alignment. At 24 kHz for 24 hours,
even counting two filters and three overlapping windows per position, the union
bound is 86400 * 24000 * 2 * 3 * 529 / 2^32 * 2.36e-10 < 3.7e-7.
This model does not cover structured interference.
"""

import binascii
import math

import numpy as np
from scipy import ndimage, signal

NAME = "listen_ffsk_sync"
VERSION = 3
MODES = ("ffsk-3b28",)
COUNTED_MODES = MODES
_MAX_BLOCKS = 8  # Twice the observed four blocks, well inside the one-second lookahead
_FS = 24_000
_BIT = _FS // 1200
_WORD = 0x3B28
_TRAINING = 16
_BITS = [1, 0] * (_TRAINING // 2) + [_WORD >> k & 1 for k in range(15, -1, -1)]
_WHOLE = 0.5  # share of the amplitude that fits training and word
_WRONG = 3  # bits of the word. Some other words fit the waveform at 0.8 of its own fit
_STEP = _FS // 1000
_GAP = 10  # steps


def _pattern():
    """The two tones of training and word as one rotating phase."""
    wave = np.exp(2j * np.pi * np.cumsum(np.repeat(np.where(_BITS, 1200, 1800), _BIT) / _FS))
    return wave - wave.mean()  # the carrier's offset is not part of the pattern


_WAVE = _pattern()


def _fit(track, wave):
    """How well the track fits at each start, from 0 to 1, for any phase of the tones."""
    size = wave.size
    found = abs(signal.oaconvolve(track, wave[::-1].conj(), mode="valid"))
    ones = np.ones(size) / size
    mean = signal.oaconvolve(track, ones, mode="valid")
    power = signal.oaconvolve(track * track, ones, mode="valid") - mean**2
    return found * math.sqrt(2) / (size * np.sqrt(np.maximum(power, 1.0)))


_TONES = np.exp(2j * np.pi * np.outer(np.arange(_BIT) / _FS, (1200, 1800)))


def _bits(samples, offset):
    one, zero = abs((samples.reshape(-1, _BIT) - offset) @ _TONES).T
    return one > zero


def _packet(data):
    packet = bytearray()
    for start in range(0, len(data), 4):
        block = data[start : start + 4]
        header = block[0]
        if header & 1:
            return None
        # Octets arrive MSB first, least significant octet of the codeword first.
        word = int.from_bytes(block, "little") >> 1
        while word.bit_length() > 5:
            word ^= 0x25 << (word.bit_length() - 6)
        if word:
            return None
        valid = header >> 6
        packet.extend(block[1 : 1 + (valid or 3)])
        if valid:
            if len(packet) >= 6 and any(packet) and binascii.crc_hqx(packet, 0) == 0:
                return packet
            return None
    return None


def _decode(track, start):
    # The waveform peak can be a few samples off the best symbol boundary.
    for shift in (0, -1, 1, -2, 2, -3, 3):
        first = start + shift
        body = first + _WAVE.size
        count = min(_MAX_BLOCKS, (track.size - body) // (32 * _BIT))
        if first < 0 or count < 2:
            continue
        lead = track[first:body]
        offset = lead.mean()
        if np.count_nonzero(_bits(lead, offset) != _BITS) > 2:
            continue
        bits = _bits(track[body : body + count * 32 * _BIT], offset)
        if packet := _packet(np.packbits(bits).tobytes()):
            return packet
    return None


_NARROW = signal.firwin(81, 2500, fs=_FS).astype("f4")


def _retry(x, start):
    # Reduce FM clicks on weak bursts without changing the carrier measurements.
    # Only filter the candidate and enough guard samples for the FIR and timing search.
    guard = _NARROW.size // 2 + 3
    first = max(start - guard, 0)
    stop = start + _WAVE.size + _MAX_BLOCKS * 32 * _BIT + guard
    narrow = np.convolve(x[first:stop], _NARROW, mode="same")
    track = np.angle(narrow[1:] * narrow[:-1].conj()) * (_FS / (2 * np.pi))
    return _decode(np.clip(track, -5000, 5000), start - first)


def _errors(track, start):
    """Bits of the word that come out wrong, each decided by its stronger tone."""
    first = start + _TRAINING * _BIT
    stop = first + 16 * _BIT
    bits = _bits(track[first:stop], track[start:stop].mean())
    return np.count_nonzero(bits != _BITS[_TRAINING:])


def _starts(track):
    fit = np.r_[0, _fit(track, _WAVE), 0]
    peaks, _ = signal.find_peaks(fit, height=_WHOLE, distance=len(_BITS) * _BIT)
    return [p for p in (peaks - 1).tolist() if _errors(track, p) <= _WRONG]


def _on_air(power, floor, first, stop):
    """Follow the carrier both ways to halfway, in decibels, between its own level and the floor."""
    level = float(np.median(power[first:stop]))
    on = power > min(max(math.sqrt(level * floor), level / 4), level / 2)
    on[first:stop] = True
    left = np.flatnonzero(on[:stop])
    right = np.flatnonzero(on[first:]) + first
    breaks = np.flatnonzero(np.diff(left) > _GAP)
    begin = left[breaks[-1] + 1] if breaks.size else left[0]
    breaks = np.flatnonzero(np.diff(right) > _GAP)
    return int(begin), int(right[breaks[0]] if breaks.size else right[-1]) + 1


def read(iq, rate, mode):
    """Time each checked packet at its 3B28 word and an unchecked burst at carrier onset.

    The duration_s and complete fields describe the carrier visible in this window.
    """
    if mode not in MODES or rate < 16_000:
        raise ValueError("expected ffsk-3b28 at 16 kS/s or more")
    x = np.asarray(iq, dtype=np.complex64)
    if x.size < 0.05 * rate:
        return
    common = math.gcd(_FS, rate)
    if rate != _FS:
        x = signal.resample_poly(x, _FS // common, rate // common)
    x = signal.oaconvolve(x, signal.firwin(161, 6000, fs=_FS).astype("f4"), mode="same")
    track = np.angle(x[1:] * x[:-1].conj()) * (_FS / (2 * np.pi))
    # Clicks in weak signals reach half the sample rate. The tones deviate far less.
    clipped = np.clip(track, -5000, 5000)
    starts = _starts(clipped)
    if not starts:
        return
    size = x.size // _STEP
    power = np.mean(np.abs(x[: size * _STEP].reshape(size, _STEP)) ** 2, axis=1)
    smooth = ndimage.uniform_filter1d(power, 5)
    floor = max(0.0, float(np.percentile(smooth, 10)))  # a running sum can end below zero
    bursts: list[tuple[int, int, list[int]]] = []
    for start in starts:
        begin, end = _on_air(
            smooth, floor, start // _STEP, min(size, start // _STEP + len(_BITS) * 1000 // 1200)
        )
        if bursts and begin < bursts[-1][1]:
            left, right, words = bursts[-1]
            words.append(start)
            bursts[-1] = left, max(right, end), words
        else:
            bursts.append((begin, end, [start]))
    for begin, end, words in bursts:
        fields = {
            "certainty": "measured",
            "modulation": "FFSK",
            "symbol_rate": 1200,
            "sync_words": len(words),
            "offset_hz": round(float(np.median(track[begin * _STEP : end * _STEP]))),
            "duration_s": (end - begin) * _STEP / _FS,
            "level_db": 10 * math.log10(max(float(np.mean(power[begin:end])), 1e-20)),
            # False where the samples begin or end during the burst.
            "complete": begin > 0 and end < size,
        }
        found = False
        for start in words:
            if packet := _decode(clipped, start) or _retry(x, start):
                yield (
                    (start + _TRAINING * _BIT) / _FS,
                    "Hamming(31,26) + CRC-16/XMODEM",
                    {
                        **fields,
                        "certainty": "decoded",
                        "frame_hex": packet.hex(),
                        "layout": "joined data bytes including final big-endian CRC-16",
                    },
                )
                found = True
        if not found:
            yield begin * _STEP / _FS, None, fields


def read_counted(iq, rate, mode, *, owned=None):
    """Count checked packets and failed bursts once, in the window owning their onset."""
    rows = list(read(iq, rate, mode))
    passed = failed = 0
    for delay, check, _ in rows:
        if owned is None or owned[0] <= round(delay * rate) < owned[1]:
            if check:
                passed += 1
            else:
                failed += 1
    return rows, (passed, failed)
