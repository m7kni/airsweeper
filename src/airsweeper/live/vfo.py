"""Two independent receivers on one stream of normalised IQ.

The source owner passes each block once and drains the iterator before tuning
again. No radio, recording or output queue belongs to the bank.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
from scipy import fft, signal

from airsweeper.live import dsp

# 40 ms Hann windows, advanced by 20 ms. Adjacent windows add to unity.
_HOPS = 50
_BIN_HZ = _HOPS // 2
_PITCH = 700
WIDTHS = dsp.WIDTHS | {"cw": 500, "wfm": 200_000}


@dataclass(frozen=True, slots=True)
class Frame:
    """One 20 ms reading and signed 16-bit little-endian PCM, interleaved for WFM."""

    hz: int
    mode: str
    dbfs: float
    squelched: bool
    rate_hz: int
    pcm: bytes
    channels: int = 1


class _Receiver:
    def __init__(self, hz: int, mode: str, offset: int, threshold: float, width: int) -> None:
        self.width = width
        self.hz = hz
        self.mode = mode
        self.threshold = threshold
        low, high = _edges(mode, width)
        self.meter = np.arange(
            math.ceil((offset + low) / _BIN_HZ), math.ceil((offset + high) / _BIN_HZ)
        )
        # A whole turn per hop keeps successive inverse transforms in phase.
        centre = round(offset / _HOPS) * _HOPS
        residual = offset - centre
        middle = dsp.WFM_CHANNEL_HZ if mode == "wfm" else dsp.MIDDLE_HZ
        self.points = middle // _BIN_HZ
        bins = np.arange(-self.points // 2, self.points // 2)
        if mode == "wfm":
            relative = bins * _BIN_HZ - residual
            bins = bins[(-width // 2 <= relative) & (relative < width // 2)]
        elif mode == "cw":
            bins = bins[np.abs(bins * _BIN_HZ - residual) <= width // 2]
        self.indices = bins + centre // _BIN_HZ
        self.dest = bins % self.points
        self.tail = np.zeros(self.points // 2, np.complex64)
        if mode == "wfm":
            self.sound: dsp.Sound | dsp.BroadcastSound | None = dsp.BroadcastSound(len(self.tail))
        else:
            self.sound = dsp.Sound(middle, residual, mode, width) if mode in dsp.WIDTHS else None
        self.step = (_PITCH - residual) / dsp.MIDDLE_HZ
        self.phase = 0.0

    def read(self, spectrum: dsp.IQ, scale: float) -> Frame:
        power = float(np.sum(np.abs(spectrum[self.meter]) ** 2, dtype=np.float64)) / scale
        level = 10 * math.log10(max(1e-16, power))
        muted = level < self.threshold
        band = np.zeros(self.points, np.complex64)
        band[self.dest] = spectrum[self.indices]
        channel = fft.ifft(band) * np.float32(self.points / len(spectrum))
        first, last = np.split(channel, 2)
        iq = first + self.tail
        self.tail = last.copy()
        if self.sound is not None:
            pcm = self.sound.feed(iq)
        else:
            # Beat the keyed carrier against a local oscillator, without AGC
            # raising the background between dots to the level of the dots.
            phase = self.phase + self.step * np.arange(0, len(iq), 2)
            self.phase = (self.phase + self.step * len(iq)) % 1
            tone = (iq[::2] * np.exp(2j * np.pi * phase)).real
            pcm = (np.clip(tone, -1, 1) * 32_767).astype("<i2").tobytes()
        wide = self.mode == "wfm"
        return Frame(
            self.hz,
            self.mode,
            level,
            muted,
            dsp.WFM_SOUND_HZ if wide else dsp.SOUND_HZ,
            bytes(len(pcm)) if muted else pcm,
            2 if wide else 1,
        )


def _edges(mode: str, width: int) -> tuple[int, int]:
    if mode == "usb":
        return 0, width
    if mode == "lsb":
        return -width, 0
    return -width // 2, width // 2


class Bank:
    """A fixed RF passband with two tunable slots, numbered 0 and 1.

    Construct a new bank after a source gap or change of RF tuning. The bank
    keeps only one 40 ms IQ window (at most 400,000 complex samples), its
    taper and fixed receiver state. Audio trails the input by one 20 ms hop.
    Levels measure in-channel power relative to a unit complex carrier, not
    calibrated antenna power.
    """

    def __init__(self, centre_hz: int, rate_hz: int, usable_hz: int) -> None:
        if not 32_000 <= rate_hz <= 10_000_000 or rate_hz % _HOPS:
            raise ValueError("need 32 kHz to 10 MHz in whole 50 Hz steps")
        if not 0 < usable_hz <= rate_hz:
            raise ValueError("invalid usable bandwidth")
        self._centre = centre_hz
        self._half = usable_hz / 2
        self._hop = rate_hz // _HOPS
        self._window = signal.windows.hann(2 * self._hop, sym=False).astype(np.float32)
        self._scale = float(np.sum(self._window**2, dtype=np.float64)) * len(self._window)
        self._iq = np.zeros(2 * self._hop, np.complex64)
        self._filled = self._hop
        self._receivers: dict[int, _Receiver] = {}

    def tune(
        self,
        slot: int,
        hz: int,
        mode: str,
        *,
        squelch_dbfs: float = -160,
        width_hz: int | None = None,
    ) -> None:
        """Replace one receiver, preserving both on refusal and phase on a squelch change."""
        if slot not in (0, 1):
            raise ValueError("choose VFO 0 or 1")
        if not -160 <= squelch_dbfs <= 0:
            raise ValueError("squelch must be between -160 and 0 dBFS")
        if mode not in WIDTHS:
            raise ValueError("unknown VFO mode")
        width = WIDTHS[mode] if width_hz is None else width_hz
        if mode == "wfm" and width != WIDTHS[mode]:
            raise ValueError("WFM uses a fixed bandwidth")
        if mode != "wfm" and not 500 <= width <= (6000 if mode in ("usb", "lsb", "cw") else 20000):
            raise ValueError("invalid passband width")
        low, high = _edges(mode, width)
        offset = hz - self._centre
        if not -self._half <= offset + low < offset + high <= self._half:
            raise ValueError("channel outside usable band")
        current = self._receivers.get(slot)
        if current and (hz, mode, width) == (current.hz, current.mode, current.width):
            current.threshold = squelch_dbfs
        else:
            self._receivers[slot] = _Receiver(hz, mode, offset, squelch_dbfs, width)

    def remove(self, slot: int) -> None:
        """Stop one receiver without interrupting the other."""
        self._receivers.pop(slot, None)

    def feed(self, iq: dsp.IQ) -> Iterator[dict[int, Frame]]:
        """Yield synchronous frames keyed by slot, carrying partial hops across calls."""
        while len(iq):
            count = min(len(iq), len(self._iq) - self._filled)
            self._iq[self._filled : self._filled + count] = iq[:count]
            self._filled += count
            iq = iq[count:]
            if self._filled == len(self._iq):
                spectrum = fft.fft(self._iq * self._window, workers=1)
                self._iq[: self._hop] = self._iq[self._hop :]
                self._filled = self._hop
                yield {slot: rx.read(spectrum, self._scale) for slot, rx in self._receivers.items()}
