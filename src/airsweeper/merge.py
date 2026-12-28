"""Step 8: join observations of the same thing into signals, and group the unknown ones.

Signals and groups are derived data. They are worked out again from all observations, in frequency order, so the result
does not depend on the order in which recordings were analysed. A signal keeps its id when it is still the same one.
"""

from __future__ import annotations

import heapq
import itertools
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from airsweeper.model import Certainty
from airsweeper.naming import shown_as
from airsweeper.taxonomy import Taxonomy, load

NEAR_HZ = 1500
NEAR_SHARE = 0.25
CLOCK_PPM = 15
WIDTH_RATIO = 2.0
WIDE_GAP_HZ = 200_000


@dataclass(slots=True)
class _Group:
    observations: list[sqlite3.Row] = field(default_factory=list)
    centre: float = 0.0
    width: float = 0.0
    low: int = 0
    high: int = 0
    wide_limit: float = float("inf")

    mixed_names: bool = False
    radios: set[int] = field(default_factory=set)
    narrower: list[int] = field(default_factory=list)
    wider: list[int] = field(default_factory=list)

    def add(self, row: sqlite3.Row) -> None:
        self.observations.append(row)
        if row["type"] != self.observations[0]["type"]:
            self.mixed_names = True
        # Input is sorted by centre, not width. Index the middle pair directly
        # and maintain the width median in two heaps in O(log n) per visit.
        n = len(self.observations)
        self.centre = (
            self.observations[(n - 1) // 2]["centre_hz"] + self.observations[n // 2]["centre_hz"]
        ) / 2
        width = row["high_hz"] - row["low_hz"]
        if n % 2:
            heapq.heappush_max(self.narrower, heapq.heappushpop(self.wider, width))
            self.width = self.narrower[0]
        else:
            heapq.heappush(self.wider, heapq.heappushpop_max(self.narrower, width))
            self.width = (self.narrower[0] + self.wider[0]) / 2
        self.low = min(self.low or row["low_hz"], row["low_hz"])
        self.high = max(self.high, row["high_hz"])


def _near(width: float) -> float:
    return max(NEAR_HZ, NEAR_SHARE * max(width, 1.0))


def _similar_width(width: float, other_width: float) -> bool:
    small, large = sorted((max(width, 1.0), max(other_width, 1.0)))
    # The measured width of a very narrow signal depends mostly on how strong it was.
    return large <= WIDTH_RATIO * small or large <= 6000


def same(centre: float, width: float, other_centre: float, other_width: float) -> bool:
    """The rule for "the same signal heard again"."""
    return abs(centre - other_centre) <= _near(min(width, other_width)) and _similar_width(
        width, other_width
    )


def _narrow_match(group: _Group, row: sqlite3.Row) -> bool:
    first = group.observations[0]
    # One or two lines cannot be matched by comb spacing. Keep their
    # aggregate separate from a radio on the same channel.
    if bool(row["teeth"]) != bool(first["teeth"]):
        return False
    centre, width = row["centre_hz"], row["high_hz"] - row["low_hz"]
    # Repeats near one end can move even the full median. Bound the spread
    # from the lowest centre, independently of the visit count.
    near = _near(min(width, group.width))
    span = centre - first["centre_hz"]
    return span <= 2 * near and same(centre, width, group.centre, group.width)


def _join_clocks(groups: list[_Group]) -> list[_Group]:
    """Give ordinary matches priority. A radio that saw both groups rules out clock drift."""
    joined: list[_Group] = []
    for group in groups:
        first = group.observations[0]
        if not group.radios or group.mixed_names or first["teeth"]:
            joined.append(group)
            continue
        highest = group.observations[-1]["centre_hz"]
        clock = round(highest * CLOCK_PPM / 1_000_000)
        best: tuple[float, _Group] | None = None
        for prior in reversed(joined[-60:]):
            start = prior.observations[0]
            if highest - start["centre_hz"] > clock:
                break  # Earlier groups start even further away.
            # Overlapping groups already failed ordinary matching. Only append
            # disjoint ranges, keeping observations sorted for the median.
            if prior.observations[-1]["centre_hz"] >= first["centre_hz"]:
                continue
            if prior.mixed_names or start["teeth"] or start["type"] != first["type"]:
                continue
            if not prior.radios or not prior.radios.isdisjoint(group.radios):
                continue
            if not _similar_width(group.width, prior.width):
                continue
            away = group.centre - prior.centre
            if best is None or away < best[0]:
                best = (away, prior)
        if best is None:
            joined.append(group)
        else:
            target = best[1]
            target.radios.update(group.radios)
            for row in group.observations:
                target.add(row)
    return joined


def _spacing(row: sqlite3.Row) -> float:
    teeth = json.loads(row["teeth"])
    return (teeth[-1] - teeth[0]) / max(1, round((teeth[-1] - teeth[0]) / _step(teeth)))


def _step(teeth: list[int]) -> float:
    return median(b - a for a, b in itertools.pairwise(teeth)) or 1.0


def _elsewhere(row: sqlite3.Row, group: _Group) -> bool:
    """Whether a hopper is another system: the lines of a comb go on past a recording, but a hopper has its own range."""
    if row["type"] != "hopping":
        return False
    shared = min(group.high, row["high_hz"]) - max(group.low, row["low_hz"])
    return shared < 0.5 * min(group.high - group.low, row["high_hz"] - row["low_hz"])


def _wide_piece(row: sqlite3.Row, group: _Group, general: bool) -> bool:
    """Whether measured pieces of the same type meet across slices."""
    if row["certainty"] < Certainty.MEASURED or row["low_hz"] > group.high + WIDE_GAP_HZ:
        return False
    for prior in reversed(group.observations):
        if prior["type"] != row["type"] or prior["certainty"] < Certainty.MEASURED:
            continue
        if row["low_hz"] > prior["high_hz"] + WIDE_GAP_HZ:
            continue
        if not general and row["low_hz"] < prior["high_hz"]:
            return True
        # A small gap alone could be the guard band between complete channels.
        if (
            prior["slice_high"] < row["slice_high"]
            and prior["slice_low"] < row["slice_low"]
            and abs(prior["high_hz"] - prior["slice_high"]) <= WIDE_GAP_HZ
            and abs(row["low_hz"] - row["slice_low"]) <= WIDE_GAP_HZ
        ):
            return True
    return False


def cluster(rows: list[sqlite3.Row], taxonomy: Taxonomy) -> list[_Group]:
    narrow: list[_Group] = []
    wide: list[_Group] = []
    pending: list[sqlite3.Row] = []
    combs: list[tuple[str, float, _Group]] = []

    def by_frequency(
        row: sqlite3.Row,
    ) -> tuple[int, str, int, int, str, int, str, int]:
        # Resolve shape and name ties before storage ids. Receiver identity
        # only matters once all ordinary matches have been assigned.
        return (
            row["centre_hz"],
            row["start"],
            row["low_hz"],
            row["high_hz"],
            row["type"] or "",
            -row["certainty"] if has_certainty else 0,
            row["teeth"] or "",
            row["id"],
        )

    # A sqlite3.Row iterates over values. Narrow projections can omit
    # certainty and the receiver, in which case no clock correction applies.
    columns = rows[0].keys() if rows else []
    has_certainty = "certainty" in columns
    has_radio = "radio" in columns
    for row in sorted(rows, key=by_frequency):
        kind = row["type"]
        if row["teeth"] and len(json.loads(row["teeth"])) > 2:
            spacing = _spacing(row)
            for other, step, group in combs:
                near = abs(step - spacing) <= 0.005 * spacing
                near = near and abs(group.centre - row["centre_hz"]) < 5e6
                if other == kind and near and not _elsewhere(row, group):
                    group.add(row)
                    break
            else:
                combs.append((kind, spacing, _Group()))
                combs[-1][2].add(row)
            continue
        centre, width = row["centre_hz"], row["high_hz"] - row["low_hz"]
        if kind and taxonomy[kind].wide:
            spec = taxonomy[kind]
            limit = 1.15 * (spec.widths_hz or (0, 10_000_000))[1]
            match: tuple[bool, float, _Group] | None = None
            for group in wide:
                low, high = min(group.low, row["low_hz"]), max(group.high, row["high_hz"])
                if high - low > min(limit, group.wide_limit):
                    continue
                away = abs(centre - group.centre)
                # A different name can still describe the same span, not the one next to it.
                coincident = away < 0.5 * max(width, group.width)
                if not coincident and not _wide_piece(row, group, spec.general):
                    continue
                if match is None or (not coincident, away) < match[:2]:
                    match = (not coincident, away, group)
            if match is None:
                group = _Group()
                wide.append(group)
            else:
                group = match[2]
            group.add(row)
            group.wide_limit = min(group.wide_limit, limit)
            continue
        pending.append(row)

    # Only wide names establish channels. Match other visits against those
    # fixed centres and widths, so weak visits cannot walk to a neighbour.
    anchors = sorted((group.centre, i) for i, group in enumerate(wide))
    additions: dict[int, _Group] = {}
    for row in pending:
        centre, width = row["centre_hz"], row["high_hz"] - row["low_hz"]
        reach = _near(width)
        if anchors and not row["teeth"] and row["type"] not in ("comb-steady", "comb-pulsed"):
            left = bisect_left(anchors, (centre - reach, -1))
            right = bisect_right(anchors, (centre + reach, len(wide)))
            nearest: tuple[float, int] | None = None
            for frequency, index in anchors[left:right]:
                group = wide[index]
                if not same(centre, width, frequency, group.width):
                    continue
                low, high = min(group.low, row["low_hz"]), max(group.high, row["high_hz"])
                if index in additions:
                    low = min(low, additions[index].low)
                    high = max(high, additions[index].high)
                if high - low > group.wide_limit:
                    continue
                candidate = (abs(centre - frequency), index)
                if nearest is None or candidate < nearest:
                    nearest = candidate
            if nearest is not None:
                index = nearest[1]
                if index not in additions:
                    additions[index] = _Group()
                additions[index].add(row)
                continue
        best = None
        for group in reversed(narrow[-60:]):
            away = abs(group.centre - centre)
            if away > reach or (best is not None and away >= best[0]):
                continue
            if _narrow_match(group, row):
                best = (away, group)
        if best:
            group = best[1]
        else:
            group = _Group()
            narrow.append(group)
        if has_radio and row["radio"] is not None:
            group.radios.add(row["radio"])
        group.add(row)
    # Group.add needs frequency order to maintain the centre median.
    for index, extra in additions.items():
        original = wide[index]
        combined = _Group(wide_limit=original.wide_limit)
        for row in heapq.merge(original.observations, extra.observations, key=by_frequency):
            combined.add(row)
        wide[index] = combined
    if has_radio:
        narrow = _join_clocks(narrow)
    return narrow + wide + [g for _, _, g in combs]


def _parents(db: sqlite3.Connection, taxonomy: Taxonomy) -> dict[int, int]:
    """How sure an observation named by settings was of its parent, by observation."""
    found: dict[int, int] = {}
    for kind in (key for key in taxonomy if taxonomy[key].settings):
        parent = taxonomy[kind].parent
        rows = db.execute(
            "SELECT o.id, max(e.certainty) FROM observation o JOIN evidence e ON e.observation = o.id"
            " WHERE o.type = ? AND e.type = ? GROUP BY o.id",
            (kind, parent),
        )
        most = Certainty.LIKELY if parent and taxonomy.experimental(parent) else Certainty.DECODED
        found.update((row[0], min(row[1], most)) for row in rows)
    return found


def _settings_parent(kind: str, taxonomy: Taxonomy) -> str | None:
    spec = taxonomy[kind]
    return spec.parent if spec.settings else None


def _parent_certainty(row: sqlite3.Row, parents: dict[int, int]) -> int:
    return max(row["certainty"], parents.get(row["id"], 0))


def _disputed_tie(kinds: Iterable[str], taxonomy: Taxonomy) -> bool:
    contenders = [taxonomy[kind] for kind in kinds]
    # As in naming, an exact signal can explain a general label. Separate visits can
    # hear different signals, so only do this for wide names based on the same measurement.
    exact_bases = {
        spec.told_by
        for spec in contenders
        if spec.wide and spec.told_by and not spec.general and spec.kind == "signal"
    }
    rivals = [
        spec.id
        for spec in contenders
        if not (spec.wide and spec.general and spec.told_by in exact_bases)
    ]
    return bool(rivals) and any(not taxonomy.related(rivals[0], other) for other in rivals[1:])


def _types(
    group: _Group, taxonomy: Taxonomy, parents: dict[int, int]
) -> tuple[list[tuple[str, int, int, str]], bool]:
    """(type, certainty, visits, last heard), best first, and whether the winning rank is disputed.

    Likely names count only when nothing better was heard. A visit named by its settings is a visit of the parent too,
    so the parent competes with all that is known of it, and gives its place to that name if it wins.
    """
    seen: dict[str, tuple[int, set[int], str]] = {}
    for row in group.observations:
        if row["type"] is None:
            continue
        heard = [(row["type"], row["certainty"])]
        parent = _settings_parent(row["type"], taxonomy)
        if parent:
            heard.append((parent, _parent_certainty(row, parents)))
        for kind, sure in heard:
            certainty, visits, last = seen.get(kind, (0, set(), ""))
            visits.add(row["recording"])
            seen[kind] = (max(certainty, sure), visits, max(last, row["start"]))
    better = {k for k, v in seen.items() if v[0] >= Certainty.MEASURED}
    exact = {k for k in seen if taxonomy[k].settings and taxonomy[k].parent in better}
    ranked = sorted(
        ((k, *seen[k]) for k in better | exact or seen),
        key=lambda item: (-item[1], -len(item[2]), item[0]),
    )
    if not ranked:
        return [], False
    # A settings name contributes to its parent's rank, but does not compete separately.
    _, top, visits, _ = ranked[0]
    tied = [
        kind
        for kind, sure, heard_in, _ in ranked
        if sure == top and len(heard_in) == len(visits) and not taxonomy[kind].settings
    ]
    contenders = [kind for kind in tied if not taxonomy[kind].timing] or tied
    ancestors = {parent for kind in contenders for parent in taxonomy.ancestors(kind)}
    winner = next(kind for kind in contenders if kind not in ancestors)
    main = shown_as(winner, [item[0] for item in ranked], taxonomy)
    ranked.sort(key=lambda item: item[0] != main)

    tied.sort(key=lambda kind: kind != winner)
    disputed = _disputed_tie(tied, taxonomy) or any(
        row["disputed"]
        and (
            (row["type"] == winner and row["certainty"] == top)
            or (
                row["type"] is not None
                and _settings_parent(row["type"], taxonomy) == winner
                and _parent_certainty(row, parents) == top
            )
        )
        for row in group.observations
    )
    types = [(kind, certainty, len(visits), last) for kind, certainty, visits, last in ranked]
    return types, disputed


def recompute(db: sqlite3.Connection) -> None:
    taxonomy = load()
    rows = db.execute(
        "SELECT o.id, o.recording, o.signal, o.low_hz, o.high_hz, o.centre_hz, o.snr_db, o.type,"
        " o.certainty, o.disputed, o.teeth, r.start, r.radio,"
        " r.centre_hz - r.usable_hz / 2.0 AS slice_low, r.centre_hz + r.usable_hz / 2.0 AS slice_high"
        " FROM observation o JOIN recording r ON r.id = o.recording WHERE o.inside = 0"
    ).fetchall()
    old = {
        row["id"]: row
        for row in db.execute("SELECT id, centre_hz, width_hz FROM signal").fetchall()
    }
    free = set(old)
    parents = _parents(db, taxonomy)
    db.execute("UPDATE signal SET unknown_group = NULL")
    db.execute("DELETE FROM unknown_group")
    by_place = sorted(old.values(), key=lambda row: row["centre_hz"])
    for group in cluster(rows, taxonomy):
        types, disputed = _types(group, taxonomy, parents)
        before = Counter(
            row["signal"] for row in group.observations if row["signal"] in free
        ).most_common(1)
        signal = before[0][0] if before else _match(group, by_place, free)
        first = min(row["start"] for row in group.observations)
        last = max(row["start"] for row in group.observations)
        main = types[0] if types else (None, 0, 0, "")
        wide = _is_wide(group, taxonomy)
        values = (
            (group.low + group.high) // 2 if wide else round(group.centre),
            group.high - group.low if wide else round(group.width),
            main[0],
            main[1],
            first,
            last,
            len({row["recording"] for row in group.observations}),
            max(row["snr_db"] for row in group.observations),
            int(disputed),
        )
        if signal is None:
            signal = db.execute(
                "INSERT INTO signal(centre_hz, width_hz, type, certainty, first, last, visits,"
                " best_snr_db, disputed) VALUES (?,?,?,?,?,?,?,?,?)",
                values,
            ).lastrowid
            assert signal is not None
        else:
            free.discard(signal)
            db.execute(
                "UPDATE signal SET centre_hz=?, width_hz=?, type=?, certainty=?, first=?, last=?,"
                " visits=?, best_snr_db=?, disputed=? WHERE id=?",
                (*values, signal),
            )
        db.execute("DELETE FROM signal_type WHERE signal = ?", (signal,))
        db.executemany(
            "INSERT INTO signal_type VALUES (?,?,?,?,?)", [(signal, *item) for item in types]
        )
        db.executemany(
            "UPDATE observation SET signal = ? WHERE id = ?",
            [(signal, row["id"]) for row in group.observations if row["signal"] != signal],
        )
    db.executemany("DELETE FROM signal WHERE id = ?", [(signal,) for signal in free])
    _group_unknown(db)


def _is_wide(group: _Group, taxonomy: Taxonomy) -> bool:
    return any(row["type"] and taxonomy[row["type"]].wide for row in group.observations)


def _match(group: _Group, by_place: list[sqlite3.Row], free: set[int]) -> int | None:
    for row in by_place:
        if row["centre_hz"] > group.centre + 5e6:
            break
        if row["id"] in free and same(group.centre, group.width, row["centre_hz"], row["width_hz"]):
            return row["id"]
    return None


def _close(first: float | None, second: float | None, ratio: float) -> bool:
    if not first or not second:
        return not first and not second
    return max(first, second) <= ratio * min(first, second)


def alike(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Whether two unknown signals look like the same kind of thing."""
    return (
        first["levels"] == second["levels"]
        and first["waveform"] == second["waveform"]
        and _close(first["occupied_hz"], second["occupied_hz"], 1.5)
        and _close(first["burst_s"], second["burst_s"], 1.5)
        and _close(first["deviation_hz"], second["deviation_hz"], 1.5)
        and _close(first["repeat_s"], second["repeat_s"], 1.2)
        and abs(first["envelope_cv"] - second["envelope_cv"]) <= 0.1
        and _close(first["line_hz"], second["line_hz"], 1.01)
    )


def _group_unknown(db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT s.id, o.measurements, max(o.snr_db) FROM signal s JOIN observation o"
        " ON o.signal = s.id WHERE s.type IS NULL AND o.measurements IS NOT NULL"
        " GROUP BY s.id ORDER BY s.centre_hz"
    ).fetchall()
    groups: list[tuple[dict[str, Any], list[int]]] = []
    for row in rows:
        signature = json.loads(row["measurements"])
        for other, members in groups:
            if alike(signature, other):
                members.append(row["id"])
                break
        else:
            groups.append((signature, [row["id"]]))
    for signature, members in groups:
        if len(members) < 2:
            continue
        done = db.execute(
            "INSERT INTO unknown_group(signature, size) VALUES (?, ?)",
            (json.dumps(signature), len(members)),
        )
        db.executemany(
            "UPDATE signal SET unknown_group = ? WHERE id = ?",
            [(done.lastrowid, member) for member in members],
        )
