"""Invented satellite picture files and the reader reports that name them. No recordings."""

from __future__ import annotations

import asyncio
import hashlib
import io
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import psycopg
from PIL import Image, PngImagePlugin

from airsweeper import listen_search, listen_store
from airsweeper.viewer import migrate, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.settings import Settings
from tests.viewer import data

ROOT = """[viewer.roots.pictures]
prefix = '/invented/pictures'
folder = 'pictures'
"""
WIDTH, HEIGHT = 640, 384
MARK = {"row": 143, "first": 25_000_000, "samples": 32_000}
FREQUENCY = 123_450_000
MEMO = "example internal memo"
GOOD = ("1.1", "1.2", "2.0")


@dataclass(frozen=True)
class Fixture:
    recording: str
    keys: dict[str, str]
    filenames: dict[str, str]

    def url(self, version: str) -> str:
        return f"/api/v1/pictures/{self.recording}/{self.keys[version]}"


def _raster(number: int) -> bytes:
    # Banded false-colour fields from two waves and an ellipse, with no map or received samples.
    y, x = np.mgrid[-1 : 1 : complex(HEIGHT), -1 : 1 : complex(WIDTH)]
    wave = np.sin(11 * x + 16 * y**2 + number / 2) + np.cos(8 * y - 6 * x**2)
    oval = np.exp(-2 * ((x - y / 2) ** 2 + y**2))
    values = [40 + 30 * wave + 145 * oval, 75 + 18 * wave + 95 * oval, 103 + 35 * wave + 89 * oval]
    if number == 2:
        values.reverse()
    rgb = np.clip(np.stack(values, axis=-1), 0, 255).astype("uint8")
    rgb[143] = 0
    image = Image.fromarray(rgb).convert("RGBA")
    image.putpixel((0, 0), (212, 34, 61, 0))  # hidden RGB should not reach the viewer
    hidden = PngImagePlugin.PngInfo()
    hidden.add_text("Comment", MEMO)
    output = io.BytesIO()
    image.save(output, "PNG", pnginfo=hidden)
    return output.getvalue() + MEMO.encode()


def load(
    pg: psycopg.Connection, folder: Path, *, bad_files: bool = False, amateur: bool = False
) -> Fixture:
    pictures = folder / "pictures"
    pictures.mkdir(exist_ok=True)
    capture = data.Recording(
        "example-pass",
        "Example receiver",
        datetime(2025, 10, 25, 21, tzinfo=UTC),
        FREQUENCY,
        minutes=1,
    )
    filenames = {}
    candidates = dict(zip(GOOD, (_raster(n) for n in range(3)), strict=True))
    if bad_files:
        jpeg = io.BytesIO()
        Image.new("RGB", (WIDTH, HEIGHT)).save(jpeg, "JPEG")
        png = candidates[GOOD[0]]
        candidates |= {
            "broken": png[: len(png) // 2],
            "jpeg": jpeg.getvalue(),
            "large": png + bytes(17 << 20),
            "link": _raster(3),
            "portal": _raster(4),
            "dimensions": _raster(5),
            "unchecked": _raster(6),
            "doubtful": _raster(7),
        }
    for ordinal, (version, payload) in enumerate(candidates.items()):
        name = hashlib.sha256(payload).hexdigest() + ".png"
        filenames[version] = name
        target = pictures / name
        if version == "link":
            outside = folder / "outside.png"
            outside.write_bytes(payload)
            target.symlink_to(outside)
        elif version != "portal":
            target.write_bytes(payload)
        width = WIDTH + int(version == "dimensions")
        capture.add(
            "messages",
            "hrpt",
            10,
            decoder="packet-hrpt",
            decoder_version=version,
            passed=version != "unchecked",
            check="CCSDS Reed-Solomon (255,223)",
            event_index=ordinal,
            decoded={
                "type": "hrpt",
                "satellite": "Example orbiter",
                "norad": 999999,
                "elevation_deg": 43,
                "variant": "meteor_hrpt",
                "image": "../outside.png" if version == "portal" else name,
                "width": width,
                "height": HEIGHT,
                "frames_in_run": 30 + ordinal,
                "channel": 2 if version == "2.0" else 1,
                "missing_lines": [MARK | {"first": -1}] if version == "doubtful" else [MARK],
                "note": MEMO,
            },
        )
    if amateur:
        from airsweeper.listen_amateur import _save_picture

        pixels = np.full((120, 160, 3), 104, dtype=np.uint8)
        file = _save_picture(pictures, pixels)
        for offset, mode in enumerate(("sstv", "wefax")):
            capture.add(
                "observations",
                mode,
                15 + offset,
                decoder="listen_amateur",
                decoder_version=mode,
                decoded={"type": mode, "certainty": "measured", **file},
            )
    with TemporaryDirectory(dir=folder) as scratch:
        store = Path(scratch) / "pictures.db"
        with listen_store.run(store, {}) as (db, run):
            listen_store.insert(db, run, folder, capture.rows, capture.source)
        listen_search.sync(pg, store)
    recording = capture.source["uid"][:32]
    keys = dict(
        pg.execute(
            """SELECT d.version,e.event_key FROM radio.event e
        JOIN radio.decoder d ON d.id=e.decoder_id JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.uid=%s""",
            (recording,),
        ).fetchall()
    )
    return Fixture(recording, keys, filenames)


def catalogue(dsn: str, reader: str) -> None:
    """Run real migrations and the same refresh entry point as the worker."""
    migrate.migrate(Settings("127.0.0.1", 0, (), reader, dsn, {}, None, (), ""))

    async def work() -> bool:
        db = Database(reader, dsn)
        await db.open()
        try:
            return await refresh.refresh(db, seconds=20)
        finally:
            await db.close()

    assert asyncio.run(work()), "the viewer did not finish the invented picture load"
