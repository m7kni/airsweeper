"""Follow predicted downlinks without sending station details to a reader."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from tempfile import TemporaryFile

import numpy as np
from scipy.signal import resample_poly

from airsweeper import listen_space
from airsweeper.channel import Channel
from airsweeper.model import Candidate, Span
from airsweeper.picture_rules import SATELLITE_VARIANTS

RATES = {
    "sat-telemetry": 64000,
    "orbcomm": 96000,
    "lrpt": 240000,
    "hrpt": 6000000,
    "iridium": 160000,
    "inmarsat-c": 96000,
    "inmarsat-aero-600": 50000,
    "inmarsat-aero-1200": 50000,
    "inmarsat-aero-10500": 50000,
    "inmarsat-aero-8400": 50000,
}
# Unplanned LEO passes drift by about +/-35 kHz on Iridium, a few kHz near 137 MHz
# and tens of kHz on HRPT. Geostationary Inmarsat-C needs no added allowance.
DOPPLER_HZ = {
    "iridium": 35_000,
    "orbcomm": 3_500,
    "lrpt": 3_500,
    "hrpt": 50_000,
}


def read(channel: Channel, mode: str, staging: Path, **context):
    """Keep weather products in the worker's private media stage until publication."""
    if mode in SATELLITE_VARIANTS:
        output = staging / "audio"
        output.mkdir(mode=0o700, exist_ok=True)
        context.update(output=output, use_picture_environment=False)
    return listen_space.read(channel.iq, channel.rate_hz, mode, **context)


def routes(work):
    selected = [r for r in work.requests if r.decoder.removeprefix("packet-") in RATES]
    if not selected:
        return {}
    # Selected requests without a matching pass link are read unplanned.
    return _links(work, selected)


def _links(work, selected):
    links = None
    if manifest := os.getenv("AIRSWEEPER_PASSES"):
        source = str(work.path.parent / work.meta.file)
        links = json.loads(Path(manifest).read_bytes()).get(source)
    if links is None:
        if work.saved:
            links = []
            for cut in work.saved:
                for link in cut.get("passes", []):
                    if link not in links:
                        links.append(link)
        else:
            links = json.loads(work.input_path.read_bytes())["global"].get("airsweeper:passes", [])
    result = {}
    for req in selected:
        mode = req.decoder[7:]
        matches = [p for p in links if p["mode"] == mode and p["hz"] == req.tuning.centre]
        if matches:
            for p in matches:
                n = p["end"] - p["start"]
                if (
                    n <= 0
                    or p["start"] < 0
                    or len(p["doppler_hz"]) != n + 1
                    or not np.isfinite(p["doppler_hz"]).all()
                    or not str(p["norad"]).isdecimal()
                ):
                    raise ValueError("invalid satellite pass")
            keys = ("mode", "hz", "start", "end", "norad", "doppler_hz")
            result[req] = [{key: link[key] for key in keys} for link in matches]
    return result


def correct(iq, rate, curve, offset=0.0):
    """Integrate linearly interpolated Hz, preserving phase across seconds."""
    ticks = np.arange(len(curve))
    phase = 0.0
    for i in range(0, len(iq), rate):
        x = iq[i : i + rate]
        t = offset + (i + np.arange(len(x))) / rate
        cycles = phase + np.cumsum(np.interp(t, ticks, curve) / rate)
        x *= np.exp(-2j * np.pi * cycles)
        phase = cycles[-1] % 1


def untracked(work, planned=None):
    """Whole-band collectors for Iridium requests read without a pass band."""
    planned = routes(work) if planned is None else planned
    usable = work.meta.usable_hz or work.meta.rate_hz
    return {
        req: Whole("iridium", work.folder)
        for req in work.requests
        if req.decoder == "packet-iridium"
        and not work.saved
        and (
            req not in planned
            or 2 * abs(req.tuning.centre - work.meta.centre_hz) + req.tuning.width >= usable
        )
    }


class Whole:
    """Spool one untracked channel across cuts and read the whole recording once."""

    def __init__(self, mode, folder):
        self.mode = mode
        self.folder = folder
        self.file = None
        self.rate = 0
        self.first = 0
        self.last = 0
        self.candidate: Candidate | None = None
        self.noise = 0.0
        self.noise_density = None

    def feed(self, channel):
        rate = channel.rate_hz
        start = round(channel.times[0].start * rate)
        hi = start + len(channel.iq)
        if self.file is not None and (self.rate != rate or start > self.last):
            yield from self.finish()
        if self.file is None:
            self.file = TemporaryFile(dir=self.folder)  # noqa: SIM115 - spans feeds until finish
            self.rate = rate
            self.first = self.last = start
            self.candidate = channel.candidate
            self.noise = channel.noise_power
            self.noise_density = channel.noise_density
        lo = max(start, self.last)
        if hi > lo:
            channel.iq[lo - start : hi - start].astype("c8", copy=False).tofile(self.file)
            self.last = hi

    def finish(self):
        if self.file is None:
            return
        candidate = self.candidate
        assert candidate is not None
        handle, self.file = self.file, None
        with handle:
            handle.flush()
            rate = self.rate
            samples = np.memmap(handle, dtype="c8", mode="r")
            span = Span(self.first / rate, self.last / rate)
            channel = Channel(
                candidate,
                rate,
                samples,
                (span,),
                self.noise,
                noise_density=self.noise_density,
            )
            context = {
                "centre": candidate.centre_hz,
                "band_width": candidate.width_hz,
            }
            rows = read(channel, self.mode, self.folder, **context)
            yield channel, list(rows)


class Track:
    """Spool only the selected time range. Never join across a gap in retained cuts."""

    def __init__(self, link, folder):
        self.link = link
        self.folder = folder
        self.file = None
        self.last = 0
        self.first = 0
        self.rate = 0

    def feed(self, channel):
        rate = channel.rate_hz
        start = round(channel.times[0].start * rate)
        lo = max(start, self.link["start"] * rate)
        hi = min(start + len(channel.iq), self.link["end"] * rate)
        if lo >= hi or (self.rate == rate and hi <= self.last):
            return
        if self.file is not None and (self.rate != rate or lo > self.last):
            yield from self.finish()
        if self.file is None:
            self.file = TemporaryFile(dir=self.folder)  # noqa: SIM115 - spans feeds until finish
            self.rate = rate
            self.first = self.last = lo
            self.candidate = channel.candidate
            self.noise = channel.noise_power
        lo = max(lo, self.last)
        if hi > lo:
            channel.iq[lo - start : hi - start].astype("c8", copy=False).tofile(self.file)
            self.last = hi
        if hi == self.link["end"] * rate:
            yield from self.finish()

    def finish(self):
        if self.file is None:
            return
        handle, self.file = self.file, None
        with handle:
            handle.flush()
            p = self.link
            mode = p["mode"]
            rate = self.rate
            limit = len_samples = self.last - self.first
            if mode != "lrpt":
                limit = 60 * rate
            samples = np.memmap(handle, dtype="c8", mode="r+")
            for i in range(0, len_samples, limit):
                x = samples[i : i + limit]
                start = (self.first + i) / rate
                span = Span(start, start + len(x) / rate)
                correct(x, rate, p["doppler_hz"], start - p["start"])
                target = RATES[mode]
                common = math.gcd(rate, target)
                if rate != target:
                    x = resample_poly(x, target // common, rate // common)
                channel = Channel(self.candidate, target, x, (span,), self.noise)
                rows = read(channel, mode, self.folder, centre=p["hz"], norad=p["norad"])
                yield (
                    channel,
                    [
                        (dt, check, dict(fields, predicted_norad=p["norad"]))
                        for dt, check, fields in rows
                    ],
                )
