"""Check operator rules and apply them to one recording's channel choices."""

import tomllib
from pathlib import Path

from . import parse
from .decode import EXTRA, registry
from .mobile import MIN_WIDTH
from .stream import Tuning

_MAX_WINDOWS = 256


class RuleError(ValueError):
    """A rules error without private file names or unvalidated values."""


def _positive(value):
    return type(value) is int and value > 0


def _check(rule, number):
    label = f"Rule {number}"
    if not isinstance(rule, dict) or rule.get("kind") not in ("channel", "mobile", "exclude"):
        raise RuleError(f"{label}: expected kind channel, mobile or exclude")
    kind = rule["kind"]
    reader = rule.get("reader")
    if not isinstance(reader, str) or (reader not in registry() and reader not in EXTRA):
        raise RuleError(f"{label}: unknown channel reader")
    fields = rule.keys() - {"kind", "reader"}
    if kind == "channel":
        if fields != {"centre_hz", "width_hz"} or not all(_positive(rule[k]) for k in fields):
            raise RuleError(f"{label}: expected positive integer centre_hz and width_hz")
        try:
            parse([f"{rule['centre_hz']}:{rule['width_hz']}:{reader}"])
        except ValueError as error:
            raise RuleError(f"{label}: {error}") from error
    elif kind == "mobile":
        if reader not in MIN_WIDTH:
            raise RuleError(f"{label}: mobile requires metadata-lte or metadata-nr")
        if fields != {"width_hz", "step_hz"} or not all(_positive(rule[k]) for k in fields):
            raise RuleError(f"{label}: expected positive integer width_hz and step_hz")
        width = rule["width_hz"]
        if width < MIN_WIDTH[reader] or width % 1000 or rule["step_hz"] > width:
            raise RuleError(f"{label}: use a supported whole-kHz width and a step no wider than it")
    elif fields and (
        fields != {"low_hz", "high_hz"}
        or not all(_positive(rule[k]) for k in fields)
        or rule["low_hz"] > rule["high_hz"]
    ):
        raise RuleError(f"{label}: give both low_hz and high_hz in increasing order, or neither")
    return dict(sorted(rule.items()))


def read(path: Path) -> list[dict]:
    """Load checked TOML rules in the order that will be saved in the plan."""
    try:
        with path.open("rb") as source:
            doc = tomllib.load(source)
    except (OSError, ValueError) as error:
        raise RuleError("cannot read rules file; expected valid UTF-8 TOML") from error
    if doc.keys() != {"rules"} or not isinstance(doc["rules"], list):
        raise RuleError("expected only a rules list (use [[rules]] tables)")
    return [_check(rule, number) for number, rule in enumerate(doc["rules"], 1)]


def _mobile(meta, rule, label):
    usable = min(meta.usable_hz or meta.rate_hz, meta.rate_hz)
    width = min(rule["width_hz"], usable)
    if width < MIN_WIDTH[rule["reader"]]:
        return []
    room = (usable - width) // 2
    first, last = max(1, meta.centre_hz - room), meta.centre_hz + room
    if first > last:
        return []
    step = rule["step_hz"]
    if (last - first + step - 1) // step + 1 > _MAX_WINDOWS:
        raise RuleError(f"{label}: more than {_MAX_WINDOWS} mobile channels; increase step_hz")
    # The interval left after the last full step can be shorter than the step.
    return [Tuning(hz, width) for hz in (*range(first, last, step), last)]


def add(rules, meta, choices, note):
    """Apply fixed and mobile additions before explicit CLI channels."""
    for number, rule in enumerate(rules, 1):
        kind, reader = rule["kind"], rule["reader"]
        label = f"Rule {number} ({kind})"
        if kind == "exclude":
            continue
        if kind == "channel":
            tune = Tuning(rule["centre_hz"], rule["width_hz"])
            if not tune.covered(meta):
                note(f"{label}: {tune.centre}:{tune.width}:{reader} outside usable recording")
                continue
            tunings = [tune]
        else:
            tunings = _mobile(meta, rule, label)
            if not tunings:
                note(f"{label}: unusable band for {reader}")
        for tune in tunings:
            key = tune.centre, reader
            previous = choices.get(key)
            action = (
                "added"
                if previous is None
                else "kept"
                if previous[0] == tune.width
                else "replaced with"
            )
            choices[key] = tune.width, None
            note(f"{label}: {action} {tune.centre}:{tune.width}:{reader}")


def exclude(rules, choices, note):
    """Remove matching readers after all additions, including manual channels."""
    for number, rule in enumerate(rules, 1):
        if rule["kind"] != "exclude":
            continue
        reader = rule["reader"]
        label = f"Rule {number} (exclude)"
        removed = False
        for (hz, name), (width, _) in sorted(choices.items()):
            if name != reader:
                continue
            if "low_hz" in rule and not (
                2 * rule["low_hz"] <= 2 * hz + width and 2 * rule["high_hz"] >= 2 * hz - width
            ):
                continue
            del choices[hz, name]
            note(f"{label}: removed {hz}:{width}:{reader}")
            removed = True
        if not removed:
            note(f"{label}: no matching {reader} channels")
