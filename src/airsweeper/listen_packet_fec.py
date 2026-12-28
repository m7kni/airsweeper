"""Private packet radio export requires both error correction and the inner AX.25 FCS."""

import numpy as np

from airsweeper.detectors import hdlc, packet
from airsweeper.listen_packet import blocks, check_totals, distinct

NAME = "packet-fec"
VERSION = 3
MODES = ("il2p", "fx25")
COUNTED_MODES = frozenset(MODES)


def _paths(hz, rate):
    if hz.size >= rate * 0.06:
        for bits, speed in packet._audio(hz, rate):
            yield bits, speed, False
    for speed in (4800, 9600, 1200, 2400):
        step = rate / speed
        if step < 2 or hz.size < 144 * step:
            continue
        values = hdlc.direct(hz, step)
        for bits in hdlc.slices(values, [(0, hz.size)], step):
            yield bits, speed, True
        if speed == 1200:
            for bits in hdlc.afsk(hz, rate, speed, [(0, hz.size)]):
                yield bits, speed, False


def _fx_words(bits, direct):
    """Complete codewords following an exact FX.25 revision 01.06 tag."""
    levels = hdlc.Packet9600.unscramble(bits) if direct else bits
    line = 1 - (levels[:-1] ^ levels[1:])
    stream = line.tobytes()
    for mark, size, parity in packet.FX_MARKS:
        for pos in packet._starts(stream, mark):
            end = pos + 8 * (size + parity)
            if end <= line.size:
                word = np.packbits(line[pos:end], bitorder="little").tobytes()
                yield pos + 1, word, size, parity


def _il_trailers(data):
    """TARPN IL2P draft 0.6 and baseline layouts that reach the trailer check.

    packet.il2p_frame hides failed checks. Use the same header, shortened RS
    blocks and address validation, but stop before testing the four octets.
    """
    if len(data) < 19:
        return
    header = packet.IL.correct(data[:15], 2)
    if header is None:
        return
    head = packet._descramble(header[:13])
    size = packet._field(head[2:12], 7)
    if not head[1] & 128 and (size < 15 or any(v & 127 for v in head[:12]) or head[12]):
        return
    for limit in (239, 247):
        if limit == 247 and (head[0] & 128 or not size):
            break
        blocks = (size + limit - 1) // limit
        small, extra = divmod(size, max(1, blocks))
        checks = 16 if limit == 239 else 2 + 2 * sum(small > v for v in (61, 123, 185))
        if len(data) < 15 + size + blocks * checks + 4:
            continue
        pos = 15
        body = bytearray()
        for i in range(blocks):
            end = pos + small + int(i < extra) + checks
            block = packet.IL.correct(data[pos:end], checks)
            if block is None:
                break
            body.extend(packet._descramble(block[:-checks]))
            pos = end
        else:
            raw = packet._expand(head, bytes(body))
            if hdlc.parse_ax25(raw) is not None:
                yield raw, data[pos : pos + 4]


def _four_level_words(hz, rate):
    """MMDVM-TNC mode 2, as in packet.four_level_frames, before FCS rejection."""
    step = rate / 4800
    if step < 2 or hz.size < 92 * step:
        return
    template = np.array([3, 3, -3, 3, 3, 3, 3, -3, -3, 3, -3, -3, 3, -3, -3, -3], float)
    filtered = hdlc.direct(hz, step)
    for phase in range(hdlc.TIMINGS):
        at = np.arange(phase * step / hdlc.TIMINGS, hz.size - 1, step).round().astype(int)
        levels = filtered[at].astype(float)
        projection = np.correlate(levels, template, "valid")
        total = np.cumsum(np.r_[0.0, levels])
        energy = np.cumsum(np.r_[0.0, levels**2])
        variation = energy[16:] - energy[:-16] - (total[16:] - total[:-16]) ** 2 / 16
        for i in np.flatnonzero(
            (abs(projection) > 144 * 160) & (projection**2 > 144 * 0.81 * variation)
        ):
            gain = projection[i] / 144
            dibits = (levels[i + 16 : i + 16 + 4488] - levels[i : i + 16].mean()) / gain
            data = np.packbits(
                np.column_stack((dibits < 0, abs(dibits) > 2))[: len(dibits) // 4 * 4]
            ).tobytes()
            yield round((i + 16) / 4800 * rate), 9600, data


def _il_words(hz, rate):
    yield from _four_level_words(hz, rate)
    for bits, speed, _ in _paths(hz, rate):
        stream = bits.tobytes()
        for mark, flip in packet.IL_MARKS:
            for pos, _ in packet._near_sync(stream, mark):
                length = min(1122, (bits.size - pos) // 8)
                data = np.packbits(bits[pos : pos + 8 * length] ^ flip).tobytes()
                yield round(pos * rate / speed), speed, data


def read_counted(iq, rate, mode):
    """One verdict per opening, not per phase, polarity or candidate layout.

    IL2P counts the end-to-end check only when RS reconstructs a parseable
    AX.25 frame and all four trailer octets are available. Neither sync nor
    header or body correction attempts count. FX.25 counts complete tagged
    words, passing when RS yields at least one checked AX.25 frame.
    """
    if mode not in COUNTED_MODES:
        raise ValueError("expected il2p or fx25")
    hits = []
    attempts = []
    for left, start, hz in blocks(iq, rate):
        if mode == "il2p":
            # The phase of FFT round-off in a silent interval can set the
            # slicer above both tones of an isolated burst. Ignore phase
            # below -100 dB relative to this block, not an absolute level.
            amplitude = np.abs(iq[left : left + hz.size])
            hz[amplitude < amplitude.max() * 1e-5] = 0
            for offset, speed, data in _il_words(hz, rate):
                sample = left + offset
                if not start <= sample < start + 4 * rate:
                    continue
                for raw, trailer in _il_trailers(data):
                    ok = packet._trailer(raw, trailer)
                    attempts.append((sample, speed, ok))
                    if ok:
                        hits.append((sample, speed, raw))
                        break
            continue
        for bits, speed, direct in _paths(hz, rate):
            for at, word, size, parity in _fx_words(bits, direct):
                sample = left + round(at * rate / speed)
                if start <= sample < start + 4 * rate:
                    frames = list(packet.fx25_frames(word, size, parity))
                    attempts.append((sample, speed, bool(frames)))
                    hits.extend((sample, speed, raw) for raw in frames)
    rows = [(delay, "RS and AX.25 FCS", item) for delay, item in distinct(hits, rate)]
    return rows, check_totals(attempts, rate)


def read(iq, rate, mode):
    rows, _ = read_counted(iq, rate, mode)
    yield from rows
