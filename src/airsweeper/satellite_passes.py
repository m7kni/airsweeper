"""Predict dated downlinks. The station is used only in the topocentric calculation."""

from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil, isfinite
from pathlib import Path
from urllib.request import urlopen

import numpy as np
from numpy.typing import NDArray
from sgp4.api import Satrec
from sgp4.io import verify_checksum

from airsweeper.harvest.satellite import RATES

DAY = 86400
MAX_EPOCH_AGE = 7 * DAY
MAX_CATALOGUE_SIZE = 32
SPEED_OF_LIGHT_KM_S = 299792.458
# Earth's rotation relative to the mean equinox, radians per second.
EARTH_SPIN = np.deg2rad(360.98564736629) / DAY


class PassError(ValueError):
    """A user-facing error whose text contains no private input."""


def utc_seconds(text: str) -> float:
    """Read an ISO clock with an explicit UTC offset."""
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise PassError("times must include a UTC offset")
    return value.timestamp()


def utc_text(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, repr=False)
class Station:
    latitude: float
    longitude: float
    height_m: float

    def __post_init__(self):
        if not (
            -90 <= self.latitude <= 90
            and -180 <= self.longitude <= 180
            and -500 <= self.height_m <= 10000
        ):
            raise PassError("station coordinates or height are out of range")


@dataclass(frozen=True)
class Downlink:
    norad: int
    hz: int
    width: int  # occupied bandwidth before drift, Hz
    mode: str

    def __post_init__(self):
        if not (
            type(self.norad) is int
            and 0 < self.norad <= 99999
            and type(self.hz) is int
            and 0 < self.hz <= 100_000_000_000
            and type(self.width) is int
            and 0 < self.width <= 50_000_000
            and self.mode in RATES
        ):
            raise PassError("expected a NORAD:HZ:WIDTH:MODE downlink supported by harvest")


@dataclass(frozen=True)
class Pass:
    downlink: Downlink
    start: int  # inclusive UTC second
    end: int  # exclusive UTC second, with a Doppler endpoint at this instant
    doppler_hz: list[float]

    def __post_init__(self):
        if not (
            type(self.start) is int
            and type(self.end) is int
            and 0 < self.end - self.start <= DAY
            and isinstance(self.doppler_hz, list)
            and len(self.doppler_hz) == self.end - self.start + 1
            and all(type(x) in (int, float) and isfinite(x) for x in self.doppler_hz)
        ):
            raise PassError("invalid pass times or Doppler curve")

    @property
    def width(self) -> int:
        """Passband wide enough for the occupied signal and either sign of drift."""
        return self.downlink.width + ceil(2 * max(abs(x) for x in self.doppler_hz))

    @property
    def channel(self) -> str:
        return f"{self.downlink.hz}:{self.width}:packet-{self.downlink.mode}"

    def link(self, recording_start: float, seconds: int) -> dict:
        """Rebase the curve to complete seconds on the recording's own sample clock."""
        offset = recording_start - self.start
        first = max(0, ceil(-offset))
        last = min(seconds, int(np.floor(self.end - recording_start)))
        if last <= first:
            raise PassError("no whole recording second overlaps the pass")
        shifts = np.interp(
            np.arange(first, last + 1) + offset, np.arange(len(self.doppler_hz)), self.doppler_hz
        )
        return {
            "norad": self.downlink.norad,
            "hz": self.downlink.hz,
            "mode": self.downlink.mode,
            "start": first,
            "end": last,
            "doppler_hz": shifts.round(3).tolist(),
        }


def _tle(lines: list[str]) -> Satrec:
    first, second = lines
    if not (
        all(len(line) == 69 and line.isascii() and line[68].isdigit() for line in lines)
        and first.startswith("1 ")
        and second.startswith("2 ")
        and first[2:7] == second[2:7]
        and first[2:7].strip().isdigit()
    ):
        raise PassError("invalid two-line elements")
    try:
        verify_checksum(first, second)
        sat = Satrec.twoline2rv(first, second)
    except ValueError:
        raise PassError("invalid two-line elements") from None
    if sat.error or not (0 < sat.satnum <= 99999 and 0 <= sat.ecco < 1 and sat.no_kozai > 0):
        raise PassError("invalid orbit elements")
    return sat


def tle_pairs(payload: str) -> dict[int, list[str]]:
    """Read TLE pairs with optional title lines, retaining only orbital elements."""
    entries = [line for line in payload.splitlines() if line.startswith(("1 ", "2 "))]
    if not 0 < len(entries) <= 2 * MAX_CATALOGUE_SIZE or len(entries) % 2:
        raise PassError("expected complete two-line elements")
    listed = {}
    for index in range(0, len(entries), 2):
        pair = entries[index : index + 2]
        norad = _tle(pair).satnum
        if norad in listed:
            raise PassError("duplicate catalogue ID in orbit data")
        listed[norad] = pair
    return listed


def load_tle(path: Path) -> dict[int, list[str]]:
    """Load exported elements without a network lookup."""
    with path.open("rb") as handle:
        payload = handle.read(16385)
    if len(payload) > 16384:
        raise PassError("orbit data is too large")
    return tle_pairs(payload.decode("ascii"))


def fetch_tle(ids: list[int]) -> dict[int, list[str]]:
    """Request public elements by catalogue ID only. Never takes a station or a plan."""
    if not 0 < len(ids) <= MAX_CATALOGUE_SIZE or len(set(ids)) != len(ids):
        raise PassError("choose up to 32 distinct catalogue IDs")
    if any(not 0 < norad <= 99999 for norad in ids):
        raise PassError("TLE catalogue IDs must be between 1 and 99999")
    result = {}
    for norad in ids:
        url = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={norad}&FORMAT=TLE"
        with urlopen(url, timeout=10) as response:
            payload = response.read(513)
        if len(payload) > 512:
            raise PassError("orbit provider returned too much data")
        pairs = tle_pairs(payload.decode("ascii"))
        if set(pairs) != {norad}:
            raise PassError("orbit provider returned the wrong catalogue ID")
        result.update(pairs)
    return result


def _topocentric(
    sat: Satrec, at: NDArray[np.int64], station: Station
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    days, seconds = np.divmod(at, DAY)
    jd = days.astype(float) + 2440587.5
    fraction = seconds / DAY
    errors, position, velocity = sat.sgp4_array(jd, fraction)
    if np.any(errors):
        raise PassError("orbit cannot be propagated over the requested times")

    # SGP4 returns TEME. Rotate the WGS84 station and its up vector into TEME.
    # Approximate UT1 with UTC and omit polar motion; this is for pass planning.
    d = jd - 2451545 + fraction
    gmst = (
        280.46061837 + 360.98564736629 * d + (0.000387933 - d / 36525 / 38710000) * (d / 36525) ** 2
    ) % 360
    angle = np.deg2rad(gmst + station.longitude)
    lat = np.deg2rad(station.latitude)
    sin_lat, cos_lat = np.sin(lat), np.cos(lat)
    eccentricity_sq = 0.00669437999014
    normal = 6378.137 / np.sqrt(1 - eccentricity_sq * sin_lat**2)
    height = station.height_m / 1000
    radius = (normal + height) * cos_lat
    x, y = np.cos(angle), np.sin(angle)
    z = np.full_like(x, (normal * (1 - eccentricity_sq) + height) * sin_lat)
    sight = position - np.column_stack((radius * x, radius * y, z))
    motion = velocity - EARTH_SPIN * np.column_stack((-radius * y, radius * x, np.zeros_like(x)))
    distance = np.linalg.norm(sight, axis=1)
    up = sight[:, 0] * cos_lat * x + sight[:, 1] * cos_lat * y + sight[:, 2] * sin_lat
    elevation = np.rad2deg(np.arcsin(np.clip(up / distance, -1, 1)))
    radial_speed = np.einsum("ij,ij->i", sight, motion) / distance
    if not (np.isfinite(elevation).all() and np.isfinite(radial_speed).all()):
        raise PassError("orbit cannot be propagated over the requested times")
    return elevation, radial_speed


def predict(
    orbits: dict, station: Station, downlinks: list[Downlink], start: int, end: int, minimum: float
) -> list[Pass]:
    """Predict visible intervals and one frequency correction per UTC second, including the end."""
    if not 0 < end - start <= DAY or not 0 <= minimum < 90:
        raise PassError("choose up to 24 hours and an elevation from 0 to below 90 degrees")
    grid = np.arange(start, end + 1, dtype=np.int64)
    result = []
    targets: dict[int, list[Downlink]] = {}
    for target in dict.fromkeys(downlinks):
        targets.setdefault(target.norad, []).append(target)
    for norad, links in targets.items():
        if str(norad) not in orbits:
            raise PassError(f"no cached elements for catalogue ID {norad}")
        sat = _tle(orbits[str(norad)])
        if sat.satnum != norad:
            raise PassError("cached orbit contains the wrong catalogue ID")
        epoch = (sat.jdsatepoch - 2440587.5 + sat.jdsatepochF) * DAY
        if max(abs(start - epoch), abs(end - epoch)) > MAX_EPOCH_AGE:
            raise PassError(
                f"orbit for catalogue ID {norad} is more than 7 days from the requested times"
            )
        elevation, speed = _topocentric(sat, grid, station)
        edges = np.flatnonzero(np.diff(np.r_[False, elevation >= minimum, False]))
        for first, stop in edges.reshape(-1, 2):
            if stop - first < 2:
                continue  # only complete seconds inside the visibility window
            for link in links:
                doppler = (-speed[first:stop] * link.hz / SPEED_OF_LIGHT_KM_S).round(3)
                result.append(Pass(link, int(grid[first]), int(grid[stop - 1]), doppler.tolist()))
    return sorted(result, key=lambda p: (p.start, p.end, p.downlink.norad, p.downlink.hz))
