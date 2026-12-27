"""Partial DMR and FLEX evidence. No page, control block or identity is recovered.

DMR follows ETSI TS 102 361-1 sections 9.1.1, 9.1.3 and 9.3.6. FLEX follows
ITU-R M.584-2 annex 2 and the sync patterns in detectors.paging.
"""

from __future__ import annotations

import numpy as np

from airsweeper import listen_dmr
from airsweeper.channel import Channel
from airsweeper.detectors import fourfsk, paging
from airsweeper.model import Candidate, Span

# Only the base data polarity. The inverse pattern also means base voice.
_BASE = listen_dmr._symbols(listen_dmr.SYNCS["base station data"]) * 648


def _dmr(iq, rate):
    # One 5 ms piece has room for exactly 24 symbols. The packet reader
    # needs both halves of a slot. Here even the first symbol can be at
    # the edge, and every one of the 24 outer levels must agree.
    fm = listen_dmr._discriminator(iq, rate)
    sps = listen_dmr.SPS
    windows = np.lib.stride_tricks.sliding_window_view(fm, 23 * sps + 1)[:, ::sps]
    residual = windows - _BASE
    offsets = residual.mean(axis=1)
    residual -= offsets[:, None]
    errors = np.mean(residual**2, axis=1)
    j = int(errors.argmin())
    offset = offsets[j]
    if abs(offset) > 1500 or errors[j] > 350**2 or abs(residual[j]).max() > 648:
        return None
    result = {
        "protocol": "dmr",
        "certainty": "likely",
        "reason": "Base data sync only at normal polarity. No proof of control traffic.",
        "symbols": 24,
        "symbol_rate": 4800,
        "offset_hz": round(float(offset)),
    }
    if j < 5 * sps or j + 28 * sps >= len(fm):
        return result
    # Five dibits on each side carry the slot type. No repair on a fragment.
    levels = fm[j + np.r_[-5:0, 24:29] * sps] - offset
    # A slot code made of zeros passes Golay. Silence or the filter tail
    # around an isolated sync cannot supply the ten surrounding symbols.
    if np.any(abs(abs(levels) - np.where(abs(levels) > 1296, 1944, 648)) >= 600):
        return result
    code = 0
    for level in levels:
        code = code * 4 + int(level < 0) * 2 + int(abs(level) > 1296)
    word, distance = fourfsk.golay_20_8().nearest(code)
    if not distance:
        kind = word & 15
        result["slot_type"] = kind
        result["reason"] = (
            "Base data sync and control slot type. No passing control CRC."
            if kind == 3
            else "Base data sync and exact slot type. Payload unverified."
        )
    return result


def _flex(iq, rate, width, noise):
    span = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, -width // 2, width // 2, 0, 0, 0, 1, span)
    piece = Channel(candidate, rate, iq, span, noise)
    frequency = paging._Frequency(piece)
    reader = paging.Flex()
    symbol = rate / reader.BAUD
    for hit in frequency.search(reader.MARKER, reader.BAUD, 0.90):
        start = hit.at - 16 * symbol
        if not frequency.holds(start, 112, reader.BAUD):
            continue
        mode = reader._mode(frequency, hit, start)
        if mode is None or not reader._information(frequency, hit, start + 80 * symbol):
            continue
        # The paging correlator centres itself on the signal. Check its
        # absolute tones too, so a readable neighbour cannot name this cut.
        centres = np.rint(start + np.arange(64) * symbol).astype(int)
        half = int(0.3 * symbol)
        indices = centres[:, None] + np.arange(-half, half + 1)
        if indices.min() < 0 or indices.max() >= len(piece.phase_step_hz):
            continue
        tones = piece.phase_step_hz[indices].mean(axis=1)
        low, high = np.percentile(tones, [25, 75])
        if abs(low + high) > 3000 or not 7600 <= high - low <= 11600:
            continue
        baud, levels = reader.MODES[mode]
        return {
            "protocol": "flex",
            "certainty": "likely",
            "reason": "Sync, mode and frame information agree. No checked page.",
            "symbol_rate": baud,
            "levels": levels,
        }
    return None


def read(channel: Channel, first: int, stop: int, decoder: str) -> dict | None:
    """Measure one contiguous energy group without borrowing adjacent symbols."""
    width = channel.candidate.width_hz
    if not 8000 <= width <= 18000 or decoder not in {"observe", "packet-dmr", "packet-flex"}:
        return None
    rate = channel.rate_hz
    iq = channel.iq[first:stop]
    seconds = len(iq) / rate
    if decoder != "packet-flex" and 0.005 <= seconds <= 0.04 and (found := _dmr(iq, rate)):
        return found
    if decoder != "packet-dmr" and 0.070 <= seconds <= paging.Flex.FRAME_S:
        return _flex(iq, rate, width, channel.noise_power)
    if seconds <= 0.015:
        return {"reason": "Too short for a complete slot or page. No conclusive sync."}
    return None
