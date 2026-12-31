"""Spectrum and sound from a stream of samples, a block at a time."""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

from airsweeper.sigmf import DTYPES, FULL_SCALE

type IQ = NDArray[np.complex64]

# Narrow channel widths in Hz, following listen/analogue.py, which works on whole files.
WIDTHS = {"am": 10_000, "nfm": 12_500, "usb": 3_000, "lsb": 3_000}
BINS = 2048
_FFT_BATCH = 32
_WINDOW = np.hanning(BINS + 2)[1:-1].astype(np.float32)  # no zero-weight samples at the joins
_WINDOW_POWER = _WINDOW.sum(dtype=np.float64) ** 2
MIDDLE_HZ = 32_000  # rate at which a channel is demodulated, about
SOUND_HZ = 16_000
WFM_CHANNEL_HZ = 240_000
WFM_SOUND_HZ = 48_000
DEEMPHASIS_S = 300e-6
_IQ_DC_HZ = 10
_AGC_RMS = 0.15
_AGC_MAX_GAIN = 10.0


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
    return next(Spectrum(len(iq)).feed(iq))


class Spectrum:
    """Count complete sample intervals, not wall time or receiver reads.

    Keep a single batch of FFT input plus running peak and power totals.
    A partial FFT at an interval boundary belongs only to that interval.
    """

    def __init__(self, samples_per_row: int) -> None:
        self._size = max(BINS, samples_per_row)
        self._batch = np.empty(BINS * _FFT_BATCH, dtype=np.complex64)
        self._peak = np.zeros(BINS, dtype=np.float32)
        self._total = np.zeros(BINS, dtype=np.float64)
        self.reset()

    def reset(self) -> None:
        self._left = self._size
        self._used = self._frames = 0
        self._peak.fill(0)
        self._total.fill(0)

    def feed(self, iq: IQ) -> Iterator[tuple[list[int], list[int]]]:
        while len(iq):
            take = min(len(iq), self._left, len(self._batch) - self._used)
            self._batch[self._used : self._used + take] = iq[:take]
            self._used += take
            self._left -= take
            iq = iq[take:]
            if not self._left:
                yield self.finish()
            elif self._used == len(self._batch):
                self._add()

    def _add(self) -> None:
        block = self._batch[: self._used]
        if tail := len(block) % BINS:
            # Centre the last samples under the taper, without repeating earlier samples.
            left = (BINS - tail) // 2
            block = np.concatenate(
                (block[:-tail], np.pad(block[-tail:], (left, BINS - tail - left)))
            )
        power = np.abs(fft.fft(block.reshape(-1, BINS) * _WINDOW, overwrite_x=True, workers=1))
        np.square(power, out=power)
        np.maximum(self._peak, power.max(axis=0), out=self._peak)
        self._total += power.sum(axis=0, dtype=np.float64)
        self._frames += len(power)
        self._used = 0

    @property
    def pending(self) -> bool:
        return self._left < self._size

    def finish(self) -> tuple[list[int], list[int]]:
        """Emit a complete interval or the remaining samples at end of input."""
        if self._used:
            self._add()
        if not self._frames:
            raise ValueError("no samples for spectrum")
        result = _db(self._peak), _db(self._total / self._frames)
        self.reset()
        return result


def _db(power: NDArray[np.floating]) -> list[int]:
    shifted = np.fft.fftshift(power) / _WINDOW_POWER
    return np.rint(10 * np.log10(shifted + 1e-16)).astype(int).tolist()


class _Average:
    """An exponential average whose time constant is independent of feed boundaries."""

    def __init__(self, rate_hz: float, seconds: float, initial: float = 0.0) -> None:
        step = float(-np.expm1(-1 / (rate_hz * seconds)))
        self._b = [step]
        self._a = [1.0, step - 1]
        self._state = np.array([initial * (1 - step)])

    def feed(self, values: NDArray[np.float64]) -> NDArray[np.float64]:
        average, self._state = signal.lfilter(self._b, self._a, values, zi=self._state)
        return average


class Sound:
    """Turns one channel into 16-bit mono sound. State is carried, so blocks join without a click.

    Carrier squelch opens above the channel IQ level in dBFS. NFM noise squelch opens below the
    discriminator's level above 4 kHz in dBFS, before de-emphasis. If set together, both must open.
    With no calibration, IQ DC is blocked where it can be separated from the wanted signal. A
    known `iq_dc` in normalised input units can also be removed from an AM or NFM carrier at centre.
    """

    def __init__(
        self,
        rate_hz: int,
        offset_hz: float,
        mode: str,
        width_hz: int | None = None,
        *,
        carrier_squelch_dbfs: float | None = None,
        noise_squelch_dbfs: float | None = None,
        ctcss_filter: bool = False,
        nfm_deviation_hz: float = 5_000,
        iq_dc: complex | None = None,
    ) -> None:
        if not np.isfinite(nfm_deviation_hz) or nfm_deviation_hz <= 0:
            raise ValueError("NFM deviation must be positive and finite")
        if noise_squelch_dbfs is not None and mode != "nfm":
            raise ValueError("noise squelch needs NFM")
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
        width = width_hz or WIDTHS[mode]
        self._iq_dc = np.complex64(iq_dc) if iq_dc is not None else None
        self._dc_block = None
        # Before mixing, the hardware spike is still at zero even after the first decimation.
        # Do not blindly notch a wanted AM or FM carrier at (or very close to) hardware DC.
        beside_dc = abs(offset_hz) >= 5 * _IQ_DC_HZ
        if iq_dc is None and abs(offset_hz) <= width / 2 and (self._sign or beside_dc):
            self._dc_block = signal.butter(1, _IQ_DC_HZ, "high", fs=middle, output="sos")
        self._dc_state = np.zeros((1, 2), dtype=np.complex128)
        self._shift = -2j * np.pi * self._sign * (width / 2 + 100) / middle
        cut = width / 2 - (50 if self._sign else 0)
        self._channel = signal.butter(7, cut, fs=middle, output="sos")
        self._channel_state = np.zeros((len(self._channel), 2), np.complex128)
        self._tone = signal.butter(4, 3400, fs=middle, output="sos")
        if mode == "nfm":
            step = float(np.exp(-1 / (middle * DEEMPHASIS_S)))
            self._tone = np.vstack([self._tone, [1 - step, 0, 0, 1, -step, 0]])
        # Remove the carrier of AM and the tuning error of FM. Use a steeper filter for CTCSS.
        order, cut = (6, 300) if ctcss_filter else (1, 100)
        self._tone = np.vstack(
            [self._tone, signal.butter(order, cut, "high", fs=middle, output="sos")]
        )
        self._tone_state = np.zeros((len(self._tone), 2))
        self._last = np.complex128(1)
        self._gain_hz = middle / (2 * np.pi * nfm_deviation_hz)
        self._agc = _Average(middle, 0.1, initial=_AGC_RMS**2) if mode != "nfm" else None
        self._carrier = None
        if carrier_squelch_dbfs is not None:
            self._carrier = (_Average(middle, 0.02), 10 ** (carrier_squelch_dbfs / 10))
        self._noise = None
        self._noise_state = np.zeros((2, 2))
        if noise_squelch_dbfs is not None:
            limit = 10 ** (noise_squelch_dbfs / 10)
            band = signal.butter(4, 4000, "high", fs=middle, output="sos")
            self._noise = (band, _Average(middle, 0.02, initial=2 * limit), limit)
        self._gate = _Average(middle, 0.003) if self._carrier or self._noise else None

    def _squelch(
        self, x: NDArray[np.complex128], sound: NDArray[np.float64]
    ) -> NDArray[np.float64]:
        opened = np.ones(len(sound), dtype=bool)
        if self._carrier is not None:
            average, limit = self._carrier
            opened &= average.feed(np.abs(x) ** 2) >= limit
        if self._noise is not None:
            band, average, limit = self._noise
            noise, self._noise_state = signal.sosfilt(band, sound, zi=self._noise_state)
            opened &= average.feed(noise**2) < limit
        assert self._gate is not None
        return self._gate.feed(opened.astype(np.float64))

    def feed(self, iq: IQ) -> bytes:
        iq = np.concatenate((self._waiting, iq))
        block = self._down * self._half
        whole = len(iq) // block * block
        self._waiting = iq[whole:].copy()
        if not whole:
            return b""
        incoming = iq[:whole]
        if self._iq_dc is not None:
            incoming = incoming - self._iq_dc
        joined = np.concatenate((self._past, incoming))
        first = len(self._past) // self._down
        count = whole // self._down
        x = signal.upfirdn(self._taps, joined, down=self._down)[first : first + count]
        self._past = joined[len(joined) - len(self._past) :].copy()
        if self._dc_block is not None:
            x, self._dc_state = signal.sosfilt(self._dc_block, x, zi=self._dc_state)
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
        gate = self._squelch(x, sound) if self._gate is not None else None
        sound, self._tone_state = signal.sosfilt(self._tone, sound, zi=self._tone_state)
        if self._agc is not None:
            rms = np.sqrt(self._agc.feed(sound**2))
            sound *= _AGC_RMS / np.maximum(rms, _AGC_RMS / _AGC_MAX_GAIN)
        if gate is not None:
            sound *= gate
        out = np.clip(sound[:: self._half], -1, 1) * 32_767
        return out.astype("<i2").tobytes()


class BroadcastSound:
    """Demodulate a channel into 48 kHz interleaved left/right PCM on the VFO hop clock."""

    def __init__(self, hop: int) -> None:
        self._last: np.complex64 | None = None
        phase = 2j * np.pi * 19_000 * np.arange(hop) / WFM_CHANNEL_HZ
        # VFO hops contain exactly 380 pilot cycles. Keep only one hop's oscillators.
        self._pilot_mix = np.exp(-phase)
        self._difference_mix = np.exp(2 * phase)
        self._pilot_filter = signal.butter(2, 100, fs=WFM_CHANNEL_HZ, output="sos")
        self._pilot_state = np.zeros((len(self._pilot_filter), 2), np.complex128)
        # Keep the 15 kHz programme band; reject the pilot and difference-channel images
        # (including the 57 kHz subcarrier mixed down to 19 kHz) before decimation.
        order, cutoff = signal.ellipord(15_000, 19_000, 0.1, 60, fs=WFM_CHANNEL_HZ)
        programme = signal.ellip(order, 0.1, 60, cutoff, fs=WFM_CHANNEL_HZ, output="sos")
        dc = signal.butter(1, 30, "high", fs=WFM_CHANNEL_HZ, output="sos")
        decay = float(np.exp(-1 / (WFM_CHANNEL_HZ * 50e-6)))  # UK/European broadcast de-emphasis
        self._audio_filter = np.vstack([programme, dc, [1 - decay, 0, 0, 1, -decay, 0]])
        self._audio_state = np.zeros((len(self._audio_filter), 2, 2))

    def feed(self, iq: IQ) -> bytes:
        warmup = self._last is None
        before = np.concatenate(([iq[0] if self._last is None else self._last], iq[:-1]))
        self._last = iq[-1]
        multiplex = np.angle(iq * before.conj()) * (WFM_CHANNEL_HZ / (2 * np.pi * 75_000))
        pilot, self._pilot_state = signal.sosfilt(
            self._pilot_filter, multiplex * self._pilot_mix, zi=self._pilot_state
        )
        amplitude = np.abs(pilot)
        phase = pilot / np.maximum(amplitude, 1e-9)
        # Track the pilot's phase and double it, not just its nominal frequency. A
        # sine pilot yields a negative sign when squared. Blend weak pilots to mono.
        stereo = np.clip((2 * amplitude - 0.04) / 0.03, 0, 1)
        difference = -2 * (phase**2 * self._difference_mix).imag * multiplex * stereo
        sum_and_difference, self._audio_state = signal.sosfilt(
            self._audio_filter, np.stack((multiplex, difference)), zi=self._audio_state
        )
        total, delta = sum_and_difference[:, :: WFM_CHANNEL_HZ // WFM_SOUND_HZ]
        if warmup:
            # A fresh bank pads its first hop with zeros; do not play the filter startup.
            return bytes(len(total) * 4)
        audio = np.column_stack((total + delta, total - delta))
        return (np.clip(audio, -1, 1) * 32_767).astype("<i2").tobytes()
