"""Named-device browsing through the viewer, on an invented search copy."""

from typing import Any

from starlette.testclient import TestClient

from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]


def ask(client: TestClient, **filters: Any) -> dict:
    response = client.get("/api/v1/devices", params=filters)
    assert response.status_code == 200, response.text
    return response.json()


def test_device_directory_filters_and_card_metrics(world: World) -> None:
    r = data.Recording("device-directory", "EX-Receiver", data.EMPTY_HOUR, data.SENSOR)
    for second, value, low in ((10, 18, False), (20, 20, True)):
        r.heard("sensor-rtl433", second, channel=1, decoded={"battery_ok": not low}, parties=[
            {"scheme": "rtl433/example", "value": "EX-Alpha", "role": "device"},
        ], measurements=[{"name": "temperature_C", "unit": "C", "value": value},
                         {"name": "humidity", "unit": "%", "value": 40 + value}])  # fmt: skip
    r.heard("sensor-rtl433", 30, parties=[
        {"scheme": "rtl433/other", "value": "EX-Beta", "role": "device"},
    ], protected=True, measurements=[{"name": "temperature_C", "unit": "C", "value": 99}])  # fmt: skip
    load(world, r)
    client = world.browser()
    change(client, "name", "EX-Window", subject="rtl433%2Fexample::EX-Alpha")
    period = {"to": "2025-10-26T04:00Z"}
    for indexed in (False, True):
        if indexed:
            catch_up(world)
        found = ask(client, profile="1", q="window", **period)
        assert [row["device"]["value"] for row in found["devices"]] == ["EX-Alpha"], (
            "Device directory did not filter by saved name"
        )
        [alpha] = found["devices"]
        assert alpha["stale"] and alpha["battery_low"]
        assert {
            metric["name"]: (metric["value"], [point["value"] for point in metric["points"]])
            for metric in alpha["metrics"]
        } == {"temperature_C": (20, [18, 20]), "humidity": (60, [58, 60])}
        assert found["choices"] == {"names": ["humidity", "temperature_C"], "units": ["%", "C"]}
        for filters in (
            {"q": "rtl433%2Fexample::EX-Alpha"},
            {"scheme": "rtl433/example"},
            {"protocol": "sensor-rtl433", "freq": 433_012_500},
            {"low_battery": "true", "checked": "passed", "stale": "true"},
        ):
            [selected] = ask(client, profile="1", **period, **filters)["devices"]
            assert selected == alpha
        [beta] = ask(client, profile="1", q="EX-Beta", **period)["devices"]
        assert beta["last_heard"]["reading_state"] == "encrypted" and not beta["metrics"]
        [alpha] = ask(client, profile="1", q="EX-Alpha")["devices"]
        assert alpha["receptions"] == 2 and alpha["last_measured"]["value"] in (20, 60)
        assert "choices" not in ask(client)


def test_device_directory_cursor_binds_the_sort_and_filters(world: World) -> None:
    r = data.Recording("device-directory-pages", "EX-Receiver", data.EMPTY_HOUR, data.SENSOR)
    for i in range(62):
        r.heard("sensor-rtl433", 20, parties=[
            {"scheme": "rtl433/example", "value": f"EX-Card-{i:02d}", "role": "device"},
        ], measurements=[{"name": "temperature_C", "unit": "C", "value": i}], event_index=i)  # fmt: skip
    r.heard("sensor-rtl433", 1, channel=2, parties=[
        {"scheme": "rtl433/example", "value": "EX-Early", "role": "device"},
    ], measurements=[{"name": "example_metric", "unit": "EX-units", "value": 1}])  # fmt: skip
    load(world, r)
    catch_up(world)
    client = world.browser()
    query = {"profile": "1", "sort": "frequency"}
    first = ask(client, **query)
    assert first.get("choices", {}).get("names") == ["example_metric", "temperature_C"], (
        "Device autocomplete omitted an archive metric outside the first page"
    )
    assert len(first["devices"]) == 60 and first["after"] == first["next"]
    later = ask(client, after=first["after"], **query)
    cards = [row["device"]["value"] for row in first["devices"] + later["devices"]]
    assert cards == [f"EX-Card-{i:02d}" for i in reversed(range(62))] + ["EX-Early"]
    assert later["next"] is None
    for changed in ({"sort": "readings"}, {"freq": 433_025_000}, {"tab": "meters"}):
        reply = client.get("/api/v1/devices", params=query | changed | {"after": first["after"]})
        assert reply.status_code == 410
