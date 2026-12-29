"""Invented packet and device reports, imported through the same store as the rest of the viewer."""

from datetime import UTC, datetime
from pathlib import Path

import psycopg

from airsweeper import listen_search, listen_store
from tests.viewer.data import AUDIO, SENSOR, Recording

BUSY = "rtl433%2Fexample::EX-Busy"
SPARSE = "rtl433%2Fexample::EX-Sparse"
LONG = "rtl433%2Fexample::EX-Long"
METER = "wmbus::EX-Meter"
COUNTER = "wmbus::EX-Counter"
STATES = "wmbus::EX-States"
REPORTS = "rtl433%2Fexample::EX-Reports"


def tyres() -> Recording:
    """Two corroborated reports with typed readings and one unsupported short check."""
    r = Recording("tyres", "EX-Receiver", datetime(2026, 2, 6, tzinfo=UTC), SENSOR)
    for second in (10, 20):
        r.heard(
            "sensor-rtl433",
            second,
            decoded={
                "model": "EX-Tyre",
                "pressure_kPa": 205,
                "parties": [{"scheme": "rtl433/EX-Tyre", "value": "EX-Wheel", "role": "device"}],
                "measurements": [{"name": "pressure", "unit": "kPa", "value": 205}],
            },
        )
    r.heard(
        "sensor-rtl433",
        30,
        decoded={
            "model": "EX-Tyre",
            "pressure_kPa": 215,
            "certainty": "unconfirmed",
        },
    )
    return r


def meter_history() -> tuple[Recording, Recording]:
    """A cumulative meter with a reset, a flat reading and a source recording gap."""
    first = Recording("counter-first", "EX-Receiver", datetime(2026, 2, 1, 6, tzinfo=UTC), SENSOR)
    second = Recording("counter-second", "EX-Receiver", datetime(2026, 2, 1, 8, tzinfo=UTC), SENSOR)
    counter = [{"scheme": "wmbus", "value": "EX-Counter", "role": "device"}]
    for r, points in (
        (first, [(100, 0), (160, 2), (280, 5), (340, 1), (400, 2), (460, 2)]),
        (second, [(100, 9), (160, 13), (280, 15)]),
    ):
        for offset, value in points:
            r.heard(
                "wmbus", offset,
                decoded={"battery_ok": False} if value == 15 else {},
                parties=counter, measurements=[{"name": "energy", "unit": "Wh", "value": value}],
            )  # fmt: skip
    # A second series keeps bucket zoom available but cannot supply deltas or rates.
    for value in range(241):
        first.heard(
            "wmbus", 900 + value, parties=counter,
            measurements=[{"name": "volume", "unit": "L", "value": value}],
        )  # fmt: skip
    return first, second


def _rows() -> list[Recording]:
    shifts = [Recording(f"device-{hour}", "EX-Receiver", datetime(2026, 2, 1, hour, tzinfo=UTC), SENSOR)
              for hour in (6, 8, 10, 12, 20)]  # fmt: skip
    first, second, _, fourth, last = shifts

    def heard(
        r,
        second,
        value,
        *,
        name="EX-Sparse",
        unit="C",
        mode="sensor-rtl433",
        passed=True,
        **decoded,
    ):
        party = {"scheme": "wmbus" if mode == "wmbus" else "rtl433/example", "value": name}
        measurements = (
            [] if value is None else [{"name": "temperature", "unit": unit, "value": value}]
        )
        r.heard(mode, second, passed, decoded={"type": "EX report", **decoded},
                parties=[{**party, "role": "device"}], measurements=measurements)  # fmt: skip

    for i, r in enumerate(shifts[:4]):
        heard(r, 60, i * 5)  # four points over exactly six hours, including a measured zero
    heard(second, 90, 52, unit="F")
    # Same display value as the first sensor, but another model with two readings per frame.
    first.heard(
        "sensor-rtl433", 180,
        parties=[{"scheme": "rtl433/EX-Dual", "value": "EX-Sparse", "role": "device"}],
        measurements=[
            {"name": "humidity", "unit": "%", "value": 30},
            {"name": "temperature", "unit": "C", "value": 0},
        ],
    )  # fmt: skip
    for i, r in enumerate((first, fourth, last)):
        for j in range(2):
            heard(r, 300 + 90 * j, 2 * i + j, name="EX-Long")
    for i in range(12):
        heard(first, 660 + i, None, name="EX-Meter", mode="wmbus", security_mode=3)
    for i, (value, passed, more) in enumerate(
        [
            (0, True, {}),
            (None, True, {}),
            (None, False, {}),
            (None, None, {"complete": False}),
            (None, True, {"security_mode": 3}),
        ]
    ):
        heard(
            first, 700 + i, value, name="EX-States", mode="wmbus", unit="Wh", passed=passed, **more
        )

    # Reports with the same checks but different stored states.
    device = {"scheme": "rtl433/example", "value": "EX-Reports", "role": "device"}
    for i, (top, details, value) in enumerate([
        ({}, {}, 0), ({"protected": True}, {}, 5), ({}, {"protected": True}, 10),
    ]):  # fmt: skip
        last.heard(
            "sensor-rtl433", 800 + i, decoded={"type": "EX report", **details},
            parties=[device], measurements=[{"name": "temperature", "unit": "C", "value": value}],
            **top,
        )  # fmt: skip

    def packet(second, mode, passed, **fields):
        last.heard(mode, second, passed, decoded=fields)

    packet(
        910,
        "ax25",
        False,
        type="UI",
        symbol_rate=1200,
        variant="EX A",
        address="EX01",
        path=["EX02", "EX03"],
    )
    packet(
        920,
        "ax25",
        None,
        type="UI",
        symbol_rate=1200,
        variant="EX A",
        address="EX01",
        path=["EX02"],
    )
    packet(
        930,
        "ax25",
        True,
        type="UI",
        speed=9600,
        variant="EX B",
        destination="EX04",
        path=["EX05", last.source["path"]],
        text="Example payload not in the list",
    )
    packet(
        940,
        "lora",
        True,
        type="PHY header",
        symbol_rate=125,
        payload_crc_present=False,
        payload_checked=False,
    )
    packet(
        950,
        "lora",
        True,
        type="PHY header",
        symbol_rate=125,
        payload_crc_present=True,
        payload_checked=False,
    )
    packet(
        960,
        "lora",
        True,
        type="PHY frame",
        symbol_rate=125,
        payload_crc_present=True,
        payload_checked=True,
    )
    packet(970, "lora", None, type="PHY header", symbol_rate=125)
    packet(980, "aprs", True, type="position", speed=7)
    packet(
        990, "il2p", True, type="UI", variant="EX Frame", address="EX06", path=["EX07"], speed=2400
    )
    packet(1000, "il2p", True, type="UI", variant="EX Frame", address="EX08", path=["EX09"],
           symbol_rate=4800, protected=True)  # fmt: skip
    last.heard("il2p", 1010, True, protected=True, decoded={
        "type": "UI", "variant": "EX Frame", "address": "EX10", "path": ["EX11"], "speed": 9600,
    })  # fmt: skip
    return shifts


def fill(pg: psycopg.Connection, folder: Path, *extra: Recording) -> None:
    """Write the invented reports into a search copy whose schema already exists."""
    history = []
    for day in (2, 5):
        r = Recording(f"history-{day}", "EX-Receiver", datetime(2026, 2, day, tzinfo=UTC), SENSOR)
        for n in range(150):
            r.heard("sensor-rtl433", n, parties=[
                {"scheme": "rtl433/example", "value": "EX-Busy", "role": "device"},
            ], measurements=[
                {"name": "pressure", "unit": "Pa", "value": n},
                {"name": "temperature_C", "unit": "C", "value": n - 50 + day},
            ])  # fmt: skip
        history.append(r)
    for r in [*_rows(), *history, *extra]:
        path = folder / f"{r.name}.db"
        with listen_store.run(path, {}) as (store, run):
            listen_store.insert(store, run, AUDIO, r.rows, r.source)
        listen_search.sync(pg, path)
