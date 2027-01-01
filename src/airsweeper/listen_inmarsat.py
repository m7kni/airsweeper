"""Recover public STD-C signalling from a tuned, recorded channel.

Soft acquisition and frame recovery adapted from the owner's weak-signal
prototype. Only checked public fields leave this module.

Wire format cross-checks (no code used): SatDump 9fee0793c7d42bea2d401d330422e18c33c126fa,
plugins/inmarsat_support/stdc/decode_utils.cpp (marker, rows and whitening table),
module_stdc_decoder.cpp (convolutional taps), packets_structs.h (56-107 for lengths
and checksum, 598-696 for EGC headers), pkt_parser.cpp (47-48 for padding) and
pkt_structs.cpp (513-514 for coastal service, get_address_length for sizes);
cropinghigh/inmarsatc cda1242e79981d71cd8608e971c8dbc691942b10,
inmarsatc_decoder.cpp (public whitening sequence).
"""

from functools import cache
from math import ceil, gcd

import numpy as np
from scipy import fft, signal

_BAUD = 1200
_SPS = 8
_RATE = _BAUD * _SPS
_ROWS = 64
_COLUMNS = 162
_SYMBOLS = _ROWS * _COLUMNS
_FRAME_S = _SYMBOLS / _BAUD
# The unique word is sent twice per row; only the data columns are interleaved.
_MARKER = 2 * np.unpackbits(np.frombuffer(bytes.fromhex("07eacdda4e2f28c2"), "u1")).astype(int) - 1
_ROW_ORDER = (23 * np.arange(_ROWS)) % _ROWS
_POLYNOMIALS = (0o133, 0o171)

# Geographic SafetyNET service: address length in octets. No FleetNET or
# group/system calls. The address must fit but is never read or retained.
_SAFETYNET = {0x04: 7, 0x13: 6, 0x14: 7, 0x24: 7, 0x31: 4, 0x34: 7, 0x44: 7}

# Acquisition bounds, not format constants.
_CARRIER_HZ = 1200
_STEP_S = 24
_MARGIN_S = 2


@cache
def _filters():
    channel = signal.firwin(97, _CARRIER_HZ + _BAUD * 0.8, fs=_RATE)
    t = np.arange(-8 * _SPS, 8 * _SPS + 1) / _SPS
    alpha = 0.6
    rrc = np.empty_like(t)
    nz = t != 0
    u = t[nz]
    rrc[nz] = (
        np.sin(np.pi * u * (1 - alpha)) + 4 * alpha * u * np.cos(np.pi * u * (1 + alpha))
    ) / (np.pi * u * (1 - (4 * alpha * u) ** 2))
    rrc[~nz] = 1 - alpha + 4 * alpha / np.pi
    return channel, rrc


def _carrier(samples):
    """Find BPSK's doubled carrier in overlapping short spectra and fit its drift."""
    size = 2 * _RATE
    nfft = fft.next_fast_len(4 * size)
    bins = np.arange(
        -round(2 * _CARRIER_HZ * nfft / _RATE), round(2 * _CARRIER_HZ * nfft / _RATE) + 1
    )
    window = np.hanning(size)
    times, peaks = [], []
    for at in range(0, len(samples) - size + 1, size // 2):
        power = np.abs(fft.fft(samples[at : at + size] ** 2 * window, nfft)[bins])
        peak = int(power.argmax())
        if power[peak] > 5.5 * np.median(power):
            times.append((at + size / 2) / _RATE)
            peaks.append(bins[peak] * _RATE / (2 * nfft))
    if len(peaks) < 3:
        return None
    hz = np.array(peaks)
    use = np.abs(hz - np.median(hz)) < 30
    if np.count_nonzero(use) < 3:
        return None
    return np.polyfit(np.array(times)[use], hz[use], min(2, np.count_nonzero(use) - 2))


def _soft(iq, rate):
    factor = gcd(rate, _RATE)
    up, down = _RATE // factor, rate // factor
    if rate == _RATE:
        base = iq
    elif max(up, down) <= 512:
        base = signal.resample_poly(iq, up, down)
    else:
        # An unusual clock rate can give a very long polyphase filter.
        base = signal.resample(iq, round(len(iq) * _RATE / rate))
    if not np.isfinite(base).all():
        return None
    scale = np.max(np.abs(base))
    if not scale:
        return None
    channel, rrc = _filters()
    base = signal.convolve(base / scale, channel, mode="same")
    drift = _carrier(base)
    if drift is None:
        return None
    t = np.arange(len(base)) / _RATE
    phase = 2 * np.pi * np.polyval(np.polyint(drift), t)
    matched = signal.convolve(base * np.exp(-1j * phase), rrc, mode="same")

    # Measure the symbol clock in the power envelope. Fit the phase rather
    # than assuming the sample and transmitter clocks run at the same speed.
    clock = (np.abs(matched) ** 2) * np.exp(-2j * np.pi * np.arange(len(t)) / _SPS)
    size = 4 * _RATE
    starts = np.arange(0, len(clock) - size + 1, _RATE)
    angles = np.unwrap([np.angle(clock[at : at + size].sum()) for at in starts])
    slope, origin = np.polyfit((starts + size / 2) / _RATE, angles, 1)
    clock_hz = _BAUD + slope / (2 * np.pi)
    k = np.arange(-1, ceil(t[-1] * clock_hz) + 2)
    stamp = (k - origin / (2 * np.pi)) / clock_hz
    stamp = stamp[(stamp >= 0) & (stamp <= t[-1])]
    symbols = np.interp(stamp, t, matched)
    phase = np.unwrap(np.angle(np.convolve(symbols**2, np.hanning(121), "same"))) / 2
    return stamp, (symbols * np.exp(-1j * phase)).real


def _starts(soft, trials):
    """Correlate just the two marker columns before attempting a soft decode."""
    count = len(soft) - _SYMBOLS + 1
    if count <= 0:
        return []
    pairs = np.sign(soft[:-1]) + np.sign(soft[1:])
    score = np.zeros(count)
    for row, bit in enumerate(_MARKER):
        pos = row * _COLUMNS
        score += bit * pairs[pos : pos + count]
    # A fit with a few wrong symbols is useful; a clock or tone alone is not.
    weight = np.abs(score)
    peaks, _ = signal.find_peaks(np.r_[0, weight, 0], height=72, distance=_COLUMNS // 2)
    peaks -= 1
    return sorted(peaks[np.argsort(weight[peaks])[-trials:]])


@cache
def _trellis():
    # Each after-state has two predecessors distinguished by the oldest bit.
    state = np.arange(64)
    bit = state >> 5
    prev = ((state & 31) << 1).astype(np.intp)
    words = (bit * 64 + prev).tolist()
    output = np.array(
        [
            [
                [1 - 2 * (((word | old) & tap).bit_count() & 1) for tap in _POLYNOMIALS]
                for word in words
            ]
            for old in (0, 1)
        ],
        dtype=float,
    )
    return prev, bit, output


def _viterbi(soft):
    prev, bit, output = _trellis()
    metric = np.zeros(64)
    pairs = soft.reshape(-1, 2)
    branch0 = pairs[:, 0, None] * output[0, :, 0] + pairs[:, 1, None] * output[0, :, 1]
    branch1 = pairs[:, 0, None] * output[1, :, 0] + pairs[:, 1, None] * output[1, :, 1]
    route = np.empty((len(pairs), 64), dtype=bool)
    for i, (a, b) in enumerate(zip(branch0, branch1, strict=True)):
        lo, hi = metric[prev] + a, metric[prev + 1] + b
        route[i] = hi > lo
        metric = np.maximum(lo, hi)
    at = int(metric.argmax())
    bits = np.empty(len(pairs), dtype="u1")
    for i in range(len(bits) - 1, -1, -1):
        bits[i] = bit[at]
        at = int(prev[at] + route[i, at])
    return np.packbits(bits, bitorder="little")


@cache
def _whitening():
    # One bit of the public frame whitening sequence covers four octets.
    state = 0x80
    mask = []
    for _ in range(160):
        mask.append(255 if state & 1 else 0)
        state = (state >> 1) | (((state & 0x1D).bit_count() & 1) << 7)
    return np.repeat(np.array(mask, dtype="u1"), 4)


def _checked(packet):
    if packet[-2:] == b"\0\0":
        return False
    total = acc = 0
    for byte in packet:
        total += byte
        acc += total
    return (total | acc) & 255 == 0


def _public(frame):
    # Anchor a frame to a checked bulletin board before looking at later data.
    bulletin = frame[:14]
    if bulletin[0] != 0x7D or not _checked(bulletin):
        return
    number = int.from_bytes(bulletin[2:4], "big")
    if number >= 10000:
        return
    return {
        "variant": "bulletin",
        "network_version": bulletin[1],
        "frame": number,
        "signalling_channels": bulletin[4] >> 2,
        "satellite": bulletin[7] >> 6,
        "station": bulletin[7] & 63,
        "services": int.from_bytes(bulletin[9:11], "big"),
        "safetynet": list(_safetynet(frame, len(bulletin))),
    }


def _safetynet(frame, at):
    seen = set()
    while at < len(frame):
        descriptor = frame[at]
        if not descriptor:
            return  # Padding ends the packet chain.
        if descriptor < 0x80:
            header_size = 1
            length = (descriptor & 0x0F) + 1
        else:
            header_size = 2 if descriptor < 0xC0 else 3
            if at + header_size > len(frame):
                return
            length = header_size + int.from_bytes(frame[at + 1 : at + header_size], "big")
        end = at + length
        if length < header_size + 2 or end > len(frame) or not _checked(frame[at:end]):
            return
        # B0, B1 and B2 share a public header layout. Do not use it on long EGC.
        if header_size > 1 and 0x30 <= (descriptor & 0x3F) <= 0x32:
            if header_size != 2 or length < 10:
                return
            service = frame[at + 2]
            address_length = _SAFETYNET.get(service)
            if address_length is None or length < 10 + address_length or frame[at + 7] != 0:
                return  # Only public geographic EGC in clear IA5 presentation.
            priority = (frame[at + 3] >> 5) & 3
            # Count distinct public pairs, not messages. Never use addresses or sequence IDs.
            if (service, priority) not in seen:
                seen.add((service, priority))
                yield {"service": service, "priority": priority}
        at = end  # No other packet fields are examined.


def _frame(soft):
    matrix = soft.reshape(_ROWS, _COLUMNS)
    evidence = matrix[:, :2].sum(axis=1) * _MARKER
    sign = np.where(np.convolve(evidence, np.ones(7), "same") >= 0, 1, -1)
    data = (matrix[:, 2:] * sign[:, None])[_ROW_ORDER].T.ravel()
    octets = _viterbi(-data) ^ _whitening()
    # The framing checks distinguish the two BPSK data polarities.
    if octets[0] == (0x7D ^ 255):
        octets ^= 255
    return octets.tobytes()


def read(iq, rate):
    """Yield timed, measured public fields from complete, checksum-verified frames."""
    if not 4800 <= rate <= 96000 or iq.ndim != 1:
        return
    step = _STEP_S * rate
    margin = _MARGIN_S * rate
    frame_samples = ceil(_FRAME_S * rate)
    for begin in range(0, len(iq) - frame_samples + 1, step):
        start = max(0, begin - margin)
        end = min(len(iq), begin + step + frame_samples + margin)
        acquired = _soft(iq[start:end], rate)
        if acquired is None:
            continue
        stamps, soft = acquired
        limit = 2 * ceil((end - start) / rate / _FRAME_S)
        for index in _starts(soft, limit):
            delay = start / rate + stamps[index]
            if not begin / rate <= delay < (begin + step) / rate:
                continue
            if row := _public(_frame(soft[index : index + _SYMBOLS])):
                yield (
                    delay,
                    None,
                    dict(
                        row,
                        type="inmarsat-c",
                        certainty="measured",
                        wire_check="Fletcher-16",
                        duration_s=_FRAME_S,
                    ),
                )
