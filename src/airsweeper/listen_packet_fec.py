"""Private packet radio export requires both error correction and the inner AX.25 FCS."""

import numpy as np

from airsweeper.detectors import hdlc, packet
from airsweeper.listen_packet import blocks, check_totals, distinct

NAME = "packet-fec"
VERSION = 3
MODES = ("il2p", "fx25")
# IL2P's variable length and four-level parser expose only successful frames.
COUNTED_MODES = frozenset({"fx25"})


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


def read_counted(iq, rate, mode):
    """One FX.25 verdict per word: RS yields at least one checked AX.25 frame."""
    if mode not in COUNTED_MODES:
        raise ValueError("expected fx25")
    hits = []
    attempts = []
    for left, start, hz in blocks(iq, rate):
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
    if mode not in MODES:
        raise ValueError("expected il2p or fx25")
    if mode in COUNTED_MODES:
        rows, _ = read_counted(iq, rate, mode)
        yield from rows
        return
    hits = []
    for left, start, hz in blocks(iq, rate):
        if mode == "il2p":
            for when, raw in packet.four_level_frames(hz, rate):
                sample = left + round(when * rate)
                if start <= sample < start + 4 * rate:
                    hits.append((sample, 9600, raw))
        for bits, speed, direct in _paths(hz, rate):
            for kind, at, raw in packet.frames(bits, direct):
                if kind != mode:
                    continue
                sample = left + round(at * rate / speed)
                if start <= sample < start + 4 * rate:
                    hits.append((sample, speed, raw))
    for delay, decoded in distinct(hits, rate):
        yield delay, "RS and AX.25 FCS", decoded
