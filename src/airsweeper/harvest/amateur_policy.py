"""Admission for explicitly selected amateur channels. No automatic text mode search."""

from dataclasses import replace

import numpy as np
from scipy import signal

from airsweeper.channel import Channel
from airsweeper.listen_devices import FLDIGI
from airsweeper.model import Span

REASONS = {"band-plan", "checked-frame", "detector", "rsid", "manual"}
# Receiver plan. Dial frequencies in Hz, not the FFT bin of a single tone.
BANDS = (
    (1_810_000, 2_000_000),
    (3_500_000, 3_800_000),
    (5_351_500, 5_366_500),
    (7_000_000, 7_200_000),
    (10_100_000, 10_150_000),
    (14_000_000, 14_350_000),
    (18_068_000, 18_168_000),
    (21_000_000, 21_450_000),
    (24_890_000, 24_990_000),
    (28_000_000, 29_700_000),
    (50_000_000, 52_000_000),
    (70_000_000, 70_500_000),
    (144_000_000, 146_000_000),
    (430_000_000, 440_000_000),
    (1_240_000_000, 1_325_000_000),
    (2_300_000_000, 2_450_000_000),
    (5_650_000_000, 5_850_000_000),
    (10_000_000_000, 10_500_000_000),
)
TELEVISION_DIALS = (
    1_249_000_000,
    1_255_000_000,
    1_275_000_000,
    1_280_000_000,
    2_320_000_000,
    2_335_000_000,
    2_350_000_000,
    2_365_000_000,
    2_380_000_000,
    2_395_000_000,
    2_400_000_000,
    2_410_000_000,
    2_425_000_000,
    2_440_000_000,
    5_665_000_000,
    5_685_000_000,
    5_695_000_000,
    5_705_000_000,
    5_725_000_000,
    5_745_000_000,
    5_765_000_000,
    5_785_000_000,
    5_800_000_000,
    5_805_000_000,
    10_250_000_000,
    10_368_000_000,
    10_400_000_000,
    10_450_000_000,
)
DIALS = {
    "ft8": (28074000, 50313000, 50323000, 70154000, 144174000, 432174000, 1296174000),
    "ft4": (28180000, 50318000, 144170000, 432170000),
    "wspr": (28124600, 50293000, 70091000, 144489000, 432300000),
    "q65": (50275000, 70275000, 144120000, 144150000, 144170000, 432065000, 1296065000),
    "jt65": (28076000, 50276000, 144120000, 144130000, 432065000, 1296065000),
    "jt9": (28078000, 50278000, 144140000),
    "jt4": (144170000, 432065000, 1296065000),
    "msk144": (28360000, 50280000, 70174000, 144360000, 144370000),
    "sstv": (28680000, 50510000, 144500000),
    "psk31": (28120000, 50290000, 144144000, 432088000),
    "rtty": (28080000, 50300000, 144600000, 432600000),
    "cw-fm": (
        29600000,
        51510000,
        70450000,
        145200000,
        145300000,
        145500000,
        145525000,
        145550000,
        *range(145600000, 145800000, 12500),
        433500000,
        439450000,
        439600000,
        1297500000,
    ),
    "cw": (
        28200000,
        50050000,
        70030000,
        144400000,
        144425000,
        144450000,
        144475000,
        432400000,
        432425000,
        432450000,
        432475000,
        1296850000,
    ),
    "js8": (
        1_842_000,
        3_578_000,
        7_078_000,
        10_136_000,
        14_078_000,
        18_104_000,
        21_078_000,
        24_922_000,
        28_078_000,
        50_318_000,
        144_174_000,
        432_174_000,
    ),
    "feldhell": (
        3_574_000,
        7_038_000,
        7_040_000,
        10_137_000,
        14_063_000,
        18_105_000,
        21_063_000,
        24_915_000,
        28_063_000,
        50_318_000,
        144_138_000,
    ),
    "atv-*": TELEVISION_DIALS,
    "datv-*": TELEVISION_DIALS,
}
DIALS.update(dict.fromkeys(("atv-625-am", "atv-625-fm"), TELEVISION_DIALS))
DIALS.update({f"datv-dvbs-{rate}": TELEVISION_DIALS for rate in (125, 250, 333, 500, 1000, 2000)})
UNCHECKED_USB = {"jt4", "jt9", "jt65", "wspr", "q65"}
UNCHECKED = {"cw", "cw-fm", "psk31", "rtty", *UNCHECKED_USB, *FLDIGI}


def _listed_dials(mode):
    exact = DIALS.get(mode)
    if exact is not None:
        return exact
    return DIALS.get(mode.split("-", 1)[0] + "-*", ())


def refusal(mode, hz, reason):
    """The planner supplies evidence for this particular mode and tuning only."""
    if reason not in REASONS or not any(a <= hz < b for a, b in BANDS):
        return "outside-plan"
    if mode in FLDIGI and reason not in {"detector", "rsid", "manual"}:
        return "no-modulation"
    if reason == "rsid" and mode not in FLDIGI:
        return "unsupported-rsid"
    if reason == "checked-frame" and mode in UNCHECKED:
        return "unchecked-mode"
    if reason == "band-plan" and hz not in _listed_dials(mode):
        return "unlisted-channel"
    return None


def keyed(iq, rate, fm):
    """Find bursts of a keyed line in 10 ms steps without knowing the identifier."""
    if len(iq) < 2 * rate:
        return
    duration = len(iq) / rate
    x = np.angle(iq[1:] * iq[:-1].conj()) if fm else iq
    # Limit transform memory on oversampled cuts.
    if rate > 12000:
        x = signal.resample_poly(x, 12000, rate)
        rate = 12000
    f, t, z = signal.stft(
        x, rate, nperseg=rate // 25, noverlap=rate // 25 - rate // 100, return_onesided=fm
    )
    mag = abs(z[(f >= 300) & (f <= 2400) if fm else abs(f) <= 2500])
    strong = mag > 8 * np.maximum(mag.mean(axis=0), 1e-10)
    counts = strong.sum(axis=1)
    # Exclude an unbroken carrier before selecting a keyed line.
    counts[counts > 0.9 * len(t)] = 0
    marks = strong[counts.argmax()]
    at = np.flatnonzero(marks)
    for group in np.split(at, np.flatnonzero(np.diff(at) > 90) + 1):
        if len(group) < 30 or np.count_nonzero(np.diff(group) > 1) < 10:
            continue
        # Leave half an analysis window before the first mark and enough
        # quiet carrier for the reader to estimate the unkeyed level.
        yield max(0.0, float(t[group[0]]) - 0.02), min(duration, float(t[group[-1]]) + 2.4)


def _part(channel, start, stop):
    rate = channel.rate_hz
    first = max(0, round(start * rate))
    last = min(len(channel.iq), round(stop * rate))
    origin = channel.times[0].start
    spans = (Span(origin + first / rate, origin + last / rate),)
    return Channel(
        replace(channel.candidate, spans=spans),
        rate,
        channel.iq[first:last],
        spans,
        channel.noise_power,
    )


def screen(mode, hz, reason, channel, decode):
    """Return events and a rejection code. A rejection is distinct from an empty read."""
    rejected = refusal(mode, hz, reason)
    if rejected:
        return [], rejected
    parts = [channel]
    if mode in {"cw", "cw-fm"}:
        parts = [
            _part(channel, a, b) for a, b in keyed(channel.iq, channel.rate_hz, mode == "cw-fm")
        ]
        if not parts:
            return [], "no-keying"
    rows = []
    for part in parts:
        rows.extend(decode(part))
    for _, row in rows:
        row["admission_reason"] = reason
    return rows, None
