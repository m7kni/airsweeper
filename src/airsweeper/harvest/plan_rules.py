"""Check operator rules and apply them to one recording's channel choices."""

import tomllib
from pathlib import Path

from airsweeper import dvbt2_l1
from airsweeper.slicing import DME_MARGIN_HZ, MODE_S, dme_channels

from . import parse
from .decode import EXTRA, registry
from .mobile import MIN_WIDTH
from .stream import Tuning

_MAX_WINDOWS = 256
_TV_WIDTH = 8_000_000
# The 8 MHz UHF channel grid in the UK band plan, not a transmitter list.
_TV_CENTRES = range(474_000_000, 694_000_000, _TV_WIDTH)
_NATIVE_WIDTHS = {
    "packet-ads-b": 2 * MODE_S.margin_hz,
    "packet-mode-s": 2 * MODE_S.margin_hz,
    "packet-acars": 12_500,
    "packet-vdl2": 25_000,
    "packet-dme": 2 * DME_MARGIN_HZ,
    "packet-dsc-vhf": 16_000,
    "packet-ax25": 16_000,
    "listen-aprs": 16_000,
    "listen-wefax": 4_000,
    "packet-slotted-fsk": 22_000,
    "packet-repeated-block-fsk": 49_000,
    "gen2-query": 500_000,
    "dvbt-tps": _TV_WIDTH,
    "dvbt2-l1": _TV_WIDTH,
}
_NAV_WIDTHS = {"vor": 23_000, "ils": 5_000, "ndb": 4_000}
_NDB_CENTRES = range(190_000, 1_750_001, 10_000)
_NATIVE_RATES = {
    "packet-ads-b": 2_000_000,
    "packet-mode-s": 2_000_000,
    "packet-dme": 2_000_000,
    "gen2-query": 2_000_000,
    "dvbt-tps": _TV_WIDTH,
    "dvbt2-l1": _TV_WIDTH,
    "listen-wefax": 12_000,
    "packet-slotted-fsk": 25_000,
    "packet-repeated-block-fsk": 50_000,
}
_FINDING_RATES = {"dvbt2-l1": dvbt2_l1.MIN_RATE}
# Known allocations only. Select the reader explicitly to try an allocation with
# no matching scan result. Other regional channels can be given in the rules file.
_FIXED = {
    "packet-ads-b": (MODE_S.hz,),
    "packet-mode-s": (MODE_S.hz,),
    "packet-acars": (131_525_000, 131_725_000, 131_825_000),
    "packet-vdl2": range(136_700_000, 137_000_000, 25_000),
    "packet-dsc-vhf": (156_525_000,),
    "packet-ax25": (144_390_000, 144_800_000),
    "listen-aprs": (144_390_000, 144_800_000),
    "packet-wmbus": (868_300_000, 868_950_000),  # S1 and T1/C1
    "gen2-query": (865_700_000, 866_300_000, 866_900_000, 867_500_000),
    "dvbt-tps": _TV_CENTRES,
    "dvbt2-l1": _TV_CENTRES,
}
# An ordinary plan tries these fixed allocations even when the scan is quiet.
# Parked AIS, ACARS, VDL2 and ADS-B/Mode S stay explicit-only.
AUTO_NATIVE = frozenset(
    {
        "packet-dsc-vhf",
        "packet-ax25",
        "listen-aprs",
        "packet-wmbus",
        "gen2-query",
        "packet-nav-ident",
        "dvbt-tps",
        "dvbt2-l1",
    }
)


def native_minimum(name):
    """Minimum sample rate for a fixed native automatic allocation."""
    return _NATIVE_RATES.get(name, 0)


def finding_minimum(name):
    """Minimum sample rate for a reader channel created from a scan finding."""
    return _FINDING_RATES.get(name, native_minimum(name))


def _native_width(name, hz):
    if name == "packet-wmbus":
        if abs(hz - 868_300_000) <= 100_000:
            return 240_000  # S1 is narrower than T1/C1.
        if abs(hz - 868_950_000) <= 100_000:
            return 500_000
    return _NATIVE_WIDTHS.get(name, 0)


def finding_tunings(kind, name, hz, width):
    """Give native readers enough passband even when the scan saw only part of a signal."""
    if name == "dvbt-tps":
        # A wide finding may cover several multiplexes. Never read them as one
        # tuning: the signalling search reports only its first checked result.
        tiles = [
            Tuning(centre, _TV_WIDTH)
            for centre in _TV_CENTRES
            if 2 * abs(centre - hz) < max(width, _TV_WIDTH)
        ]
        return tiles or [Tuning(hz, _TV_WIDTH)]
    if name == "dvbt2-l1":
        # Keep the detected multiplex passband. The reader searches the
        # supported widths and rates for itself.
        return [Tuning(hz, width)]
    if kind == "ssb-voice" and name in {"listen-usb", "listen-lsb"}:
        # The analogue reader expects a suppressed-carrier dial and selects one
        # sideband around it. Keep the whole occupied passband on that side.
        offset = max(1650, width // 2 + 150)
        dial = hz - offset if name == "listen-usb" else hz + offset
        return [Tuning(dial, width + 2 * offset)]
    if name == "packet-nav-ident":
        width = max(width, _NAV_WIDTHS.get(kind, 0))
    elif name == "packet-ax25" and kind == "ax25-9600":
        width = max(width, 20_000)
    else:
        width = max(width, _native_width(name, hz))
    if name in {"packet-ads-b", "packet-mode-s"} and abs(hz - MODE_S.hz) <= MODE_S.margin_hz:
        hz = MODE_S.hz
    return [Tuning(hz, width)]


def add_native(meta, selected, choices, note):
    """Try fixed allocations for selected readers, or the default set on a quiet scan."""
    usable = min(meta.usable_hz or meta.rate_hz, meta.rate_hz)
    for name in sorted(set(selected or AUTO_NATIVE)):
        if meta.rate_hz < native_minimum(name):
            continue
        if name == "packet-dme":
            tunings = [
                Tuning(mhz * 1_000_000, _NATIVE_WIDTHS[name])
                for mhz in dme_channels(meta.centre_hz, usable)
            ]
        elif name == "packet-nav-ident":
            # ICAO Annex 10: shared VOR/localiser raster below 112 MHz.
            tunings = [
                Tuning(
                    hz,
                    _NAV_WIDTHS["ils" if hz < 112_000_000 and hz % 200_000 >= 100_000 else "vor"],
                )
                for hz in range(108_000_000, 118_000_000, 50_000)
            ]
            # LF/MF NDB channels are 10 kHz apart; also try the recording centre
            # when it sits in the band, since stations need not share one raster.
            centres = set(_NDB_CENTRES)
            if 190_000 <= meta.centre_hz <= 1_750_000:
                centres.add(meta.centre_hz)
            tunings.extend(Tuning(hz, _NAV_WIDTHS["ndb"]) for hz in sorted(centres))
        else:
            tunings = [Tuning(hz, _native_width(name, hz)) for hz in _FIXED.get(name, ())]
        for tune in tunings:
            key = tune.centre, name
            if key not in choices and tune.covered(meta):
                choices[key] = tune.width, None
                note(f"allocation: added {tune.centre}:{tune.width}:{name}")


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
