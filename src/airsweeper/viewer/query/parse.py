"""Read what was typed in the search box into a filter, and say how each part was read.

blue kettle            both words            "blue kettle"        the phrase
153.025  153.025 MHz   that frequency        freq:153..154        a band without its upper edge
freq:153.025~5kHz      with a tolerance      snr>=30  length<5s   numbers
type:dmr,tetra         either type           tag:wrong  has:note  the owner's edits
id:EX-101              a whole identity      opcode:4             a decoder's own field
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from difflib import get_close_matches
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

from airsweeper import packs
from airsweeper.viewer import fields as decoder
from airsweeper.viewer import ids
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import filter as parts
from airsweeper.viewer.query.filter import Filter

REFERENCE_PLAN = ContextVar[packs.BandPlan | None]("search_reference_plan", default=None)
_LONGEST = 2000
# Parentheses in older queries are part of words. Only treat them as grouping in an OR query.
_LOGIC = re.compile(r'"[^"]*"|(?<!\S)OR(?=\s|$)')
_HERTZ = {"hz": 1, "khz": 1_000, "mhz": 1_000_000, "ghz": 1_000_000_000}
_SECONDS = {"ms": Decimal("0.001"), "s": 1, "min": 60}
_DECIBELS = {"db": 1, "dbfs": 1}
_NUMBER = r"-?\d+(?:\.\d+)?"
_NAME = re.compile(r"([A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*)(:|>=|<=|=|>|<)")
# A whole number is read as hertz only where no radio identity of a common system is so large.
_BARE_HERTZ = range(20_000_000, 6_000_000_001)

_LISTS = {
    "type": ("types", "Type"),
    "kind": ("kinds", "Kind"),
    "check": ("checks", "Check"),
    "receiver": ("receivers", "Receiver"),
    "recording": ("recordings", "Recording"),
    "decoder": ("decoders", "Decoder"),
    "frame": ("frame_types", "Frame type"),
    "modulation": ("modulations", "Modulation"),
    "signal_group": ("signal_groups", "Group of signals"),
    "role": ("roles", "Role of the identity"),
    "transcript_state": ("transcript_states", "Transcript state"),
    "protection": ("protections", "Protection"),
}
_EACH = {"tag": ("tags", "Tag"), "has": ("has", "Has"), "collection": ("collections", "Collection")}
_NUMBERS: dict[str, tuple[str, str, dict[str, Any], str]] = {
    "snr": ("snr_db", "Strength", _DECIBELS, "dB"),
    "level": ("level_db", "Level", _DECIBELS, "dB"),
    "width": ("width_hz", "Width", _HERTZ, "Hz"),
    "length": ("seconds", "Length", _SECONDS, "s"),
}
_FLAGS = {"encrypted": "Encrypted", "routine": "Routine frames"}
_WORDS = {
    "text": "message text",
    "said": "transcript",
    "note": "note",
    "name": "names",
    "place": "place",
    "correction": "corrections",
}
_TIMES = ("from", "to", "on", "last")
NAMES = (
    "freq",
    "band",
    "id",
    "bbox",
    "near",
    *_LISTS,
    *_EACH,
    *_NUMBERS,
    *_FLAGS,
    *_WORDS,
    *_TIMES,
)


class Syntax(Problem):
    """What was typed cannot be read. "at" is where, as the first and the next position."""

    def __init__(self, message: str, start: int, end: int) -> None:
        super().__init__("bad_query", message)
        place: dict[str, Any] = {"at": [start, end]}
        self.body["error"] |= place


@dataclass(slots=True)
class _Part:
    start: int
    end: int  # moves on when a unit follows after a space
    name: str = ""
    sign: str = ""
    value: str = ""
    quoted: bool = False
    exclude: bool = False
    operator: str = ""

    def wrong(self, message: str) -> NoReturn:
        raise Syntax(message, self.start, self.end)


@dataclass(slots=True)
class _Reader:
    text: str
    zone: ZoneInfo
    reference_plan: packs.BandPlan | None = None
    logic: bool = False
    found: dict[str, Any] = field(default_factory=dict)
    band: dict[str, int] = field(
        default_factory=dict
    )  # from freq> and freq<, which belong together
    read: list[dict[str, Any]] = field(default_factory=list)

    def split(self) -> list[_Part]:
        found, at = [], 0
        while at < len(self.text):
            if self.text[at].isspace():
                at += 1
                continue
            start = at
            if self.logic and self.text[at] in "()":
                found.append(_Part(at, at + 1, operator=self.text[at]))
                at += 1
                continue
            exclude = self.text[at] == "-"
            if exclude:
                at += 1
            named = _NAME.match(self.text, at)
            # scheme:network:value is an identity and not a filter.
            if named and self._identity(at) and named[1] not in NAMES:
                named = None
            begin = named.end() if named else at
            quoted = self.text[begin : begin + 1] == '"'
            if quoted:
                stop = self.text.find('"', begin + 1)
                if stop < 0:
                    raise Syntax("This quote is not closed.", begin, len(self.text))
                value, at = self.text[begin + 1 : stop], stop + 1
                if at < len(self.text) and not (
                    self.text[at].isspace() or (self.logic and self.text[at] == ")")
                ):
                    raise Syntax("Put a space after the closing quote.", at, at + 1)
            else:
                at = self._stop(begin)
                value = self.text[begin:at]
                if '"' in value:
                    place = begin + value.index('"')
                    raise Syntax("A quote can only stand at the start.", place, place + 1)
            name, sign = (named[1], named[2]) if named else ("", "")
            part = _Part(
                start,
                at,
                name.lower() if name.lower() in NAMES else name,
                sign,
                value,
                quoted,
                exclude,
            )
            if self.logic and not (exclude or quoted or named) and value == "OR":
                part.operator = "OR"
            if exclude and not value:
                part.wrong("Say what the minus sign should exclude.")
            if named and not value.strip():
                part.wrong(f"Say what {name} should be.")
            found.append(part)
            at = self._unit(part)
        return found

    def _stop(self, at: int) -> int:
        while at < len(self.text) and not self.text[at].isspace():
            if self.logic and self.text[at] in "()":
                break
            at += 1
        return at

    def _identity(self, at: int) -> bool:
        word = self.text[at : self._stop(at)]
        return (
            word.count(":") == 2
            and '"' not in word
            and bool(re.fullmatch("[^:]+:[^:]*:[^:]+", word))
        )

    def _unit(self, part: _Part) -> int:
        """Join a unit that follows after a space, as in 153.025 MHz."""
        if part.quoted or part.name not in ("", "freq", *_NUMBERS):
            return part.end
        units = _NUMBERS[part.name][2] if part.name in _NUMBERS else _HERTZ
        end = r"(?=\s|\)|$)" if self.logic else r"(?!\S)"
        after = re.compile(rf"\s+({'|'.join(units)}){end}", re.IGNORECASE).match(
            self.text, part.end
        )
        if after and re.search(r"\d$", part.value):
            part.value += after[1]
            part.end = after.end()
        return part.end

    def put(self, part: _Part, name: str, value: Any, says: str) -> None:
        """Add one piece, checked by the filter itself, and say how it was read."""
        if name == "words" and not part.quoted and any(c in part.value for c in "*?"):
            value[0]["wildcard"] = True
        if part.exclude:
            if name not in parts.NEGATED:
                part.wrong(f"A minus sign cannot exclude {part.name}.")
            name = f"exclude_{name}"
            says = f"Not {says}"
        try:
            if name != "roles":  # a role is checked with its identity at the end
                Filter.read({name: value})
        except Problem as error:
            part.wrong(str(error))
        if isinstance(value, list):
            self.found.setdefault(name, []).extend(value)
        elif isinstance(value, dict) and name != "relative":
            now = self.found.setdefault(name, {})
            for side in ({"low", "above"}, {"high", "upto"}):
                if side & now.keys() and side & value.keys():
                    part.wrong("This edge is given twice.")
            now |= value
        elif self.found.setdefault(name, value) != value:
            part.wrong("This is given twice with different values.")
        self.say(part, says, {name: value})

    def say(self, part: _Part, says: str, made: dict[str, Any]) -> None:
        text = self.text[part.start : part.end]
        self.read.append({"text": text, "at": [part.start, part.end], "says": says, "filter": made})

    def part(self, part: _Part) -> None:
        if not part.name:
            self.bare(part)
        elif part.name == "freq":
            self.frequency(part)
        elif part.name in _NUMBERS:
            self.number(part)
        elif part.name == "audio_peak_dbfs" or part.name.startswith("field."):
            self.field(part)
        elif part.name.startswith("reading."):
            self.reading(part)
        elif part.sign not in (":", "="):
            part.wrong(
                f"Only {part.name}: works here. Numbers are {', '.join(('freq', *_NUMBERS))}."
            )
        elif part.name == "band":
            self.named_band(part)
        elif part.name in ("bbox", "near"):
            try:
                area = [float(number) for number in part.value.split(",")]
            except ValueError:
                part.wrong(f"Use comma-separated numbers for {part.name}.")
            self.put(part, part.name, tuple(area), f"{part.name}: {part.value}")
        elif part.name in _LISTS:
            name, says = _LISTS[part.name]
            values = [part.value] if part.quoted else part.value.split(",")
            if name == "kinds":
                values = [value.removesuffix("s") for value in values]
            self.put(part, name, values, f"{says}: {' or '.join(values)}")
        elif part.name in _EACH:
            name, says = _EACH[part.name]
            self.put(part, name, [part.value], f"{says}: {part.value}")
        elif part.name in _FLAGS:
            value = {"yes": True, "true": True, "no": False, "false": False}.get(part.value.lower())
            if value is None:
                part.wrong(f"{part.name} is yes or no.")
            self.put(part, part.name, value, f"{_FLAGS[part.name]}: {'yes' if value else 'no'}")
        elif part.name in _WORDS:
            word = {"text": part.value, "place": part.name}
            self.put(part, "words", [word], f"{part.value} in the {_WORDS[part.name]}")
        elif part.name in _TIMES:
            self.time(part)
        elif part.name == "id":
            self.who(part)
        else:
            self.field(part)

    def bare(self, part: _Part) -> None:
        text = part.value
        if part.quoted:
            self.put(
                part,
                "words",
                [{"text": text}],
                f"The phrase {text}" if " " in text else f"The word {text}",
            )
            return
        if text in ("OR", "NOT", "AND"):
            part.wrong(
                f"{text} does nothing here. All words must fit. Use quotes to search for it."
            )
        if part.exclude:
            self.put(part, "words", [{"text": text}], f"the word {text}")
            return
        whole = re.fullmatch(r"\d+", text) and int(text) in _BARE_HERTZ
        if whole or re.fullmatch(rf"\d+\.\d+|\d+(\.\d+)?({'|'.join(_HERTZ)})", text, re.IGNORECASE):
            self.frequency(part)
        elif self._identity(part.start):
            self.who(part)
        else:
            self.put(part, "words", [{"text": text}], f"The word {text}")

    def who(self, part: _Part) -> None:
        full = not part.quoted and re.fullmatch("[^:]+:[^:]*:[^:]+", part.value)
        if full:
            try:
                name = ids.Identity.parse(part.value).value
            except Problem as error:
                part.wrong(str(error))
            self.put(part, "identities", [{"id": part.value}], f"The identity {name} on one system")
        else:
            says = f"The identity {part.value} on any system"
            self.put(part, "identities", [{"value": part.value}], says)

    def field(self, part: _Part) -> None:
        name = part.name.removeprefix("field.")
        if name == part.name and name not in decoder.KNOWN:
            near = get_close_matches(name.lower(), [*NAMES, *decoder.KNOWN], 1)
            hint = f" Did you mean {near[0]}?" if near else " Use quotes to search for this text."
            part.wrong(f"There is no filter called {name}.{hint}")
        predicate: dict[str, Any] = {"name": name, "value": part.value}
        says = f"The field {name} is {part.value}"
        if part.sign not in (":", "="):
            if part.quoted or not re.fullmatch(_NUMBER, part.value):
                part.wrong("Compare a field with a number, such as field.temperature>=20.")
            value = float(part.value) if "." in part.value else int(part.value)
            predicate.update(value=value, op=part.sign)
            says = f"{name} {part.sign} {part.value}"
        self.put(part, "fields", [predicate], says)

    def reading(self, part: _Part) -> None:
        name = part.name.removeprefix("reading.")
        if not name or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}(\.[A-Za-z0-9_-]{1,60}){0,5}", name):
            part.wrong("A reading has a name such as temperature_C.")
        if part.quoted or not re.fullmatch(_NUMBER, part.value):
            part.wrong("Write a reading value as a number, such as reading.temperature>=20.")
        value = float(part.value) if "." in part.value else int(part.value)
        predicate: dict[str, Any] = {"name": name, "value": value}
        says = f"The reading {name} is {part.value}"
        if part.sign not in (":", "="):
            predicate["op"] = part.sign
            says = f"{name} {part.sign} {part.value}"
        self.put(part, "readings", [predicate], says)

    def named_band(self, part: _Part) -> None:
        plan = self.reference_plan if self.reference_plan is not None else packs.bandplan("generic")
        name = part.value.strip().casefold()
        ranges = [
            {"low": band.low_hz, "high": band.high_hz}
            for band in plan.bands
            if band.name.casefold() == name
        ]
        if not ranges:
            part.wrong(f"There is no band called {part.value} in this reference plan.")
        self.put(part, "band_ranges", ranges, f"Band: {part.value}")

    def hertz(self, part: _Part, text: str, unit: str = "") -> int:
        found = re.fullmatch(rf"({_NUMBER})({'|'.join(_HERTZ)})?", text, re.IGNORECASE)
        if not found:
            part.wrong("Write a frequency such as 153.025, 153.025 MHz or 153025000.")
        number, unit = Decimal(found[1]), (found[2] or unit).lower()
        if not unit:
            if "." in found[1] or number < 10_000:
                unit = "mhz"
            elif number >= 1_000_000:
                unit = "hz"
            else:
                part.wrong("Add MHz, kHz or Hz to this number.")
        hertz = number * _HERTZ[unit]
        if hertz != int(hertz):
            part.wrong("A frequency has no parts smaller than 1 Hz.")
        return int(hertz)

    def frequency(self, part: _Part) -> None:
        if part.exclude:
            part.wrong("A minus sign cannot exclude freq.")
        text, sign = part.value, part.sign
        if sign in (">", "<", ">=", "<="):
            key = {">=": "low", ">": "above", "<": "high", "<=": "upto"}[sign]
            hertz = self.hertz(part, text)
            side = {"low", "above"} if ">" in sign else {"high", "upto"}
            if side & self.band.keys():
                part.wrong("This edge is given twice.")
            self.band[key] = hertz
            self.say(
                part,
                f"Frequency {_EDGES[key]} {_megahertz(hertz)}",
                {"frequencies": [{key: hertz}]},
            )
            return
        for one in text.split(","):
            centre, mark, tolerance = re.sub(r"\+-|\+/-|±", "~", one).partition("~")
            edges = re.fullmatch(
                r"(\d[\d.]*?[a-z]*)(?:\.\.|-)(\d+(?:\.\d+)?[a-z]*)", centre, re.IGNORECASE
            )
            if edges and not mark:
                last = re.search("[a-z]+$", edges[2], re.IGNORECASE)
                low = self.hertz(part, edges[1], last[0] if last else "")
                high = self.hertz(part, edges[2])
                says = f"Frequency from {_megahertz(low)} up to, but without, {_megahertz(high)}"
                self.put(part, "frequencies", [{"low": low, "high": high}], says)
                continue
            exact = {"hz": self.hertz(part, centre), "tolerance": 0}
            says = f"Frequency {_megahertz(exact['hz'])}"
            if mark:
                exact["tolerance"] = self.hertz(part, tolerance)
                says += f", with {_kilohertz(exact['tolerance'])} on both sides"
            self.put(part, "frequencies", [exact], says)

    def number(self, part: _Part) -> None:
        name, says, units, shown = _NUMBERS[part.name]
        ends = part.value.split("..") if part.sign in (":", "=") else [part.value]
        read = [
            re.fullmatch(rf"({_NUMBER})({'|'.join(units)})?", end, re.IGNORECASE) if end else None
            for end in ends
        ]
        if (
            len(ends) > 2
            or not any(read)
            or any(end and not one for end, one in zip(ends, read, strict=True))
        ):
            part.wrong(f"Write a number or a range, such as {part.name}>=30 or {part.name}:20..30.")
        last = next((one[2] for one in reversed(read) if one and one[2]), None)
        values = [
            float(Decimal(one[1]) * units[(one[2] or last or shown).lower()]) if one else None
            for one in read
        ]
        if len(values) == 2:
            edges = {k: v for k, v in zip(("low", "high"), values, strict=True) if v is not None}
        elif part.sign in (":", "="):
            edges = {"low": values[0], "upto": values[0]}
        else:
            edges = {{">=": "low", ">": "above", "<": "high", "<=": "upto"}[part.sign]: values[0]}
        if len(edges) == 2 and len(values) == 1:
            text = f"exactly {values[0]:g} {shown}"
        else:
            text = " and ".join(f"{_EDGES[key]} {value:g} {shown}" for key, value in edges.items())
        self.put(part, name, edges, f"{says} {text}")

    def time(self, part: _Part) -> None:
        value = part.value.lower()
        if (
            part.name == "last"
            or (part.name == "on" and value in ("today", "yesterday"))
            or (part.name == "from" and value.startswith("-"))
        ):
            relative = {
                "key": part.name,
                "value": value[1:] if part.name == "from" else value,
                "zone": self.zone.key,
            }
            self.put(part, "relative", relative, f"Time: {part.name}:{part.value}")
            return
        day = re.fullmatch(r"\d{4}-\d\d-\d\d", part.value)
        try:
            when = (
                datetime.combine(date.fromisoformat(part.value), time())
                if day
                else datetime.fromisoformat(part.value)
            )
            moments = [when, when + timedelta(days=1)] if part.name == "on" and day else [when]
            local = [one if one.tzinfo else one.replace(tzinfo=self.zone) for one in moments]
            made = [stamp(one.astimezone(UTC)) for one in local]
        except ValueError, OverflowError:
            part.wrong("Write a time such as 2025-01-31 or 2025-01-31T20:00.")
        if part.name == "on" and not day:
            part.wrong("Write a day such as on:2025-01-31.")
        shown = [f"{one:%Y-%m-%d %H:%M %Z}" for one in local]
        if part.name == "on":
            self.put(part, "from", made[0], f"From {shown[0]}")
            self.put(part, "to", made[1], f"Before {shown[1]}")
        elif part.name == "from":
            self.put(part, "from", made[0], f"From {shown[0]}")
        else:
            self.put(part, "to", made[0], f"Before {shown[0]}")


_EDGES = {"low": "from", "above": "above", "high": "below", "upto": "up to"}


def _plain(number: Decimal) -> str:
    text = f"{number:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _megahertz(hertz: int) -> str:
    return f"{_plain(Decimal(hertz) / 1_000_000)} MHz"


def _kilohertz(hertz: int) -> str:
    return f"{_plain(Decimal(hertz) / 1_000)} kHz"


def _logic_filter(reader: _Reader, pieces: list[_Part]) -> dict[str, Any]:
    """Read bounded boolean groups without distributing them or merging their filter keys."""
    at, total = 0, 0

    def group(depth: int) -> dict[str, Any]:
        nonlocal at, total
        choices: list[dict[str, Any]] = []
        current: list[_Part] = []
        groups: list[dict[str, Any]] = []
        start = pieces[at - 1] if depth else pieces[0]
        total += 1
        if depth > parts.MAX_LOGIC_DEPTH or total > 16:
            start.wrong(f"Use up to 16 groups, nested up to {parts.MAX_LOGIC_DEPTH} deep.")

        def branch() -> dict[str, Any]:
            clause = _Reader(reader.text, reader.zone, reader.reference_plan, read=reader.read)
            own = _conjunction(clause, current).json()
            if len(groups) == 1 and (not own or groups[0].keys() == {"any_of"}):
                return own | groups[0]
            if groups:
                own["all_of"] = groups.copy()
            return own

        while at < len(pieces):
            part = pieces[at]
            if part.operator == ")":
                if not depth:
                    part.wrong("There is no opening parenthesis for this group.")
                break
            at += 1
            if part.operator == "OR":
                if not current and not groups:
                    part.wrong("Give a search on both sides of OR.")
                choices.append(branch())
                current.clear()
                groups.clear()
                if len(choices) >= parts.MAX_ALTERNATIVES:
                    part.wrong(f"A search takes up to {parts.MAX_ALTERNATIVES} alternatives.")
            elif part.operator == "(":
                groups.append(group(depth + 1))
                at += 1  # closing parenthesis
            else:
                current.append(part)
        if depth and at == len(pieces):
            start.wrong("This parenthesis is not closed.")
        if not current and not groups:
            pieces[max(0, at - 1)].wrong("Give a search inside the group and on both sides of OR.")
        last = branch()
        return {"any_of": [*choices, last]} if choices else last

    return group(0)


def _conjunction(reader: _Reader, pieces: list[_Part], mode: str = "exact") -> Filter:
    for piece in pieces:
        reader.part(piece)
    found = reader.found | {"mode": mode}
    if reader.band:
        found["frequencies"] = [*found.get("frequencies", []), dict(reader.band)]
    try:
        return Filter.read(found)
    except Problem as error:
        if not pieces:
            raise
        # Two parts do not go together. Point at the ones that can be the reason.
        names = (
            {"role"}
            if reader.found.get("roles") and not reader.found.get("identities")
            else {"from", "to", "on", "last", "freq", *_NUMBERS}
        )
        about = [piece for piece in pieces if piece.name in names] or pieces
        raise Syntax(str(error), about[0].start, about[-1].end) from error


def parse(
    text: str,
    zone: str = "Europe/London",
    mode: str = "exact",
    *,
    reference_plan: packs.BandPlan | None = None,
) -> tuple[Filter, list[dict[str, Any]]]:
    """The filter, and for each part of the text its place, its meaning and what it added."""
    if len(text) > _LONGEST:
        raise Syntax(f"A search has up to {_LONGEST} characters.", _LONGEST, len(text))
    try:
        local = ZoneInfo(zone)
    except (ValueError, OSError, KeyError) as error:
        raise Problem("bad_zone", "zone must be a time zone, such as Europe/London.") from error
    logic = any(found[0] == "OR" for found in _LOGIC.finditer(text))
    reader = _Reader(text, local, reference_plan or REFERENCE_PLAN.get(), logic)
    pieces = reader.split()
    if not logic:
        return _conjunction(reader, pieces, mode), reader.read
    found = _logic_filter(reader, pieces)
    try:
        given = Filter.read(found | {"mode": mode})
    except Problem as error:
        raise Syntax(str(error), pieces[0].start, pieces[-1].end) from error
    return given, sorted(reader.read, key=lambda one: one["at"])


assert set(_WORDS) <= set(parts.PLACES)
