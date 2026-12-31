"""The filter object. A saved search, a link, a rule and an export all keep its JSON form.

It checks itself when it is made, and its JSON form refuses a name that it does not know. So no
part of a filter can be lost without an error.

Several values of one kind widen a search: two types mean either. Words, identities, tags, fields
and "has" narrow it: all of them must fit.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any

from airsweeper.viewer import ids
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.message import GROUPS

KINDS = ("call", "message", "frame", "signal")
CHECKS = ("passed", "failed", "none")
# Where a word can be looked for, by its public name.
PLACES = ("text", "said", "note", "name", "tag", "type", "place", "correction")
HAS = ("audio", "note", "tag", "favourite", "correction", "position", "transcript")
MODES = ("exact", "fuzzy")
_MOST_WORDS = 10
_MOST = 100
_LONGEST = 500


def wrong(message: str) -> Problem:
    return Problem("bad_filter", message)


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value) > _LONGEST:
        raise wrong(f"{name} must be text of up to {_LONGEST} characters.")
    return value.strip()


@dataclass(frozen=True, slots=True)
class Word:
    """A word or a phrase, anywhere in an item or in one place of it."""

    text: str
    place: str = ""
    wildcard: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "text", _text(self.text, "A word"))
        if not any(letter.isalnum() for letter in self.text):
            raise wrong(f"{self.text} has no letter or digit to look for.")
        if not isinstance(self.wildcard, bool) or (
            self.wildcard
            and (
                not self.text[0].isalnum()
                or not all(c.isalnum() or c in "*?" for c in self.text)
                or not 1 <= self.text.count("*") + self.text.count("?") <= 4
            )
        ):
            raise wrong(
                "Start a wildcard word with a letter or digit. Use up to four * or ? marks."
            )
        if self.place and self.place not in PLACES:
            raise wrong(f"Words can be looked for in {', '.join(PLACES)}.")


@dataclass(frozen=True, slots=True)
class Who:
    """A whole identity: scheme:network:value, or only its value on any system."""

    id: str = ""
    value: str = ""

    def __post_init__(self) -> None:
        if bool(self.id) == bool(self.value):
            raise wrong("An identity needs either its id or its value.")
        _text(self.id or self.value, "An identity")
        if self.id:
            who = ids.Identity.parse(self.id)
            if who.network:
                # The search copy does not know networks yet.
                raise Problem("no_network", "Identities have no network yet. Leave it empty.")
            object.__setattr__(self, "id", str(who))


@dataclass(frozen=True, slots=True)
class Range:
    """From "low" up to but without "high". "above" leaves its edge out, and "upto" has it."""

    low: float | None = None
    high: float | None = None
    above: float | None = None
    upto: float | None = None

    def __post_init__(self) -> None:
        given = [v for v in (self.low, self.high, self.above, self.upto) if v is not None]
        if not given or any(
            isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v)
            for v in given
        ):
            raise wrong("A range needs numbers.")
        if any(abs(v) > 1e15 for v in given):
            raise wrong("This number is too large.")
        if (self.low is not None and self.above is not None) or (
            self.high is not None and self.upto is not None
        ):
            raise wrong("A range has one lower and one upper edge.")
        low, high = self.bottom, self.top
        if (
            low is not None
            and high is not None
            and (low > high or (low == high and not self.closed))
        ):
            raise wrong("The lower edge of a range must be below its upper edge.")

    @property
    def bottom(self) -> float | None:
        return self.above if self.low is None else self.low

    @property
    def top(self) -> float | None:
        return self.upto if self.high is None else self.high

    @property
    def closed(self) -> bool:
        return self.low is not None and self.upto is not None


@dataclass(frozen=True, slots=True)
class Exactly:
    """One frequency in Hz. A tolerance is given apart, and counts on both sides."""

    hz: int
    tolerance: int = 0

    def __post_init__(self) -> None:
        for value in (self.hz, self.tolerance):
            if type(value) is not int or not 0 <= value < 10**13:
                raise wrong("A frequency and its tolerance are whole numbers of hertz.")


@dataclass(frozen=True, slots=True)
class Field:
    """A decoder's own field with exactly this value. A dot leads into a nested field."""

    name: str
    value: str | int | float | bool

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,60}(\.[A-Za-z0-9_-]{1,60}){0,5}", self.name
        ):
            raise wrong("A field has a name such as opcode or header.length.")
        if isinstance(self.value, str):
            _text(self.value, "The value of a field")
        elif not isinstance(self.value, int | float) or not math.isfinite(self.value):
            raise wrong("The value of a field is text, a number, true or false.")


def _records(make: Callable[..., Any]) -> Callable[[Any, str], Any]:
    names = {field.name for field in fields(make)}  # ty: ignore[invalid-argument-type]

    def read(value: Any, name: str) -> Any:
        if not isinstance(value, dict) or not value.keys() <= names:
            raise wrong(f"Each of {name} is an object with {', '.join(sorted(names))}.")
        try:
            return make(**value)
        except TypeError as error:
            raise wrong(f"Something is missing in {name}.") from error

    return read


def _one_of(choices: tuple[str, ...]) -> Callable[[Any, str], str]:
    def read(value: Any, name: str) -> str:
        if value not in choices:
            raise wrong(f"{name} can be {', '.join(choices)}.")
        return value

    return read


def _recording(value: Any, name: str) -> str:
    return ids.recording(_text(value, name)).hex


def _frequency(value: Any, name: str) -> Exactly | Range:
    if isinstance(value, dict) and "hz" in value:
        return _records(Exactly)(value, name)
    return _records(Range)(value, name)


def _time(value: Any, name: str) -> datetime:
    try:
        time = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if time.tzinfo:
            return time.astimezone(UTC)
    except TypeError, ValueError, OverflowError:
        pass
    raise wrong(f"{name} must be a time with its zone, such as 2025-01-01T20:00Z.")


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise wrong(f"{name} is either true or false.")
    return value


def _area(value: Any, name: str) -> tuple[float, ...]:
    size = 4 if name == "bbox" else 3
    if (
        not isinstance(value, list | tuple)
        or len(value) != size
        or not all(type(v) in (int, float) and -1e6 <= v <= 1e6 for v in value)
    ):
        raise wrong(f"{name} needs {size} finite numbers.")
    if name == "bbox":
        west, south, east, north = value
        if not (
            -180 <= west <= 180
            and -180 <= east <= 180
            and west != east
            and -90 <= south < north <= 90
        ):
            raise wrong("Use west,south,east,north in degrees for bbox.")
    else:
        lat, lon, km = value
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < km <= 20100):
            raise wrong("Use latitude,longitude and a positive radius of up to 20100 km for near.")
    return tuple(map(float, value))


# How each part is read. The names are those of the JSON form.
_LISTS: dict[str, Callable[[Any, str], Any]] = {
    "words": _records(Word),
    "exclude_words": _records(Word),
    "exclude_tags": _text,
    "exclude_types": _text,
    "identities": _records(Who),
    "roles": _text,
    "frequencies": _frequency,
    "types": _text,
    "kinds": _one_of(KINDS),
    "checks": _one_of(CHECKS),
    "receivers": _text,
    "recordings": _recording,
    "decoders": _text,
    "frame_types": _text,
    "modulations": _text,
    "signal_groups": _text,
    "fields": _records(Field),
    "tags": _text,
    "has": _one_of(HAS),
}
_SINGLE: dict[str, Callable[[Any, str], Any]] = {
    "mode": _one_of(MODES),
    "bbox": _area,
    "near": _area,
    "from": _time,
    "to": _time,
    "snr_db": _records(Range),
    "level_db": _records(Range),
    "width_hz": _records(Range),
    "seconds": _records(Range),
    "encrypted": _flag,
    "message_group": _one_of(GROUPS),
    "checked_clear": _flag,
    "call_visibility": _one_of(("visible", "hidden", "all")),
    "historical": _flag,
    "routine": _flag,
}
_PYTHON = {"from": "start", "to": "end"}  # "from" cannot be a name in Python


@dataclass(frozen=True, slots=True, kw_only=True)
class Filter:
    words: tuple[Word, ...] = ()
    exclude_words: tuple[Word, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    exclude_types: tuple[str, ...] = ()
    bbox: tuple[float, ...] | None = None
    near: tuple[float, ...] | None = None
    mode: str = "exact"
    identities: tuple[Who, ...] = ()
    roles: tuple[str, ...] = ()  # of the identities; any role without them
    frequencies: tuple[Exactly | Range, ...] = ()
    types: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()  # "none" is an item without a check, which is not a failed one
    receivers: tuple[str, ...] = ()
    recordings: tuple[str, ...] = ()
    decoders: tuple[str, ...] = ()  # a name, or name/version
    frame_types: tuple[str, ...] = ()
    modulations: tuple[str, ...] = ()
    signal_groups: tuple[str, ...] = ()
    fields: tuple[Field, ...] = ()
    tags: tuple[str, ...] = ()
    has: tuple[str, ...] = ()
    start: datetime | None = None
    end: datetime | None = None  # left out itself
    snr_db: Range | None = None
    level_db: Range | None = None
    width_hz: Range | None = None
    seconds: Range | None = None
    encrypted: bool | None = None
    call_visibility: str | None = None
    historical: bool = False  # only calls for which grouping is unavailable
    message_group: str | None = None  # messages, address-only pages, pager batches or reports
    checked_clear: bool = False
    routine: bool = False  # show routine frames too

    def __post_init__(self) -> None:
        for name, read in _LISTS.items():
            values = getattr(self, name)
            if not isinstance(values, list | tuple) or len(values) > _MOST:
                raise wrong(f"{name} is a list of up to {_MOST} values.")
            made = [
                v if isinstance(v, Word | Who | Exactly | Range | Field) else read(v, name)
                for v in values
            ]
            # By its text, because 1 and true are equal in Python.
            object.__setattr__(self, name, tuple({repr(one): one for one in made}.values()))
        for name, read in _SINGLE.items():
            own = _PYTHON.get(name, name)
            value = getattr(self, own)
            if value is not None and not isinstance(value, Range):
                object.__setattr__(self, own, read(value, name))
        if (
            len(self.words) + len(self.exclude_words) > _MOST_WORDS
            or len(self.identities) > _MOST_WORDS
        ):
            raise wrong(f"A search takes up to {_MOST_WORDS} words and {_MOST_WORDS} identities.")
        if self.roles and not self.identities:
            raise wrong("A role needs an identity, such as id:EX-101 role:sender.")
        if self.start and self.end and self.start >= self.end:
            raise wrong("The start of the time range must be before its end.")

    def json(self) -> dict[str, Any]:
        """Only what is set, always in the same order."""
        found: dict[str, Any] = {}
        for name in (*_LISTS, *_SINGLE):
            value = getattr(self, _PYTHON.get(name, name))
            if (value in ((), None, False) and name != "encrypted") or value is None:
                continue
            if name == "mode" and value == "exact":
                continue
            found[name] = _plain(value)
        return found

    @classmethod
    def read(cls, value: Any) -> Filter:
        """Make a filter from its JSON form, as text or as an object."""
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as error:
                raise wrong("The filter is not JSON.") from error
        if not isinstance(value, dict):
            raise wrong("A filter is a JSON object.")
        if unknown := value.keys() - _LISTS.keys() - _SINGLE.keys():
            raise wrong(f"A filter has no part called {', '.join(sorted(unknown))}.")
        return cls(**{_PYTHON.get(name, name): part for name, part in value.items()})

    def join(self, other: Filter) -> Filter:
        """Both filters at once, as for the box and the buttons."""
        mine, more = self.json(), other.json()
        for name, value in more.items():
            if name in ("words", "identities", "fields", "tags", "has") or name.startswith(
                "exclude_"
            ):
                mine[name] = mine.get(name, []) + value
            elif mine.setdefault(name, value) != value:
                raise Problem(
                    "set_twice", f"The box and the buttons give different values for {name}."
                )
        return Filter.read(mine)


def _plain(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_plain(one) for one in value]
    if isinstance(value, datetime):
        return stamp(value)
    if isinstance(value, Exactly):
        return {"hz": value.hz, "tolerance": value.tolerance}
    if isinstance(value, Word | Who | Range | Field):
        parts = {field.name: getattr(value, field.name) for field in fields(value)}
        return {
            name: part
            for name, part in parts.items()
            if (part not in ("", None) or (name == "value" and isinstance(value, Field)))
            and not (name == "wildcard" and not part)
        }
    return value
