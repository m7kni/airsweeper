"""Rank channel name proposals offline for the viewer's manual review."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import tomllib
import unicodedata
from compression import zstd
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from airsweeper import reference
from airsweeper.config import Location, read_table
from airsweeper.listen_search import private

_LIMIT = 32 * 1024 * 1024  # the viewer import limit
_SOURCE = "Ofcom Wireless Telegraphy Register, © Ofcom, Open Government Licence v3.0"
_HELP = """Evidence is owner-only TOML (chmod 600). Supply observations and independent,
permitted comparison evidence for the same channel, not labels inferred from
those observations. Use only material you may keep and show in the viewer.

[[channels]]
protocol = "dmr"
hz = 50000000
uses = 8
frames = 24
signals = {colour_codes = [3], talkgroups = ["EX-GROUP"], utc_hours = [10, 11]}

[[profiles]]
protocol = "dmr"
hz = 50000000
organisation = "EX Lantern Limited"
source = "Permitted comparison notes"
signals = {colour_codes = [3], talkgroups = ["EX-GROUP"], utc_hours = [10, 11]}

Signals and frames are optional; signals also accepts identifiers (strings).
Group and identifier values must be comparable within the channel's network.
Raw decoded values are not copied into the output. Use checked decodes only.
Uses count calls and messages; frames count signalling frames. UTC hours are
whole hours of day (0 to 23). A first choice requires an exact licensed centre,
a compatible emission, at least two uses, comparable talkgroups or identifiers,
no conflicting comparisons and no other strong name.
An optional [position] table takes latitude and longitude. It only orders
otherwise equally supported rows; no coordinates or distances are written.

Output is a new private file for `airsweeper viewer import-suggestions`.
Import replaces proposals for the listed channels (even empty lists), not
names or refusals. Withheld choices are background only. Viewer users can
see the proposed organisations, sources and reasons. Keep the file out of
served folders and leave private identities and content out of source labels.
"""


@dataclass(frozen=True)
class _Signals:
    colour_codes: tuple[int, ...] = ()
    talkgroups: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()
    utc_hours: tuple[int, ...] = ()

    def validate(self) -> None:
        if (
            any(not 0 <= code <= 15 for code in self.colour_codes)
            or any(not 0 <= hour <= 23 for hour in self.utc_hours)
            or any(not _line(s, 120) for s in (*self.talkgroups, *self.identifiers))
        ):
            raise ValueError("invalid signals")


@dataclass(frozen=True)
class _Channel:
    protocol: str
    hz: int
    uses: int
    frames: int = 0
    signals: _Signals = _Signals()


@dataclass(frozen=True)
class _Profile:
    protocol: str
    hz: int
    organisation: str
    source: str
    signals: _Signals


@dataclass(frozen=True)
class _Evidence:
    channels: tuple[_Channel, ...]
    profiles: tuple[_Profile, ...] = ()
    position: Location | None = None


def _line(s: str, limit: int) -> bool:
    return bool(s and s == s.strip() and len(s) <= limit and s.isprintable())


def _name(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def _evidence(path: Path) -> _Evidence:
    if path.lstat().st_size > _LIMIT:
        raise ValueError("evidence file is too large")
    data = read_table(_Evidence, tomllib.loads(private(path)), "evidence")
    if not data.channels:
        raise ValueError("give at least one channel")
    if data.position and not (
        -90 <= data.position.latitude <= 90 and -180 <= data.position.longitude <= 180
    ):
        raise ValueError("invalid position")
    for row in (*data.channels, *data.profiles):
        if not (re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", row.protocol) and 0 < row.hz < 2**53):
            raise ValueError("invalid channel")
        row.signals.validate()
    if any(not (0 <= c.uses < 2**53 and 0 <= c.frames < 2**53) for c in data.channels):
        raise ValueError("invalid activity count")
    if any(not _line(p.organisation, 120) or not _line(p.source, 100) for p in data.profiles):
        raise ValueError("invalid profile name or source")
    if len({(c.protocol, c.hz) for c in data.channels}) < len(data.channels) or len(
        {(p.protocol, p.hz, _name(p.organisation)) for p in data.profiles}
    ) < len(data.profiles):
        raise ValueError("duplicate channel or profile")
    return data


@dataclass(frozen=True)
class _Match:
    user: reference.User
    strong: bool
    order: tuple[bool, int, int, bool, bool, bool, float, str, str]
    source: str
    support: list[str]
    limits: list[str]


def _compare(channel: _Channel, user: reference.User, profile: _Profile | None) -> _Match:
    expected = profile.signals if profile else _Signals()
    source = f"{_SOURCE}; comparison: {profile.source}" if profile else _SOURCE
    exact = user.hz == channel.hz
    support = ["Exact licensed frequency." if exact else "Nearby or overlapping licence."]
    limits = ["Neither a licence nor shared signalling proves who transmitted."]
    if not exact:
        limits.append("The licensed centre is not the observed channel centre.")
    if user.fits:
        support.append("The register's emission class is compatible.")
    else:
        limits.append("The register's emission class is missing or not compatible.")
    seen = channel.signals
    matches = conflicts = 0
    for label, observed, allowed in (
        ("Colour codes", seen.colour_codes, expected.colour_codes),
        ("Talkgroups", seen.talkgroups, expected.talkgroups),
        ("Identifiers", seen.identifiers, expected.identifiers),
    ):
        if observed and allowed:
            if set(observed).issubset(allowed):
                support.append(f"{label} agree with the supplied comparison.")
                matches += 1
            else:
                limits.append(f"{label} include values outside the supplied comparison.")
                conflicts += 1
    identity = any(
        observed and allowed
        for observed, allowed in (
            (seen.talkgroups, expected.talkgroups),
            (seen.identifiers, expected.identifiers),
        )
    )
    if not identity:
        limits.append("No comparable talkgroup or identifier evidence.")
    hours = bool(set(seen.utc_hours).intersection(expected.utc_hours))
    if hours:
        support.append("Observed and expected UTC hours overlap.")
    elif seen.utc_hours and expected.utc_hours:
        limits.append("Observed and expected UTC hours do not overlap in this sample.")
        conflicts += 1
    if channel.uses < 2:
        limits.append("Fewer than two observed uses.")
    strong = exact and user.fits and identity and not conflicts and channel.uses >= 2
    # Distance is only for display order. It cannot strengthen a match or break a first-choice tie.
    order = (
        not strong,
        conflicts,
        -matches,
        not exact,
        not user.fits,
        not hours,
        user.km if user.km is not None else float("inf"),
        _name(user.name),
        user.name,
    )
    return _Match(user, strong, order, source, support, limits)


def _rank(
    channel: _Channel, users: list[reference.User], profiles: dict[str, _Profile], version: str
) -> list[dict]:
    matches: dict[str, _Match] = {}
    for user in users:
        if not _line(user.name, 120) or not reference.is_organisation(user.name):
            continue
        name = _name(user.name)
        match = _compare(channel, user, profiles.get(name))
        if name not in matches or match.order < matches[name].order:
            matches[name] = match
    ranked = sorted(matches.values(), key=lambda m: m.order)
    capped = len(users) == reference.MOST
    strongest = sum(match.strong for match in ranked)
    candidates = []
    for match in ranked:
        first = match.strong and strongest == 1 and not capped
        limits = match.limits.copy()
        if capped:
            limits.append("The register lookup may have omitted other matches.")
        if match.strong and strongest > 1:
            limits.append("More than one organisation has strong corroboration.")
        # The viewer uses the first open candidate's name as its preview, even for context_only.
        # Keep all other names in the evidence, including after a first choice is refused.
        candidates.append(
            {
                "name": match.user.name if first else None,
                "context_only": not first,
                "source": match.source,
                "version": version,
                "for": match.support
                if first
                else [f"Register lists {match.user.name}.", *match.support],
                "against": limits,
            }
        )
    return candidates


def _suggest(data: _Evidence, register: reference.Register) -> dict:
    version = date.fromisoformat(register.dated).isoformat()
    profiles: dict[tuple[str, int], dict[str, _Profile]] = {}
    for row in data.profiles:
        profiles.setdefault((row.protocol, row.hz), {})[_name(row.organisation)] = row
    suggestions = []
    for channel in sorted(data.channels, key=lambda c: (c.protocol, c.hz)):
        protocol = "nfm-voice" if channel.protocol == "nfm" else channel.protocol
        users = register.possible_users(channel.hz, protocol, data.position)
        candidates = _rank(
            channel, users, profiles.get((channel.protocol, channel.hz), {}), version
        )
        suggestions.append(
            {
                "channel": {"protocol": channel.protocol, "hz": channel.hz},
                "uses": channel.uses,
                "frames": channel.frames,
                "candidates": candidates,
            }
        )
    return {"version": 1, "suggestions": suggestions}


def main(argv: list[str] | None = None) -> int:
    """Create a viewer import without connecting to a database or downloading anything."""
    parser = argparse.ArgumentParser(
        prog="python -m airsweeper.suggest_names",
        description=__doc__,
        epilog=_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("evidence", type=Path, help="owner-only TOML evidence")
    parser.add_argument("output", type=Path, help="new owner-only JSON file")
    parser.add_argument(
        "--register-dir",
        type=Path,
        help="local Ofcom snapshot from fetch-register; defaults to the bundled one",
    )
    args = parser.parse_args(argv)
    try:
        data = _evidence(args.evidence)
    except OSError, ValueError, OverflowError, RecursionError:
        parser.exit(
            2, "Could not read evidence. Use owner-only TOML (chmod 600) in the --help format.\n"
        )
    try:
        if args.register_dir is not None and not (args.register_dir / reference.NAME).is_file():
            raise ValueError("local register missing")
        register = reference.register("uk", args.register_dir)
        if register is None:
            raise ValueError("register missing")
        output = (
            json.dumps(_suggest(data, register), ensure_ascii=False, indent=2) + "\n"
        ).encode()
    except (
        OSError,
        EOFError,
        ValueError,
        IndexError,
        csv.Error,
        zstd.ZstdError,
        reference.RegisterError,
    ):
        parser.exit(2, "Could not use the reduced Ofcom register.\n")
    if len(output) > _LIMIT:
        parser.exit(
            2, "The suggestions file would exceed the viewer's 32 MiB limit. Split the evidence.\n"
        )
    try:
        with NamedTemporaryFile(dir=args.output.parent) as draft:
            draft.write(output)
            draft.flush()
            os.link(draft.name, args.output)
    except FileExistsError:
        parser.exit(2, "The output already exists; choose a new path.\n")
    except OSError:
        parser.exit(2, "Could not write a private suggestions file.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
