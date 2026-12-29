"""Explicit analogue channel modes. Mono FM broadcast follows ITU-R BS.450, 50 us.

The other widths and de-emphasis constants are receiver settings. Audio SNR is
estimated before output filtering from an adjacent demodulated noise band.
"""

from __future__ import annotations

import mmap
import tempfile
import wave
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from scipy import signal

from airsweeper.detectors.analogue import CTCSS, ctcss, dcs_readings, speech
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.decoder import Call
from airsweeper.listen.sync import Transmission

# Occupied channel allowance in Hz, de-emphasis time in microseconds.
PROFILES = {
    "airband-am": (8000, 0),
    "military-am": (10000, 0),
    "am": (10000, 0),
    "nfm": (12500, 300),
    "amateur-fm": (15000, 300),
    "repeater-fm": (15000, 300),
    "marine-fm": (18000, 300),
    "business-fm": (12500, 300),
    "short-fm": (12500, 300),
    "broadcast-fm": (200000, 50),
    "usb": (3000, 0),
    "lsb": (3000, 0),
}


def rate(mode: str) -> int:
    return 240000 if mode in ("broadcast-fm", "rds") else RATE


# Each frame is 20 ms. Keep RF workspace independent of the call length.
BLOCK_FRAMES = 50
VERSION = 2


def _blocks(iq: IQ, step: int, guard: int = 0) -> Iterator[tuple[int, int, IQ]]:
    # File-backed input can otherwise leave the whole recording resident.
    owner = iq
    while isinstance(owner.base, np.ndarray):
        owner = owner.base
    mapping = owner.base
    for i in range(0, iq.size, step):
        left = max(0, i - guard)
        yield i - left, min(step, iq.size - i), iq[left : i + step + guard]
        if (
            isinstance(mapping, mmap.mmap)
            and not owner.flags.writeable
            and hasattr(mapping, "madvise")
        ):
            mapping.madvise(mmap.MADV_DONTNEED)


def mean_power(iq: IQ) -> float:
    energy = sum(float(np.sum(np.abs(x) ** 2, dtype=np.float64)) for _, _, x in _blocks(iq, 240000))
    return energy / iq.size if iq.size else 0.0


def _filtered(iq: IQ, mode: str, *, opposite: bool = False, narrow: bool = False) -> Iterator[IQ]:
    fs = rate(mode)
    step = BLOCK_FRAMES * (fs // 50)
    if mode in ("usb", "lsb"):
        # A centred FIR needs both shoulders. Modulate its taps so that the
        # oscillator phase does not restart when the input block changes.
        sign = 1 if (mode == "usb") != opposite else -1
        taps = signal.firwin(161, 1450, fs=fs) * np.exp(
            sign * 2j * np.pi * 1600 / fs * np.arange(-80, 81)
        )
        for left, count, x in _blocks(iq, step, 80):
            y = np.convolve(x, taps, "full")
            start = left + 80
            yield y[start : start + count].astype(np.complex64)
        return
    sos = signal.butter(7, 2500 if narrow else PROFILES[mode][0] / 2, fs=fs, output="sos")
    state = np.zeros((len(sos), 2), dtype=np.complex128)
    for _, _, x in _blocks(iq, step):
        y, state = signal.sosfilt(sos, x, zi=state)
        yield y.astype(np.complex64)


def _active(iq: IQ, mode: str) -> Iterator[tuple[int, bool]]:
    """Yield carrier frame numbers and whether each passes the NFM hiss test."""
    size = rate(mode) // 50
    other = _filtered(iq, mode, opposite=True)
    first = 0
    for x in _filtered(iq, mode):
        if x.size < size:
            break
        rows = x[: x.size // size * size].reshape(-1, size)
        amplitude = np.abs(rows)
        power = np.mean(amplitude**2, axis=1)
        clear = None
        if mode in ("usb", "lsb"):
            quiet = np.mean(np.abs(next(other)[: rows.size].reshape(rows.shape)) ** 2, axis=1)
            on = power > 4 * quiet
        elif not PROFILES[mode][1]:
            # A voice AM carrier survives syllable peaks that would trip FM squelch.
            line = np.abs(np.fft.fft(rows, axis=1)).max(axis=1) / size
            on = line**2 > 0.22 * power
        else:
            # Filtered Gaussian noise has envelope variance around 21% of power.
            on = amplitude.var(axis=1) < 0.14 * power
            if mode == "nfm" and on.any():
                # A limiter can make discriminator hiss look like a carrier.
                # Reject strong modulation concentrated above the speech band.
                active = rows[on]
                fm = np.angle(active[:, 1:] * active[:, :-1].conj()) * (RATE / (2 * np.pi))
                p = abs(np.fft.rfft(fm, n=size, axis=1)) ** 2
                guard = p[:, 80:120].sum(axis=1)  # 4 to 6 kHz at 50 Hz/bin
                useful = p[:, 1:65].sum(axis=1)
                clear = np.zeros_like(on)
                clear[on] = (guard < (size * 300) ** 2 / 2) | (guard < useful)
        for i in np.flatnonzero(on & (power > 1e-14)):
            yield first + int(i), clear is None or bool(clear[i])
        first += len(rows)


def _release(iq, onset, end):
    """Find a sustained CTCSS phase reversal or DCS turn-off tone at carrier end.

    Use the repeated access signal to qualify the release first. A change of
    level alone, a steady tone or an isolated click must not shorten a call.
    """
    start = max(onset, end - RATE * 2)
    if end - start < RATE * 1.4:
        return None
    audio = np.concatenate(list(_demodulate(iq[start:end], "nfm", 8000)))
    before = audio[:-2400]
    before = before - before.mean()
    tone = ctcss(before)
    if not tone and not dcs_readings(before):
        return None
    # 40 ms windows, stepped by 5 ms. Compare coherent phasors on the same
    # sample clock for 120 or 180 degree reversals. DCS ends with 134.4 Hz.
    tail = signal.resample_poly(audio[-4000:], 1, 10)
    tail -= np.median(tail)
    mixed = tail * np.exp(-2j * np.pi * (tone or 134.4) * np.arange(tail.size) / 800)
    trace = np.lib.stride_tricks.sliding_window_view(mixed, 32)[::4].mean(axis=1)
    final = trace[-14:-3]
    phase = final.mean()
    if abs(phase) < 40 or final.std() > 0.25 * abs(phase):
        return None
    # Require a clear change from the preceding carrier. A continuously
    # present tone is not a release, even if it happens to be near 134 Hz.
    steady = trace[:24].mean()
    if tone:
        if abs(steady) < 40 or np.real(steady / phase) > -0.2:
            return None
    elif abs(steady) > 0.4 * abs(phase):
        return None
    departure = np.flatnonzero(abs(trace[:-3] - phase) > 0.4 * abs(phase))
    if not departure.size:
        return None
    edge = int(departure[-1])
    if edge < 14 or (tone and np.real(trace[edge - 14 : edge - 6].mean() / phase) > -0.2):
        # Slow phase drift from a slightly off-frequency tone is not a reversal.
        return None
    remaining_ms = 500 - (edge * 5 + 20)
    if 80 <= remaining_ms <= 270:
        return end - remaining_ms * RATE // 1000
    return None


class _Narrow(Transmission):
    """A rejected NFM carrier that needs the narrower filter for playback too."""


def _narrow_voice(iq: IQ) -> bool:
    """Retry only a centred carrier beside a persistent, one-sided RF line."""
    if iq.size < RATE // 2:
        return False
    # Average five spectra. A single line stands out from broad splash.
    # FM hiss or a modulating tone can have matching sidebands on both sides.
    hz, power = signal.welch(
        iq[: RATE // 2], RATE, nperseg=RATE // 10, noverlap=0, detrend=False, return_onesided=False
    )
    centre = power[abs(hz) < 2500].sum()
    shoulder = np.where((abs(hz) >= 2500) & (abs(hz) < 6000), power, 0)
    peak = int(shoulder.argmax())
    total = shoulder.sum()
    if centre < 3 * total or shoulder[peak] <= max(
        0.05 * total, 0.005 * centre, 4 * shoulder[-peak]
    ):
        return False
    # Cutting the guard also cuts hiss. Require speech before opening squelch.
    for audio in _windows(_demodulate(iq, "nfm", 8000, narrow=True), 32000):
        if (
            audio.size >= 4000
            and speech(audio - audio.mean(), "rising", reject_signalling=True).margin_db > 0
        ):
            return True
    return False


def intervals(iq: IQ, mode: str) -> Iterator[Transmission]:
    """Test 20 ms at a time without treating a continuous call as the floor."""
    size = rate(mode) // 50
    hang = 20 if mode in ("usb", "lsb") else 7
    start = last = -1
    passed = frames = 0

    def span() -> Iterator[Transmission]:
        if last - start < 4:
            return
        # Quiet modulation on a weak carrier can lose to hiss for longer than
        # the hang time. Require a clear frame per hang period on average,
        # not in every period. A lone click cannot open the squelch.
        narrow = mode == "nfm" and (passed < 2 or passed * hang < frames)
        if narrow and not _narrow_voice(iq[start * size : (last + 1) * size]):
            return
        stop = min(iq.size, (last + 5) * size)
        if mode == "nfm":
            stop = _release(iq, start * size, (last + 1) * size) or stop
        kind = _Narrow if narrow else Transmission
        yield kind(max(0, start - 4) * size, stop, start * size, mode)

    for i, clear in _active(iq, mode):
        if start < 0 or i - last > hang:
            yield from span()
            start = i
            passed = frames = 0
        frames += 1
        passed += clear
        last = i
    yield from span()


def _demodulate(
    iq: IQ, mode: str, audio_rate: int, *, narrow: bool = False
) -> Iterator[np.ndarray]:
    """Carry the FM phase difference and the decimator FIR across RF blocks."""
    fs = rate(mode)
    dec = fs // audio_rate
    taps = signal.firwin(20 * dec + 1, 1 / dec, window=("kaiser", 5.0))
    state = np.zeros(len(taps) - 1)
    # A centred low-pass has ten output samples of delay. Flush the tail once.
    offset = 10 * dec
    previous = None
    for x in _filtered(iq, mode, narrow=narrow):
        if PROFILES[mode][1]:
            if previous is not None:
                x = np.concatenate((previous, x))
            previous = x[-1:].copy()
            raw = np.angle(x[1:].astype(np.complex128) * x[:-1].conj()) * (fs / (2 * np.pi))
        else:
            raw = x.real if mode in ("usb", "lsb") else np.abs(x)
        if not raw.size:
            continue
        y, state = signal.lfilter(taps, [1.0], raw, zi=state)
        yield y[offset::dec]
        offset = (offset - len(y)) % dec
    tail, _ = signal.lfilter(taps, [1.0], np.zeros(10 * dec), zi=state)
    yield tail[offset::dec]


def _measure(audio: np.ndarray, iq: IQ, mode: str, audio_rate: int, begin: int, end: int) -> dict:
    width, tau = PROFILES[mode]
    wide = mode == "broadcast-fm"
    ssb = mode in ("usb", "lsb")
    core = audio[begin:end]
    if core.size < audio_rate // 14:
        return {}
    f, p = signal.welch(core, audio_rate, nperseg=min(core.size, audio_rate // 25))
    band = (f >= (50 if wide else 300)) & (f <= (14500 if wide else 2900))
    guard = (f >= (16000 if wide else 3350)) & (f <= (17800 if wide else 3750))
    weight = f**2 if tau else np.ones_like(f)
    noise = p[guard].mean() * weight[band].mean() / weight[guard].mean()
    if ssb:
        # The opposite sideband contains no wanted speech.
        energy = sum(
            float(np.sum(x.real**2, dtype=np.float64)) for x in _filtered(iq, mode, opposite=True)
        )
        noise = energy / iq.size / (band.sum() * (f[1] - f[0]))
    power = p[band].mean()
    if (
        power <= 0
        or power < 4 * noise
        or np.partition(p[band], -3)[-3:].sum() > 0.88 * p[band].sum()
    ):
        return {}
    if tau and (np.std(core) < 75 or abs(np.median(core)) > width * 0.32):
        return {}
    if not tau and not ssb and np.std(core) < 0.01 * np.mean(core):
        return {}
    if not wide and core.size >= 4000:
        voice = speech(core - core.mean(), "rising" if tau else "flat")
        if voice.margin_db <= 0:
            return {}
    snr = min(80.0, 10 * np.log10((power - noise) / max(float(noise), 1e-25)))
    fields = {
        "width_hz": width,
        "snr_db": round(float(snr), 2),
        "decoder": "analogue",
        "decoder_version": VERSION if mode == "nfm" else 1,
    }
    if tau and not wide:
        centred = core - core.mean()
        tone = ctcss(centred)
        if tone is None and centred.size >= 12000:
            # Narrow the noise bandwidth for weak access tones. A persistent line
            # must land on a standard frequency in both halves of the call.
            halves = np.array_split(centred[:32000], 2)
            tones = []
            for part in halves:
                hz, psd = signal.periodogram(part, audio_rate, window="hann", nfft=4 * part.size)
                low = (hz >= 62) & (hz < 260)
                peak_hz = hz[low][np.argmax(psd[low])]
                if psd[abs(hz - peak_hz) < 3].sum() > 0.38 * psd[low].sum():
                    tones.append(peak_hz)
            if len(tones) == 2 and abs(tones[0] - tones[1]) < 0.8:
                nearest = min(CTCSS, key=lambda f: abs(f - np.mean(tones)))
                if abs(nearest - np.mean(tones)) < 0.8:
                    tone = nearest
        codes = dcs_readings(centred)
        if codes:
            fields["dcs_code"], fields["inverted"] = codes[0]
            fields["alternatives"] = [{"code": v, "inverted": inv} for v, inv in codes[1:]]
        elif tone:
            fields["ctcss_hz"] = tone
            fields["measurements"] = [{"name": "ctcss_hz", "value": tone, "unit": "Hz"}]
    return fields


def _windows(blocks: Iterator[np.ndarray], size: int) -> Iterator[np.ndarray]:
    """Fixed measurement periods, independent of the RF processing block size."""
    window = np.empty(size)
    used = 0
    for block in blocks:
        while block.size:
            n = min(size - used, block.size)
            window[used : used + n] = block[:n]
            used += n
            block = block[n:]
            if used == size:
                yield window
                used = 0
    if used:
        yield window[:used]


def _levelled(scratch, rate, peak):
    """Slide over quarter-second blocks with look-ahead and continuous gain."""
    floor = max(peak / 16, 1e-9)  # Bound the lift of quiet gaps to 24 dB.
    previous = floor
    current = np.frombuffer(scratch.read(rate), dtype=np.float32)
    level = max(floor, float(np.percentile(np.abs(current), 99.8)))
    while current.size:
        following = np.frombuffer(scratch.read(rate), dtype=np.float32)
        next_level = float(np.percentile(np.abs(following), 99.8)) if following.size else level
        # Both ends include this block's peak. The gain at a shared edge is identical.
        yield current * np.linspace(
            27000 / max(previous, level),
            27000 / max(level, next_level),
            current.size,
            endpoint=False,
        )
        current = following
        previous, level = level, max(floor, next_level)


def render(folder: Path, tx: Transmission, iq: IQ) -> tuple[list[Call], dict]:
    mode = tx.mode
    _, tau = PROFILES[mode]
    fs = rate(mode)
    wide = mode == "broadcast-fm"
    audio_rate = 48000 if wide else 8000
    dec = fs // audio_rate
    limits = [40, 15000] if wide else [290, 3100]
    sos = signal.butter(5, limits, "bandpass", fs=audio_rate, output="sos")
    if tau:
        a = np.exp(-1e6 / (tau * audio_rate))
        sos = np.vstack(([1 - a, 0, 0, 1, -a, 0], sos))
    state = np.zeros((len(sos), 2))
    data = iq[tx.first : tx.stop]
    total = (data.size - int(bool(tau)) + dec - 1) // dec
    begin = (tx.onset - tx.first) // dec + audio_rate // 100
    end = max(begin + audio_rate // 12, total - audio_rate // 12)
    fields: dict = {}
    peak = 0.0
    count = 0
    window = 4 * audio_rate
    # Keep measurements independent of listening gain and memory bounded.
    with tempfile.TemporaryFile(dir=folder) as scratch:
        blocks = _demodulate(data, mode, audio_rate, narrow=isinstance(tx, _Narrow))
        for audio in _windows(blocks, window):
            # A short trailing fragment must not admit a long rejected carrier.
            if not count or audio.size >= audio_rate // 2:
                part = data[count * dec : (count + audio.size) * dec]
                result = _measure(
                    audio, part, mode, audio_rate, max(0, begin - count), max(0, end - count)
                )
                if result and (not fields or result["snr_db"] > fields["snr_db"]):
                    fields = result
            y, state = signal.sosfilt(sos, audio, zi=state)
            peak = max(peak, float(np.percentile(np.abs(y), 99.8)))
            scratch.write(y.astype(np.float32).tobytes())
            count += audio.size
        if not fields:
            return [], {}
        scratch.seek(0)
        path = folder / "audio.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, audio_rate, 0, "NONE", ""))
            blocks = (
                (
                    np.frombuffer(raw, dtype=np.float32) * (27000 / max(peak, 1e-9))
                    for raw in iter(lambda: scratch.read(window * 4), b"")
                )
                if wide
                else _levelled(scratch, audio_rate, peak)
            )
            for block in blocks:
                pcm = np.clip(block, -32767, 32767).astype("<i2")
                stream.writeframesraw(pcm.tobytes())
    return [Call(path, tx.first, count / audio_rate)], fields
