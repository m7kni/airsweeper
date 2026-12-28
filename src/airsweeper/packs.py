"""Country packs: band plans and reference tables, as data files."""

from __future__ import annotations

import itertools
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from functools import cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from airsweeper.config import ConfigError, read_table
from airsweeper.taxonomy import load as load_types


@dataclass(frozen=True, slots=True)
class Band:
    low_hz: int
    high_hz: int
    name: str
    types: tuple[str, ...] = ()
    raster_hz: int = 0
    offset_hz: int = 0
    source: str = ""
    raster_overrides: tuple[tuple[str, int, int], ...] = ()

    def raster_for(self, type_id: str) -> tuple[int, int]:
        """Return the channel spacing and grid offset for this type in the band."""
        for kind, raster, offset in self.raster_overrides:
            if kind == type_id:
                return raster, offset
        return self.raster_hz, self.offset_hz


@dataclass(frozen=True, slots=True)
class BandPlan:
    country: str
    bands: tuple[Band, ...]  # sorted, not overlapping

    def at(self, hz: int) -> Band | None:
        low, high = 0, len(self.bands)
        while low < high:
            middle = (low + high) // 2
            if self.bands[middle].high_hz <= hz:
                low = middle + 1
            else:
                high = middle
        if low < len(self.bands) and self.bands[low].low_hz <= hz:
            return self.bands[low]
        return None


@dataclass(frozen=True, slots=True)
class Manifest:
    """Provenance and reference adapter for one folder of regional tables."""

    version: int
    id: str
    source: str
    licence: str
    extends: str = ""
    register: str = ""
    register_url: str = ""
    organisation_tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Group:
    source: str
    slack_hz: int
    channels: tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class _Channels:
    group: tuple[_Group, ...]


@dataclass(frozen=True, slots=True)
class ReferenceTables:
    """The source folder and its rules, shared by a pack and its overlays."""

    folder: Traversable = field(hash=False)
    manifest: Manifest


@dataclass(frozen=True, slots=True)
class _Pack:
    plan: BandPlan
    channels: dict[int, tuple[int, str]]
    references: ReferenceTables


def _read_channels(path: Traversable) -> dict[int, tuple[int, str]]:
    rows: dict[int, tuple[int, str]] = {}
    if not path.is_file():
        return rows
    groups = read_table(_Channels, _toml(path), str(path)).group
    if not groups:
        raise ConfigError(f"{path}: add at least one [[group]]")
    for index, group in enumerate(groups, 1):
        where = f"{path}: group #{index}"
        if not group.source.strip() or not group.channels or group.slack_hz < 0:
            raise ConfigError(f"{where}: need source, channels and non-negative slack_hz")
        for hz, name in group.channels:
            if hz < 0 or not name.strip():
                raise ConfigError(f"{where}: need non-negative Hz and a channel name")
            if hz in rows:
                raise ConfigError(f"{where}: duplicate channel at {hz} Hz")
            rows[hz] = group.slack_hz, name
    return rows


def channel(country: str, hz: int) -> str | None:
    """The name of the closest listed channel, if the frequency is on one."""
    near = [
        (abs(hz - at), name)
        for at, (slack, name) in _pack(country).channels.items()
        if abs(hz - at) <= slack
    ]
    return min(near)[1] if near else None


_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
_BUNDLED = files("airsweeper") / "data" / "packs"


def _directories(local: str | None) -> list[Traversable]:
    folders: list[Traversable] = [_BUNDLED]
    if local:
        folder = Path(local)
        if not folder.is_absolute() or not folder.is_dir():
            raise ConfigError("AIRSWEEPER_PACKS must be an absolute path to a directory")
        folders.append(folder)
    return folders


def root(country: str) -> Traversable:
    """Find a named pack, never replacing an installed one with local files."""
    return _root(country, os.environ.get("AIRSWEEPER_PACKS"))


def _root(country: str, local: str | None) -> Traversable:
    if _ID.fullmatch(country):
        for directory in _directories(local):
            folder = directory / country
            if folder.is_dir():
                return folder
    raise ConfigError(f"no country pack {country!r}; there is: {', '.join(available())}")


def available() -> list[str]:
    """List selectable pack IDs without opening unrelated data tables."""
    return sorted(
        {
            entry.name
            for directory in _directories(os.environ.get("AIRSWEEPER_PACKS"))
            for entry in directory.iterdir()
            if _ID.fullmatch(entry.name) and (entry / "pack.toml").is_file()
        }
    )


def _manifest(folder: Traversable) -> Manifest:
    path = folder / "pack.toml"
    info = read_table(Manifest, _toml(path), str(path))
    if info.version != 1 or info.id != folder.name:
        raise ConfigError(f"{path}: need version 1 and id {folder.name!r}")
    if not info.source.strip() or not info.licence.strip():
        raise ConfigError(f"{path}: source and licence must not be blank")
    if info.extends and (
        not _ID.fullmatch(info.extends) or info.extends == info.id or info.register
    ):
        raise ConfigError(f"{path}: extends needs another pack and inherits its register")
    if info.register not in ("", "reduced", "ofcom-wtr"):
        raise ConfigError(f"{path}: unknown register adapter")
    if info.register == "ofcom-wtr":
        if folder != _BUNDLED / info.id or not info.register_url.startswith("https://"):
            raise ConfigError(f"{path}: ofcom-wtr needs a bundled register_url")
    elif info.register_url:
        raise ConfigError(f"{path}: only ofcom-wtr accepts register_url")
    if (not info.register and info.organisation_tokens) or any(
        not token.isalpha() or token.lower() != token for token in info.organisation_tokens
    ):
        raise ConfigError(f"{path}: organisation_tokens need a register and lower-case words")
    return info


@cache
def ofcom_manifest() -> Manifest:
    """Only the installed WTR adapter supplies the explicit fetch command's settings."""
    return _manifest(_BUNDLED / "uk")


def references(country: str) -> ReferenceTables:
    """An overlay uses its base pack's reference tables and licence rules."""
    return _pack(country).references


def bandplan(country: str, path: Path | None = None) -> BandPlan:
    """Load the selected band plan. A local file replaces only the pack's bands."""
    pack = _pack(country)
    return pack.plan if path is None else _read_bandplan(path, "custom")


def _pack(country: str) -> _Pack:
    return _load(country, os.environ.get("AIRSWEEPER_PACKS"), overlay=True)


@cache
def _load(country: str, local: str | None, *, overlay: bool) -> _Pack:
    folder = _root(country, local)
    info = _manifest(folder)
    path = folder / "bandplan.toml"
    channels = _read_channels(folder / "channels.toml")
    if not info.extends:
        return _Pack(_read_bandplan(path, info.id), channels, ReferenceTables(folder, info))
    if not overlay:
        raise ConfigError(f"{folder}/pack.toml: extends must name a standalone pack")
    parent = _load(info.extends, local, overlay=False)
    bands = parent.plan.bands
    if path.is_file():
        extra = _read_bandplan(path, info.id)
        # Split at every edge, then coalesce adjacent pieces from the same original band.
        edges = sorted({hz for band in bands + extra.bands for hz in (band.low_hz, band.high_hz)})
        merged: list[Band] = []
        previous = None
        for low, high in itertools.pairwise(edges):
            chosen = extra.at(low) or parent.plan.at(low)
            if chosen is not None:
                if previous is chosen:
                    merged[-1] = replace(merged[-1], high_hz=high)
                else:
                    merged.append(replace(chosen, low_hz=low, high_hz=high))
            previous = chosen
        bands = tuple(merged)
    return _Pack(BandPlan(info.id, bands), parent.channels | channels, parent.references)


def _toml(path: Traversable) -> dict[str, Any]:
    try:
        if not path.is_file():
            raise ConfigError(f"{path}: file not found or not a regular file")
        text = path.read_text("utf-8")
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror or error}") from error
    except UnicodeError as error:
        raise ConfigError(f"{path}: {error}") from error
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError) as error:
        raise ConfigError(f"{path}: {error}") from error


def _read_bandplan(path: Traversable, country: str) -> BandPlan:
    raw = _toml(path)
    if unknown := sorted(raw.keys() - {"band"}):
        raise ConfigError(f"{path}: unknown setting {', '.join(unknown)}")
    entries = raw.get("band")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{path}: add at least one [[band]] table")
    taxonomy = load_types()
    bands: list[tuple[int, Band]] = []
    for index, entry in enumerate(entries, 1):
        where = f"{path}: band #{index}"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a table")
        band = read_table(Band, entry, where)
        if not 0 <= band.low_hz < band.high_hz:
            raise ConfigError(f"{where}: need 0 <= low_hz < high_hz")
        if not band.name.strip():
            raise ConfigError(f"{where}: name must not be blank")
        if band.raster_hz < 0:
            raise ConfigError(f"{where}: raster_hz must not be negative")
        if band.offset_hz and not band.raster_hz:
            raise ConfigError(f"{where}: offset_hz needs a positive raster_hz")
        for type_id in band.types:
            if type_id not in taxonomy:
                raise ConfigError(f"{where}: unknown type {type_id!r}; see airsweeper detectors")
        overrides: set[str] = set()
        for type_id, raster, _ in band.raster_overrides:
            if type_id not in band.types or type_id in overrides or raster <= 0:
                raise ConfigError(
                    f"{where}: raster_overrides need distinct entries from types and positive spacing"
                )
            overrides.add(type_id)
        bands.append((index, band))
    bands.sort(key=lambda item: item[1].low_hz)
    for (first, before), (second, after) in itertools.pairwise(bands):
        if before.high_hz > after.low_hz:
            raise ConfigError(
                f"{path}: band #{first} ({before.name!r}) overlaps band #{second} ({after.name!r})"
            )
    return BandPlan(country, tuple(band for _, band in bands))
