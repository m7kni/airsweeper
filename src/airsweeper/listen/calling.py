"""Clear single-block MDC1200 and FleetSync signalling on narrow FM.

These proprietary formats have no open standard here. Framing references:
SDRTrunk SyncPattern, CRCFleetsync and Fleetsync2Message; trunk-recorder's
MDC and FleetSync decoder descriptions. Both use 1200 and 1800 Hz at 1200 Bd.
Only return a complete, checked word. Do not repair errors or infer extensions.
"""

from datetime import timedelta

import numpy as np
from scipy import signal

from airsweeper.detectors.aviation import _reflected_crc
from airsweeper.detectors.trunking import _mpt_passes
from airsweeper.listen.bank import RATE

_AUDIO = 12000
_SPS = _AUDIO // 1200
_MDC = np.unpackbits(np.frombuffer(bytes.fromhex("07 09 2a 44 6f"), np.uint8))
# A 1200 Hz symbol holds the previous bit, 1800 Hz changes it. The first
# symbol depends on the last preamble bit, so look for 39 known transitions.
_HOLD = (_MDC[1:] == _MDC[:-1]).astype(np.uint8).tobytes()
_FLEET = np.unpackbits(np.frombuffer(bytes.fromhex("aa aa 23 eb"), np.uint8)).tobytes()


def _mdc(symbols):
    # The sync word ends in a one. Undo differential coding and the 7 by 16
    # interleaver. The 56 systematic bits precede their convolutional checks.
    bits = (1 ^ np.bitwise_xor.accumulate(1 - symbols)).reshape(7, 16).T.ravel()
    info = bits[:56]
    padded = np.pad(info, (6, 0))
    if not np.array_equal(bits[56:], info ^ padded[4:-2] ^ padded[1:-5] ^ padded[:-6]):
        return None
    data = np.packbits(info, bitorder="little").tobytes()
    if _reflected_crc(data[:4], 0) ^ 65535 != int.from_bytes(data[4:6], "little"):
        return None
    if data[0] in (0x35, 0x55):  # first half of a double packet
        return None
    unit = int.from_bytes(data[2:4])
    return {
        "type": "unit signalling",
        "frame_hex": data.hex(),
        "frame_bits": 56,
        "opcode": data[0],
        "argument": data[1],
        "unit": unit,
    }


def _fleet(symbols):
    raw = np.packbits(symbols).tobytes()
    # The same 48-bit information field, CRC-15 and even parity as MPT.
    if not _mpt_passes(int.from_bytes(raw)) or raw[1] & 1:
        return None
    pair = int.from_bytes(raw[3:6])
    return {
        "type": "fleet signalling",
        "frame_hex": raw.hex(),
        "frame_bits": 64,
        "flags": int.from_bytes(raw[:2]),
        "fleet": raw[2] + 99 if raw[2] else None,
        "source": (pair >> 12) + 999 if pair >> 12 else None,
        "destination": (pair & 4095) + 999 if pair & 4095 else None,
    }


def bursts(iq, rate):
    """Checked rows with start samples on the 12 kHz discriminator clock."""
    if len(iq) < rate * 96 // 1200:
        return
    # Correlate the two tones over one symbol on each possible sampling phase.
    # Work on the discriminator, so a constant tuning error becomes DC.
    audio = signal.resample_poly(np.angle(iq[1:] * iq[:-1].conj()), _AUDIO, rate)
    audio -= audio.mean()
    clock = 2j * np.pi * np.arange(_SPS) / _AUDIO
    mark, space = (abs(np.convolve(audio, np.exp(clock * hz), "valid")) for hz in (1200, 1800))
    decisions = (mark > space).astype(np.uint8)
    hits = []
    for phase in range(_SPS):
        stream = decisions[phase::_SPS]
        raw = stream.tobytes()
        for sync, length, mode, check, parse in (
            (_HOLD, 112, "mdc1200", "CRC16 and convolutional parity", _mdc),
            (_FLEET, 64, "fleetsync", "CRC15 and even parity", _fleet),
        ):
            pos = raw.find(sync)
            while pos >= 0 and pos + len(sync) + length <= len(raw):
                begin = pos + len(sync)
                if fields := parse(stream[begin : begin + length]):
                    start = pos * _SPS + phase
                    span = slice(start, start + (len(sync) + length) * _SPS, _SPS)
                    score = float(np.mean(abs(mark[span] - space[span])))
                    hits.append(
                        (start - (_SPS if mode == "mdc1200" else 0), score, mode, check, fields)
                    )
                pos = raw.find(sync, pos + 1)
    hits.sort(key=lambda hit: hit[0])
    while hits:
        edge = hits[0][0] + _SPS
        yield max((hit for hit in hits if hit[0] < edge), key=lambda hit: hit[1])
        hits = [hit for hit in hits if hit[0] >= edge]


def messages(iq, cut, hz):
    """Private checked messages on the original clock, once across chunk boundaries."""
    step = 4 * RATE
    guard = RATE // 4
    for first in range(0, len(iq), step):
        base = max(first - guard, 0)
        data = iq[base : first + step + guard]
        for at, _, mode, check, fields in bursts(data, RATE):
            sample = max(0, base + at * (RATE // _AUDIO))
            if first <= sample < first + step:
                yield {
                    "mode": mode,
                    "decoder": "fm-calling",
                    "decoder_version": 1,
                    "utc": (cut.start + timedelta(seconds=sample / RATE)).isoformat(),
                    "frequency_hz": hz,
                    "sample_offset": cut.first + round(sample * cut.rate / RATE),
                    "passed": True,
                    "check": check,
                    "decoded": fields,
                }
