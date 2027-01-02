"""Round-trip the field list through the loader, Search, item details and a downloaded export.

The column inventories live in test_field_coverage and test_export. This covers the variable
part of an item: decoder fields, including names that also mean something in the search box.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from airsweeper.viewer import fields
from tests.viewer import data
from tests.viewer.test_edits import world
from tests.viewer.test_export import Exports, exports
from tests.viewer.test_items import get, leaves
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_search import ask, everything, places

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["exports", "world"]


@pytest.mark.parametrize("part", (0, 1))
def test_every_decoder_field(exports: Exports, part: int) -> None:
    client = exports.client
    offered = ask(client, "/fields")
    assert offered["types"] == {kind: list(names) for kind, names in fields.NAMED.items()}
    assert set(offered["exact"]) == fields.OTHER.union(*fields.NAMED.values())

    # Give each field a distinct value. Put the same values under a different key too:
    # matching just the value, or ignoring one filter, must not give the right answer.
    recording = data.Recording("audit", "EX-Audit", datetime(2025, 1, 1, tzinfo=UTC), data.SENSOR)
    all_groups = offered["types"].copy()
    signal = all_groups.pop("unknown")  # separate columns, not decoder JSON
    all_groups["example"] = sorted(fields.OTHER)
    ordered = sorted(all_groups.items(), key=lambda item: (-len(item[1]), item[0]))
    groups = dict(ordered[part::2])
    wanted = {}
    for second, (mode, names) in enumerate(groups.items(), 1):
        marks = {name: f"mark{second}x{i}" for i, name in enumerate(names)}
        recording.heard(mode, second, decoded=marks)
        wanted[mode] = marks
    decoys = [value for row in wanted.values() for value in row.values()]
    recording.heard(
        "other",
        len(groups) + 10,
        decoded={"other": decoys, "header": {"length": 37}, "body_hex": "abcd"},
    )
    recording.add(
        "observations",
        "unknown",
        len(groups) + 20,
        snr_db=45,
        width_hz=9500,
        duration_s=0.5,
        group_id="EX-Audit",
        modulation="ook",
        symbol_rate=1725,
    )
    load(exports.world, recording)
    catch_up(exports.world)

    rows = everything(client, filter={"receivers": [recording.receiver], "routine": True})
    addresses = [{"key": key, "recording": uid} for key, uid in places(rows)]
    written = json.loads(exports.write("json", addresses))["items"]
    by_type = {row["type"]: row for row in written}
    assert by_type.keys() == {*wanted, "unknown", "other"}
    assert len(by_type) == len(written) == len(rows)

    for mode, marks in wanted.items():
        row = by_type[mode]
        key, uid = row["key"], row["recording"]["uid"]
        assert row["fields"]["decoded"] == marks, mode
        item = get(client, key, recording=uid)
        assert (item["key"], item["recording"]) == (key, uid)
        shown = {part["value"]: part for part in leaves(item) if isinstance(part.get("value"), str)}
        # The loader promotes addresses to identities and type to the frame type column.
        shown.update({who["value"]: who for who in item["identities"]})
        assert set(marks.values()) <= shown.keys(), mode
        for name, value in marks.items():
            leaf = shown[value]
            if "id" not in leaf:
                assert leaf["name"] == ("frame_type" if name == "type" else name)
            # Source metadata such as time_basis is typed, not a link in the panel.
            query = f"field.{name}:{value} routine:yes" if mode == "example" else leaf["find"]
            assert places(everything(client, q=query)) == [(key, uid)], (mode, name)
            if mode != "example":
                typed = {"fields": [{"name": name, "value": value}], "routine": True}
                assert places(everything(client, filter=typed)) == [(key, uid)], (mode, name)

    if part != 0:
        return

    # Nested values and detail-only bytes must not disappear between the panel and file.
    row = by_type["other"]
    key, uid = row["key"], row["recording"]["uid"]
    decoded = row["fields"]["decoded"]
    assert decoded["other"] == decoys
    parts = {leaf["name"]: leaf for leaf in leaves(get(client, key, recording=uid))}
    assert parts["body_hex"]["value"] == decoded["body_hex"] == "abcd"
    assert parts["length"]["value"] == decoded["header"]["length"] == 37
    assert places(everything(client, q=parts["length"]["find"])) == [(key, uid)]

    row = by_type["unknown"]
    key, uid = row["key"], row["recording"]["uid"]
    values = {"signal_group": "EX-Audit", "modulation": "ook", "symbol_rate": 1725}
    assert set(signal) == values.keys()
    parts = {leaf["name"]: leaf for leaf in leaves(get(client, key, recording=uid)["signal"])}
    for name, value in values.items():
        assert (
            parts[name]["value"]
            == row["signal"]["group" if name == "signal_group" else name]
            == value
        )
        assert places(everything(client, q=parts[name]["find"])) == [(key, uid)]
