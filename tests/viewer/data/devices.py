"""Invented packet and device reports, imported through the same store as the rest of the viewer."""

from datetime import UTC, datetime
from pathlib import Path

import psycopg

from airsweeper import listen_search, listen_store
from tests.viewer.data import AUDIO, SENSOR, Recording

SPARSE = "rtl433%2Fexample::EX-Sparse"
LONG = "rtl433%2Fexample::EX-Long"
METER = "wmbus::EX-Meter"
STATES = "wmbus::EX-States"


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
    return shifts


def fill(pg: psycopg.Connection, folder: Path) -> None:
    """Write the invented reports into a search copy whose schema already exists."""
    for r in _rows():
        path = folder / f"{r.name}.db"
        with listen_store.run(path, {}) as (store, run):
            listen_store.insert(store, run, AUDIO, r.rows, r.source)
        listen_search.sync(pg, path)
