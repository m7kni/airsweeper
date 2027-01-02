"""Search v2 over the viewer HTTP API, on disposable invented data."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer.query import search
from tests.viewer.data import Recording, servers
from tests.viewer.data import positions as position_data
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_search import made_world


@pytest.fixture
def language_world(tmp_path: Path) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    tmp_path.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(tmp_path, pg, dsn)
        try:
            yield made
        finally:
            for client in made.clients:
                client.__exit__(None, None, None)


def get(client: TestClient, endpoint: str, status: int = 200, /, **params: Any) -> dict[str, Any]:
    if isinstance(params.get("filter"), dict):
        params["filter"] = json.dumps(params["filter"])
    reply = client.get(f"/api/v1/{endpoint}", params=params)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_search_v2_http_exclusion(language_world: World) -> None:
    keys = language_world.load("language-http", ("first lantern", 1), ("next lantern", 2))
    client = language_world.browser()
    change(client, "tag", True, keys["next lantern"], tag="seen")
    catch_up(language_world)
    found = get(client, "search", q="kind:message -has:tag")
    assert [row["key"] for row in found["items"]] == [keys["first lantern"]], (
        "Search ignored -has:tag and returned a tagged item"
    )
    assert (
        get(client, "messages", filter=found["filter"])["items"][0]["key"] == keys["first lantern"]
    )
    assert get(client, "search/count", filter=found["filter"], marker=found["marker"])["count"] == 1


def test_has_name_preserves_identity_network_and_channel_scope(
    language_world: World,
) -> None:
    rec = Recording("name-scope", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    rec.heard(
        "meshtastic",
        1,
        decoded={"text": "example message"},
        parties=[
            {"scheme": "meshtastic", "network": "example-one", "value": "EX-TX", "role": "sender"}
        ],
    )
    rec.heard(
        "meshtastic",
        2,
        decoded={"text": "example message"},
        parties=[
            {"scheme": "meshtastic", "network": "example-two", "value": "EX-TX", "role": "sender"}
        ],
    )
    rec.heard(
        "dmr",
        3,
        channel=1,
        decoded={"text": "example message"},
        parties=[{"scheme": "dmr-radio", "value": "EX-R1", "role": "sender"}],
    )
    rec.heard(
        "dmr",
        4,
        channel=2,
        decoded={"text": "example message"},
        parties=[{"scheme": "dmr-radio", "value": "EX-R2", "role": "sender"}],
    )
    load(language_world, rec)
    catch_up(language_world)
    client = language_world.browser()
    keys = {
        t.second: key
        for t, key in language_world.pg.execute(
            """SELECT e.t,e.event_key FROM radio.event e
            JOIN radio.recording r ON r.id=e.recording_id WHERE r.radio='EX-Radio'"""
        )
    }
    assert set(keys) == {1, 2, 3, 4}
    change(client, "name", "Invented sender", subject="meshtastic:example-one:EX-TX")
    change(client, "name", "Invented channel", subject="channel:dmr:100012500")

    named = {row["key"] for row in get(client, "search", q="has:name")["items"]}
    assert named == {keys[1], keys[3]}
    unnamed = {row["key"] for row in get(client, "search", q="-has:name")["items"]}
    assert unnamed == {keys[2], keys[4]}


def test_call_metadata_http(language_world: World) -> None:
    rec = Recording("call-metadata", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    for at in (1, 4):
        rec.add(
            "calls",
            "nfm",
            at,
            channel=at,
            seconds=2,
            status="audio",
            ctcss_hz=88.5,
            dcs_code="023",
            audio_peak_dbfs=-24,
            file="ex-tone.mp3",
        )
    rec.add(
        "calls",
        "nfm",
        2,
        channel=2,
        seconds=2,
        status="audio",
        ctcss_hz=88.5,
        dcs_code="023",
        audio_peak_dbfs=-36,
    )
    rec.add(
        "calls",
        "dmr",
        3,
        channel=3,
        seconds=2,
        status="audio",
        encrypted=False,
        privacy_evidence="embedded LC",
    )
    rec.add(
        "calls",
        "dmr",
        5,
        channel=5,
        seconds=2,
        status="encrypted-skip",
        encrypted=True,
        privacy_evidence="PI header",
        audio_peak_dbfs=-12,
    )
    rec.add("calls", "nfm", 6, channel=6, seconds=2, status="audio")
    load(language_world, rec)
    language_world.pg.execute(
        """UPDATE radio.call SET observed_encrypted=NULL, observed_available=NULL,
            historical_reason='accepted_without_observations'
        FROM radio.event e WHERE e.id=event_id AND e.t=%s""",
        (rec.rows[-1][1]["utc"],),
    )
    catch_up(language_world)
    client = language_world.browser()
    registry = get(client, "search/fields")
    assert {"ctcss_hz", "dcs_code", "audio_peak_dbfs", "privacy_evidence"} <= set(
        registry["exact"]
    ), "Call metadata filters are not advertised"

    params = {"q": "kind:call ctcss_hz:88.5 dcs_code:023 audio_peak_dbfs>=-24", "limit": 1}
    expected = {"ctcss_hz": 88.5, "dcs_code": "023", "audio_peak_dbfs": -24}
    for endpoint in ("search", "calls/conversations"):
        first = get(client, endpoint, **params)
        [newest] = first["items"]
        assert newest["freq_hz"] == 100_050_000 and newest["call_metadata"] == expected
        assert first["after"]
        second = get(client, endpoint, filter=first["filter"], limit=1, after=first["after"])
        [oldest] = second["items"]
        assert oldest["freq_hz"] == 100_012_500 and oldest["call_metadata"] == expected
        assert not second["after"]
        assert (
            get(client, f"{endpoint}/count", filter=first["filter"], marker=first["marker"])[
                "count"
            ]
            == 2
        )
        [digital] = get(client, endpoint, q='kind:call privacy_evidence:"embedded LC"')["items"]
        assert digital["freq_hz"] == 100_037_500
        assert digital["call_metadata"] == {"privacy_evidence": "embedded LC"}
        [header] = get(client, endpoint, q='kind:call privacy_evidence:"PI header"')["items"]
        assert header["call_metadata"] == {"privacy_evidence": "PI header"}
        assert get(client, endpoint, q="kind:call audio_peak_dbfs>=-12")["items"] == []

    default = get(client, "search", q="kind:call")
    by_time = {datetime.fromisoformat(row["t"]).second: row for row in default["items"]}

    def detail(at: int) -> dict:
        row = by_time[at]
        return get(client, f"items/{row['key']}", recording=row["recording"])

    clear = detail(4)
    assert clear["call_metadata"] == expected
    assert clear["call_observation"] == {
        "observed_encrypted": False,
        "observed_available": True,
        "restricted": False,
        "historical_reason": None,
    }
    protected = detail(5)
    assert protected["encrypted"] and protected["raw"] is None
    assert protected["texts"] == protected["transcripts"] == []
    assert protected["call_metadata"] == {"privacy_evidence": "PI header"}
    assert by_time[5]["call_metadata"] == {"privacy_evidence": "PI header"}
    assert protected["call_observation"] == {
        "observed_encrypted": True,
        "observed_available": False,
        "restricted": True,
        "historical_reason": None,
    }
    historical = detail(6)
    assert "call_metadata" not in historical
    assert historical["call_observation"] == {
        "observed_encrypted": None,
        "observed_available": None,
        "restricted": False,
        "historical_reason": "accepted_without_observations",
    }


def post(client: TestClient, endpoint: str, body: dict, status: int = 200) -> dict:
    reply = client.post(f"/api/v1/{endpoint}", json=body)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_search_v2_http_pins_clock_and_load(
    language_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [datetime(2025, 1, 1, 10, 0, 30, tzinfo=UTC)]
    monkeypatch.setattr(search, "_reference_time", lambda: now[0])
    keys = language_world.load("pin-time", ("first bell", 2), ("second bell", 20))
    client = language_world.browser()
    args = {"q": "kind:message (last:1m OR on:yesterday)", "zone": "UTC", "limit": 1}
    page = get(client, "search", **args)
    assert [row["key"] for row in page["items"]] == [keys["second bell"]]
    assert {"relative": {"key": "last", "value": "1m", "zone": "UTC"}} in page["filter"]["any_of"]
    now[0] = datetime(2025, 1, 1, 10, 2, tzinfo=UTC)
    language_world.load("later-load", ("new bell", 10))

    assert get(client, "search", **args)["items"] == []
    later = get(client, "search", after=page["after"], **args)
    assert [row["key"] for row in later["items"]] == [keys["first bell"]]
    assert (
        get(client, "search/arrivals", filter=page["filter"], marker=page["marker"])["count"] == 1
    )
    assert get(client, "search/count", filter=page["filter"], marker=page["marker"])["count"] == 2
    assert (
        post(client, "search/freeze", {"filter": page["filter"], "marker": page["marker"]})["items"]
        == 2
    )
    changed = get(
        client,
        "search",
        409,
        q="kind:message (last:2m OR on:yesterday)",
        zone="UTC",
        after=page["after"],
    )
    assert changed["error"]["code"] == "other_search"


def test_search_v2_http_sorts_and_reports_scope_errors(language_world: World) -> None:
    rec = Recording("sort-language", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    rec.heard("example", 1, decoded={"text": "copper kettle"}, snr_db=40)
    rec.heard("example", 2, decoded={"text": "copper"}, snr_db=15, channel=1)
    rec.heard("example", 3, decoded={"text": "kettle"}, channel=2)
    load(language_world, rec)
    catch_up(language_world)
    client = language_world.browser()
    fields = get(client, "search/fields")
    assert {"tag", "transcript", "clip", "name"} <= set(fields["enums"]["has"])
    assert {"band", "collection", "last"} <= set(fields["names"])
    assert "cell_id" in fields["types"]["lte"]
    for order, expected in (
        ("relevance", [1, 3, 2]),
        ("frequency_desc", [3, 2, 1]),
        ("weakest", [2, 1, 3]),
    ):
        seen = []
        after = None
        for _ in range(6):
            args = {"q": "kind:message (text:copper OR text:kettle)", "sort": order, "limit": 1}
            if after:
                args["after"] = after
            found = get(client, "search", **args)
            seen.extend(datetime.fromisoformat(row["t"]).second for row in found["items"])
            assert found["sort"] == order
            after = found["after"]
            if not after:
                break
        assert not after
        assert seen == expected, order
    assert (
        get(client, "search", 400, q="kind:message", sort="relevance")["error"]["code"]
        == "bad_sort"
    )
    assert get(client, "search", 400, q="snr<20 OR text:kettle")["error"]["code"] == "need_time"
    assert get(client, "search", 400, q="text:kettle OR ()")["error"]["code"] == "bad_query"
    bad = {"fields": [{"name": "temperature", "value": 12, "op": "not an operator"}]}
    assert get(client, "search", 400, filter=bad)["error"]["code"] == "bad_filter"


def test_search_v2_http_saves_search_and_alert_but_not_vetoing_rule(language_world: World) -> None:
    rec, _, _ = position_data.recordings()
    load(language_world, rec)
    catch_up(language_world)
    client = language_world.browser()
    area = "bbox:-1,-1,1,1 near:0,0,100"
    first, second = get(client, "search", q=area)["items"]
    change(client, "tag", True, first["key"], tag="seen")
    question = f"{area} (-has:tag OR tag:allow)"
    baseline = get(client, "search", q=question)
    assert [one["key"] for one in baseline["items"]] == [second["key"]]
    draft = {"name": "EX nearby", "filters": {"q": [question]}, "sort": "frequency_desc"}
    saved = post(client, "edits/saved-searches", draft, 201)["saved"]
    restored = get(client, f"edits/saved-searches/{saved['id']}")
    assert restored == saved
    saved_filter = get(client, "search", q=restored["filters"]["q"][0], sort=restored["sort"])[
        "filter"
    ]
    assert saved_filter == baseline["filter"]
    alert = {"name": "EX report", "when": "match", "search": {"filter": saved_filter}}
    checked = post(client, "alerts/preview", alert)
    assert checked["count"] == len(baseline["items"])
    ident = post(client, "alerts/save", alert | {"token": checked["token"]})["id"]
    [stored] = get(client, "alerts")["alerts"]
    assert stored["id"] == ident and stored["filter"] == saved_filter

    rule = {"name": "EX rule", "tag": "allow", "enabled": True}
    allowed = post(
        client, "rules/preview", rule | {"search": {"q": "has:position OR check:passed"}}
    )
    assert allowed["rule"]["filter"]["any_of"]
    for veto in ("-has:tag", "-tag:allow", "-copper"):
        invalid = post(
            client,
            "rules/preview",
            rule | {"search": {"q": f"check:passed OR (type:example {veto})"}},
            400,
        )
        assert invalid["error"]["code"] == "bad_filter"


def test_reading_has_and_packet_filters_over_http(language_world: World) -> None:
    rec = Recording("reading-http", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    rec.heard("ramses2", 1, decoded={"opcode": "02", "frame_hex": "aabb"}, measurements=[
        {"name": "temperature_C", "unit": "°C", "value": 21.5},
    ])  # fmt: skip
    rec.heard("ramses2", 2, decoded={"opcode": "03"}, measurements=[
        {"name": "temperature_C", "unit": "°C", "value": 15},
    ])  # fmt: skip
    rec.heard("ramses2", 3, decoded={"opcode": "04"}, encrypted=True)
    load(language_world, rec)
    catch_up(language_world)
    client = language_world.browser()
    fields = get(client, "search/fields")
    assert {"raw", "readings"} <= set(fields["enums"]["has"])

    def keys(query: str) -> set[str]:
        return {row["key"] for row in get(client, "search", q=query)["items"]}

    hot = keys("kind:frame reading.temperature_C>=20")
    assert len(hot) == 1
    assert len(keys("kind:frame has:readings")) == 2
    assert len(keys("kind:frame has:raw")) == 1
    assert keys("kind:frame has:raw") <= hot
    assert (
        keys("kind:frame has:readings -reading.temperature_C>=20")
        == keys("kind:frame has:readings") - hot
    )
    assert keys("kind:frame reading.temperature_C:21.5") == hot


def test_reading_predicates_are_conjunctive_over_http(language_world: World) -> None:
    rec = Recording("reading-conj", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    rows = (
        ("10", 10, None),
        ("30", 30, None),
        ("22", 22, None),
        ("22h", 22, 60),
        ("30h", 30, 60),
    )
    for second, (opcode, temperature, humidity) in enumerate(rows, 1):
        measurements = [{"name": "temperature_C", "unit": "°C", "value": temperature}]
        if humidity is not None:
            measurements.append({"name": "humidity", "unit": "%", "value": humidity})
        rec.heard(
            "ramses2", second, decoded={"opcode": opcode}, measurements=measurements
        )  # fmt: skip
    load(language_world, rec)
    catch_up(language_world)
    client = language_world.browser()

    def keys(query: str) -> set[str]:
        return {row["key"] for row in get(client, "search", q=query)["items"]}

    in_range = keys("kind:frame reading.temperature_C>=20 reading.temperature_C<=25")
    assert len(in_range) == 2
    assert not keys(
        "kind:frame reading.temperature_C>=20 reading.temperature_C<=25 field.opcode=10"
    )
    assert not keys(
        "kind:frame reading.temperature_C>=20 reading.temperature_C<=25 field.opcode=30"
    )
    assert keys("kind:frame reading.temperature_C>=20 reading.temperature_C<=25 field.opcode=22h")
    numeric = keys("kind:frame field.opcode>=20 field.opcode<=25")
    assert len(numeric) == 1 and numeric == keys("kind:frame field.opcode=22")
    both = keys(
        "kind:frame reading.temperature_C>=20 reading.temperature_C<=25 reading.humidity>=50"
    )
    assert both == keys("kind:frame field.opcode=22h")
    excluded = keys("kind:frame -reading.temperature_C<20 -reading.temperature_C>25")
    assert excluded == in_range, "Each excluded reading must veto its own matches"
    assert keys("kind:frame -reading.temperature_C<20 field.opcode=10") == set()
    assert keys("kind:frame -reading.temperature_C<20 field.opcode=30") == keys(
        "kind:frame field.opcode=30"
    )
