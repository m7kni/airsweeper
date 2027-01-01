"""Clear MDC1200 and single-block FleetSync signalling on narrow FM.

These proprietary formats have no open standard here. Framing references:
SDRTrunk SyncPattern, CRCFleetsync and Fleetsync2Message; trunk-recorder's
MDC and FleetSync decoder descriptions. Both use 1200 and 1800 Hz at 1200 Bd.
Only return complete, checked frames. Do not repair errors or infer payloads.
"""

import numpy as np
from scipy import signal

from airsweeper.detectors.aviation import _reflected_crc
from airsweeper.detectors.trunking import _mpt_passes

AUDIO = 12000
_SPS = AUDIO // 1200
_MDC = np.unpackbits(np.frombuffer(bytes.fromhex("07 09 2a 44 6f"), np.uint8))
# A 1200 Hz symbol holds the previous bit, 1800 Hz changes it. The first
# symbol depends on the last preamble bit, so look for 39 known transitions.
_HOLD = (_MDC[1:] == _MDC[:-1]).astype(np.uint8).tobytes()
_FLEET = np.unpackbits(np.frombuffer(bytes.fromhex("aa aa 23 eb"), np.uint8)).tobytes()


_MDC_DOUBLE = {0x35, 0x55}


def _mdc_block(bits):
    # Undo the 7 by 16 interleaver. The 56 systematic bits precede their
    # convolutional checks, even on the second block of a double packet.
    bits = bits.reshape(7, 16).T.ravel()
    info = bits[:56]
    padded = np.pad(info, (6, 0))
    if not np.array_equal(bits[56:], info ^ padded[4:-2] ^ padded[1:-5] ^ padded[:-6]):
        return None
    data = np.packbits(info, bitorder="little").tobytes()
    if _reflected_crc(data[:4], 0) ^ 65535 != int.from_bytes(data[4:6], "little"):
        return None
    return data


def _mdc(symbols):
    # The sync word ends in one. Differential coding runs across both
    # blocks, so do not restart from one at the second block.
    bits = 1 ^ np.bitwise_xor.accumulate(1 - symbols[:224])
    data = _mdc_block(bits[:112])
    if data is None:
        return None
    count = 112
    extra = b""
    if data[0] in _MDC_DOUBLE:
        if len(bits) < 224 or (extra := _mdc_block(bits[112:224])) is None:
            return None
        count = 224
    return count, {
        "type": "unit signalling",
        "frame_hex": (data + extra).hex(),
        "frame_bits": 8 * (len(data) + len(extra)),
        "opcode": data[0],
        "argument": data[1],
        "unit": int.from_bytes(data[2:4]),
    }


def _fleet(symbols):
    raw = np.packbits(symbols[:64]).tobytes()
    # The same 48-bit information field, CRC-15 and even parity as MPT.
    if not _mpt_passes(int.from_bytes(raw)) or raw[1] & 1:
        return None
    pair = int.from_bytes(raw[3:6])
    return 64, {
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
    audio = signal.resample_poly(np.angle(iq[1:] * iq[:-1].conj()), AUDIO, rate)
    audio -= audio.mean()
    clock = 2j * np.pi * np.arange(_SPS) / AUDIO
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
                if frame := parse(stream[begin:]):
                    size, fields = frame
                    start = pos * _SPS + phase
                    span = slice(start, start + (len(sync) + size) * _SPS, _SPS)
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
