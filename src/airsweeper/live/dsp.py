"""Spectrum and sound from a stream of samples, a block at a time."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

from airsweeper.sigmf import DTYPES, FULL_SCALE

type IQ = NDArray[np.complex64]

# Width in Hz. Broadcast FM is left out on purpose. The widths follow listen/analogue.py, which works on whole files.
WIDTHS = {"am": 10_000, "nfm": 12_500, "usb": 3_000, "lsb": 3_000}
BINS = 2048
_FFT_BATCH = 32
_WINDOW = np.hanning(BINS + 2)[1:-1].astype(np.float32)  # no zero-weight samples at the joins
_WINDOW_POWER = _WINDOW.sum(dtype=np.float64) ** 2
MIDDLE_HZ = 32_000  # rate at which a channel is demodulated, about
SOUND_HZ = 16_000
DEEMPHASIS_S = 300e-6


def samples(data: bytes, format_: str, full_scale: float = 0.0) -> IQ:
    raw = np.frombuffer(data, DTYPES[format_]).astype(np.float32)
    if format_ == "cu8":
        raw -= 127.5
    raw /= full_scale or FULL_SCALE[format_]
    return raw.view(np.complex64)


def spectrum(iq: IQ) -> list[int]:
    """Peak-hold power in dB below full scale, lowest frequency first. Needs BINS samples."""
    peak, _ = spectrum_levels(iq)
    return peak


def spectrum_levels(iq: IQ) -> tuple[list[int], list[int]]:
    """Return peak and mean FFT power in dBFS, lowest frequency first. Needs BINS samples."""
    if len(iq) < BINS:
        raise ValueError("spectrum needs at least one FFT block")
    peak = np.zeros(BINS, dtype=np.float32)
    total = np.zeros(BINS, dtype=np.float64)
    frames = 0
    stride = BINS * _FFT_BATCH
    for start in range(0, len(iq), stride):
        block = iq[start : start + stride]
        if tail := len(block) % BINS:
            # Centre the last samples under the taper instead of dropping them or repeating earlier samples.
            left = (BINS - tail) // 2
            block = np.concatenate(
                (block[:-tail], np.pad(block[-tail:], (left, BINS - tail - left)))
            )
        power = np.abs(fft.fft(block.reshape(-1, BINS) * _WINDOW, overwrite_x=True, workers=1))
        np.square(power, out=power)
        np.maximum(peak, power.max(axis=0), out=peak)
        total += power.sum(axis=0, dtype=np.float64)
        frames += len(power)
    return _db(peak), _db(total / frames)


def _db(power: NDArray[np.floating]) -> list[int]:
    shifted = np.fft.fftshift(power) / _WINDOW_POWER
    return np.rint(10 * np.log10(shifted + 1e-16)).astype(int).tolist()


class Sound:
    """Turns one channel into 16-bit mono sound. State is carried, so blocks join without a click."""

    def __init__(self, rate_hz: int, offset_hz: float, mode: str) -> None:
        self._mode = mode
        self._down = max(1, round(rate_hz / MIDDLE_HZ))
        middle = rate_hz / self._down
        self._half = max(1, round(middle / SOUND_HZ))
        self.rate_hz = round(middle / self._half)
        # The channel is moved to zero by the filter itself, which needs no oscillator at the full rate.
        taps = (
            signal.firwin(8 * self._down + 1, 0.5 * middle, fs=rate_hz)
            if self._down > 1
            else np.ones(1)
        )
        turn = 2j * np.pi * offset_hz / rate_hz
        self._taps = (taps * np.exp(turn * np.arange(len(taps)))).astype(np.complex64)
        self._turn = turn * self._down
        self._place = 0
        self._past = np.zeros(len(self._taps) - 1, np.complex64)
        self._waiting = np.zeros(0, np.complex64)
        self._sign = {"usb": 1, "lsb": -1}.get(mode, 0)
        self._shift = -2j * np.pi * self._sign * 1600 / middle
        cut = 1450 if self._sign else WIDTHS[mode] / 2
        self._channel = signal.butter(7, cut, fs=middle, output="sos")
        self._channel_state = np.zeros((len(self._channel), 2), np.complex128)
        self._tone = signal.butter(4, 3400, fs=middle, output="sos")
        if mode == "nfm":
            step = float(np.exp(-1 / (middle * DEEMPHASIS_S)))
            self._tone = np.vstack([self._tone, [1 - step, 0, 0, 1, -step, 0]])
        # removes the carrier of AM, and the tuning error of FM
        self._tone = np.vstack([self._tone, signal.butter(1, 100, "high", fs=middle, output="sos")])
        self._tone_state = np.zeros((len(self._tone), 2))
        self._last = np.complex128(1)
        self._gain_hz = middle / (2 * np.pi * 5_000)
        self._level = 0.0

    def feed(self, iq: IQ) -> bytes:
        iq = np.concatenate((self._waiting, iq))
        block = self._down * self._half
        whole = len(iq) // block * block
        self._waiting = iq[whole:].copy()
        if not whole:
            return b""
        joined = np.concatenate((self._past, iq[:whole]))
        first = len(self._past) // self._down
        count = whole // self._down
        x = signal.upfirdn(self._taps, joined, down=self._down)[first : first + count]
        self._past = joined[len(joined) - len(self._past) :].copy()
        at = np.arange(self._place, self._place + count)
        self._place += count
        x = x * np.exp(-self._turn * at + self._shift * at)
        x, self._channel_state = signal.sosfilt(self._channel, x, zi=self._channel_state)
        if self._mode == "nfm":
            before = np.concatenate(([self._last], x[:-1]))
            self._last = x[-1]
            sound = np.angle(x * before.conj()) * self._gain_hz
        elif self._sign:
            sound = (x * np.exp(-self._shift * at)).real
        else:
            sound = np.abs(x)
        sound, self._tone_state = signal.sosfilt(self._tone, sound, zi=self._tone_state)
        if self._mode != "nfm":  # the strength of the signal must not set how loud it is
            now = float(np.sqrt(np.mean(sound**2)))
            self._level = max(now, 0.8 * self._level) or 1e-9
            sound = sound * (0.15 / self._level)
        out = np.clip(sound[:: self._half], -1, 1) * 32_767
        return out.astype("<i2").tobytes()
