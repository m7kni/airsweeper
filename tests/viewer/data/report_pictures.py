"""One invented harvest for the viewer's report list and picture gallery."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from PIL import Image

from airsweeper import listen_search, listen_store
from tests.viewer import data

if TYPE_CHECKING:
    from pathlib import Path

    import psycopg

START = datetime(2025, 2, 1, 12, tzinfo=UTC)
LOW, HIGH = 123_400_000, 123_412_500
MISSING = 10
WIDTH, HEIGHT = 400, 300


def stamp(second: int) -> str:
    return (
        (START + timedelta(seconds=second))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def frequency(second: int) -> int:
    return {11: HIGH, 12: HIGH + 1, 13: LOW - 1}.get(second, LOW)


def load(pg: psycopg.Connection, folder: Path) -> str:
    capture = data.Recording("invented-report-pictures", "Example receiver", START, LOW, minutes=1)
    images = folder / "pictures"
    images.mkdir(mode=0o700)
    for second in (1, *range(2, 18), 20):
        with Image.new("RGB", (WIDTH, HEIGHT), (second, 27, 173)) as image:
            buffer = io.BytesIO()
            image.save(buffer, "PNG")
        png = buffer.getvalue()
        name = hashlib.sha256(png).hexdigest() + ".png"
        if second != MISSING:
            file = images / name
            file.touch(mode=0o600)
            file.write_bytes(png)
        mode = "hrpt" if second == 14 else "lrpt"
        capture.add(
            "messages",
            mode,
            second,
            frequency_hz=frequency(second),
            decoder=f"packet-{mode}",
            decoder_version="3" * 64,
            passed=None if second == 16 else second != 15,
            check="CCSDS Reed-Solomon (255,223)",
            decoded={
                "type": mode,
                "variant": "meteor_hrpt" if mode == "hrpt" else "meteor_m2-x_lrpt",
                "image": name,
                "width": WIDTH,
                "height": HEIGHT,
                "frames_in_run": 3,
                **({"protected": True} if second == 17 else {}),
            },
        )
    source = folder / "report-harvest.db"
    with listen_store.run(source, {}, program="harvest") as (db, run):
        listen_store.insert(db, run, folder, capture.rows, capture.source)
    listen_search.sync(pg, source)
    return capture.source["uid"][:32]


def bounds(high: int = HIGH) -> dict[str, str | int]:
    return {"type": "lrpt", "from": stamp(2), "to": stamp(20), "low": LOW, "high": high}
