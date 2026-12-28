"""Reference tables: who holds a licence near a frequency, and what a band is allocated to.

Nothing here is evidence. A match by frequency and distance only suggests who a signal might belong to.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
import math
import re
import urllib.request
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator
from compression import zstd
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from functools import cache
from pathlib import Path

from airsweeper import packs
from airsweeper.config import ConfigError, Location, read_table

REGISTER_URL = packs.ofcom_manifest().register_url
NAME = "register.csv.zst"
COLUMNS = (
    "freq_hz",
    "width_hz",
    "emission",
    "licence",
    "erp_dbw",
    "erp_type",
    "height_m",
    "lat",
    "lon",
    "organisation",
)
LOW_HZ, HIGH_HZ = 24_000_000, 6_000_000_000
# A licence holder is named only when one of these words shows that it is an organisation and not a person.
ORGANISATION = frozenset(packs.ofcom_manifest().organisation_tokens)
MOST = 20
_NARROW_SLACK_HZ = 3_000
_WIDE_CHANNEL_HZ = 25_000


class RegisterError(Exception):
    """The register could not be read or fetched."""


@dataclass(frozen=True, slots=True)
class User:
    name: str
    licence: str
    hz: int
    km: int | None
    fits: bool  # the licensed emission is of the same kind as the signal


PERSON = re.compile(r"\b(mr|mrs|ms|miss|dr|sir|t/a|trading as)\b", re.IGNORECASE)


def is_organisation(name: str, tokens: frozenset[str] | None = None) -> bool:
    """Keep an organisation name only if a pack word matches and no personal title does."""
    if PERSON.search(name):  # a person who trades under another name
        return False
    words = r"[a-z]+" if tokens is None else r"[^\W\d_]+"
    allowed = ORGANISATION if tokens is None else tokens
    return any(word in allowed for word in re.findall(words, name.lower().replace(".", "")))


def _number(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _power_dbw(text: str, unit: str) -> float | None:
    value = _number(text)
    if value is None:
        return None
    if unit == "W":
        return 10 * math.log10(value) if value > 0 else None
    return value - 30 if unit == "dBm" else value


def reduce(rows: Iterable[dict[str, str]]) -> Iterator[tuple[str, ...]]:
    """The rows of the full register that may be kept, with only the columns that may be kept."""
    for row in rows:
        hz = _number(row["Frequency (Hz)"])
        if row["Station Type"] != "T" or hz is None or not LOW_HZ <= hz <= HIGH_HZ:
            continue
        if any(row[c].strip(" -") for c in ("Licencee Surname", "Licencee First Name")):
            continue  # a person
        name = " ".join(row["Licencee Company"].split())
        lat, lon = _number(row["Latitude(Deg)"]), _number(row["Longitude(Deg)"])
        if not is_organisation(name):
            name, lat, lon = "", None, None
        if not lat and not lon:
            lat = lon = None
        width = _number(row["Channel Width (Hz)"])
        power = _power_dbw(row["Antenna ERP"], row["Antenna ERP Unit"])
        height = _number(row["Antenna Height"])
        emission = row["Emission Code"].strip().upper()
        yield (
            f"{hz:.0f}",
            f"{width:.0f}" if width else "",
            emission if re.fullmatch(r"[0-9HKMG]{4}[A-Z0-9]{3,5}", emission) else "",
            row["Product Description"].strip(),
            f"{power:.0f}" if power is not None else "",
            {"E": "ERP", "I": "EIRP"}.get(row["Antenna ERP Type"], ""),
            f"{height:.0f}" if height is not None else "",
            f"{lat:.2f}" if lat is not None else "",
            f"{lon:.2f}" if lon is not None else "",
            name,
        )


def build(source: Path, target: Path, dated: date) -> int:
    """Write the reduced register. Returns the number of rows."""
    try:
        with source.open(encoding="utf-8", newline="") as file:
            kept = set(reduce(csv.DictReader(file)))
    except (KeyError, UnicodeDecodeError, csv.Error) as error:
        raise RegisterError(
            f"the register has an unexpected layout ({type(error).__name__})"
        ) from None
    if not kept:
        raise RegisterError("the register has no usable rows")
    out = io.StringIO()
    out.write(f"# Ofcom Wireless Telegraphy Register, file dated {dated.isoformat()}\n")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    writer.writerows(sorted(kept, key=lambda row: (int(row[0]), row)))
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.write_bytes(zstd.compress(out.getvalue().encode(), 19))
    part.replace(target)
    return len(kept)


def fetch(folder: Path, url: str = REGISTER_URL) -> tuple[int, date]:
    """Download the current register and keep the reduced form in the data folder."""
    folder.mkdir(parents=True, exist_ok=True)
    raw = folder / "register.download"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "airsweeper"})
        with urllib.request.urlopen(request, timeout=60) as answer, raw.open("wb") as file:
            stamp = answer.headers.get("Last-Modified")
            while block := answer.read(1 << 20):
                file.write(block)
        dated = (parsedate_to_datetime(stamp) if stamp else datetime.now(UTC)).date()
        return build(raw, folder / NAME, dated), dated
    except OSError as error:
        raise RegisterError(f"the register could not be fetched: {error}") from error
    finally:
        raw.unlink(missing_ok=True)


class Register:
    def __init__(self, packed: bytes, tokens: frozenset[str] | None = None) -> None:
        lines = zstd.decompress(packed).decode().splitlines()
        if len(lines) < 2 or lines[1] != ",".join(COLUMNS):
            raise RegisterError("unexpected register columns")
        self.dated = lines[0].rsplit(" ", 1)[-1]
        self.lines = lines[2:]
        if tokens is not None:
            # A local reduced table is not an audited snapshot. Keep no positions.
            clean = io.StringIO()
            writer = csv.writer(clean, lineterminator="\n")
            for line in self.lines:
                row = next(csv.reader([line], strict=True))
                if len(row) != len(COLUMNS):
                    raise RegisterError("unexpected reduced register row")
                row[7:9] = ["", ""]
                if not is_organisation(row[9], tokens):
                    row[9] = ""
                writer.writerow(row)
            self.lines = clean.getvalue().splitlines()
        self.hz: list[int] = []
        self._wide: list[tuple[int, int, int]] = []
        for index, line in enumerate(self.lines):
            centre, width, _ = line.split(",", 2)
            hz, width_hz = int(centre), int(width or 0)
            if hz < 0 or width_hz < 0 or (self.hz and hz < self.hz[-1]):
                raise RegisterError("expected sorted frequencies and non-negative widths")
            self.hz.append(hz)
            if width_hz >= _WIDE_CHANNEL_HZ:
                half = width_hz // 2
                self._wide.append((index, hz - half, hz + half))

    def possible_users(
        self, centre_hz: int, type_id: str | None = None, location: Location | None = None
    ) -> list[User]:
        first = bisect_left(self.hz, centre_hz - _NARROW_SLACK_HZ)
        last = bisect_right(self.hz, centre_hz + _NARROW_SLACK_HZ)
        indices = list(range(first, last))
        # Check wide rows separately so one very wide licence does not widen every search.
        indices.extend(
            i for i, low, high in self._wide if not first <= i < last and low <= centre_hz <= high
        )
        found: dict[tuple[str, str, int], User] = {}
        for row in csv.reader(self.lines[i] for i in sorted(indices)):
            hz = int(row[0])
            km = None
            if location and row[7]:
                km = round(distance_km(location, float(row[7]), float(row[8])))
            user = User(row[9], row[3], hz, km, fits(row[2], type_id))
            key = (user.name, user.licence, user.hz)
            if key not in found or _order(user) < _order(found[key]):
                found[key] = user
        return sorted(found.values(), key=_order)[:MOST]


def _order(user: User) -> tuple[bool, bool, int, str]:
    # a row that names nobody comes last; without a location only the emission can tell rows apart
    return (not user.name, not user.fits, user.km if user.km is not None else 100_000, user.name)


def fits(emission: str, type_id: str | None) -> bool:
    """Whether an ITU emission code, such as 8K50F3E, is of the same kind as a type."""
    kind = emission[4:7]
    if len(kind) != 3 or type_id is None:
        return False
    if type_id == "am-voice":
        return kind[0] in "AHJR"
    # ITU emission classes (Radio Regulations, Appendix 1): type of modulation,
    # nature of the modulating signal and type of information, after the bandwidth.
    if type_id == "ssb-voice":
        return kind in {"H3E", "J3E", "R3E"}
    if type_id in {"wfm", "rds"}:
        return kind in {"F3E", "F8E"}
    if type_id == "radio-mic":
        return kind == "F3E"
    voice = kind[1:] in {"3E", "2D", "2E"}
    return voice if type_id == "nfm-voice" else not (voice or kind == "F8E")


def distance_km(here: Location, lat: float, lon: float) -> float:
    a, b = math.radians(here.latitude), math.radians(lat)
    turn = math.radians(lon - here.longitude)
    half = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(turn / 2) ** 2
    return 12_742 * math.asin(math.sqrt(half))


@cache
def _snapshot(tables: packs.ReferenceTables) -> Register | None:
    info = tables.manifest
    entry = tables.folder / NAME
    if not entry.is_file():
        return None
    tokens = frozenset(info.organisation_tokens) if info.register == "reduced" else None
    try:
        return Register(entry.read_bytes(), tokens)
    except (OSError, EOFError, ValueError, csv.Error, zstd.ZstdError, RegisterError) as error:
        raise RegisterError(f"{entry}: invalid register") from error


@cache
def _own(path: Path, changed_ns: int) -> Register:
    return Register(path.read_bytes())


def register(country: str, folder: Path | None = None) -> Register | None:
    """The user's own fetched copy if requested and present, otherwise the pack snapshot."""
    tables = packs.references(country)
    adapter = tables.manifest.register
    if not adapter:
        return None
    if adapter == "ofcom-wtr" and folder is not None and (own := folder / NAME).is_file():
        return _own(own, own.stat().st_mtime_ns)
    return _snapshot(tables)


@dataclass(frozen=True, slots=True)
class _Allocations:
    bands: tuple[tuple[int, int, str, bool], ...]


@cache
def _allocations(tables: packs.ReferenceTables) -> _Allocations:
    entry = tables.folder / "allocations.json"
    if not entry.is_file():
        return _Allocations(())
    try:
        raw = json.loads(entry.read_text("utf-8"))
        table = read_table(_Allocations, {"bands": raw["bands"]}, str(entry))
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        raise ConfigError(f"{entry}: invalid allocation table") from error
    if any(not 0 <= low < high or not name.strip() for low, high, name, _ in table.bands):
        raise ConfigError(f"{entry}: invalid allocation range or service")
    return table


def allocations(country: str, hz: int) -> list[str]:
    """The services a frequency is allocated to, primary ones first and in capitals as the ITU writes them."""
    rows = [
        (not primary, name)
        for low, high, name, primary in _allocations(packs.references(country)).bands
        if low <= hz < high
    ]
    names = [name if secondary else name.upper() for secondary, name in sorted(rows)]
    return [name for name, _ in itertools.groupby(names)]
