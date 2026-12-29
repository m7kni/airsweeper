"""Invented two-hour workbench recording, with dense starts and one raw cut."""

from __future__ import annotations

import asyncio
import hashlib
import json
import zlib
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import numpy as np

from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import media
from tests.viewer.data import servers
from tests.viewer.test_media_catalogue import CENTRE, RATE, SECRET, digest, message
from tests.viewer.test_signal import HIDDEN, Bench, Cut, tone

if TYPE_CHECKING:
    from tests.viewer.test_edits import World
    from tools.viewer.run import Viewer

DURATION = 7200
DENSE = 72_000
IDENTITY = "example-radio::EX-W1"


class LongSpectrum(Bench):
    """Write a checked tile pyramid with marks at distinct points in the two-hour view."""

    def spectrum(self, folder: Path) -> None:
        levels, tiles, digests, body = [], [], [], bytearray()
        for level, (rows, bins) in enumerate(((8192, 512), (2048, 256), (512, 128), (128, 64))):
            time = np.arange(rows)[:, None] * DURATION / rows
            freq = np.arange(bins)[None, :] / bins
            steady = 56 * np.exp(-(((freq - 0.86) / 0.025) ** 2))
            bursts = 80 * ((time % 480) < 94) * np.exp(-(((freq - 0.22) / 0.039) ** 2))
            drift = 75 * np.exp(-(((freq - 0.5 - 0.17 * np.sin(time / 560)) / 0.03) ** 2))
            noise = np.random.default_rng(level).integers(0, 24, (rows, bins))
            picture = (60 + steady + bursts + drift + noise).astype(np.uint8)
            for row in range(0, rows, 256):
                for column in range(0, bins, 256):
                    cells = picture[row : row + 256, column : column + 256]
                    packed = zlib.compress(cells.tobytes())
                    tiles.append(
                        [
                            level,
                            "mean",
                            row // 256,
                            column // 256,
                            len(body),
                            len(packed),
                            len(cells),
                        ]
                    )
                    digests.append(hashlib.sha256(packed).hexdigest()[:32])
                    body.extend(packed)
            levels.append(
                {
                    "bins": bins,
                    "rows": rows,
                    "bin_hz": RATE / bins,
                    "row_seconds": DURATION / rows,
                    "planes": ["mean"],
                }
            )
        (folder / "tiles.bin").write_bytes(body)
        (folder / "index.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tile": 256,
                    "db_low": -150.0,
                    "db_step": 0.5,
                    "window": "hann",
                    "rate_hz": RATE,
                    "centre_hz": CENTRE,
                    "levels": levels,
                    "tiles": tiles,
                    "tile_digests": digests,
                    "gaps": [[3600, RATE // 2]],
                }
            )
        )


def _fill(viewer: Viewer, bench: LongSpectrum) -> tuple[str, str, str]:
    bench.load(
        message(20),
        ("Another invented message", "messages", "example-other", CENTRE, 20.002),
        ("secret", "calls", "dmr", SECRET, 40, HIDDEN),
        alone=True,
    )
    finding = bench.recording()
    pg = viewer.pg
    pg.execute("UPDATE recording SET seconds=%s WHERE uid=%s", (DURATION, finding))
    [(key, secret)] = pg.execute(
        """SELECT min(e.event_key) FILTER (WHERE e.sample_start=%s),
            min(e.event_key) FILTER (WHERE e.encrypted) FROM event e JOIN recording r
            ON e.recording_id=r.id WHERE r.uid=%s""",
        (20 * RATE, finding),
    ).fetchall()
    pg.execute(
        "UPDATE event SET checked='failed' WHERE recording_id=(SELECT id FROM recording WHERE uid=%s) AND sample_start=%s",
        (finding, round(20.002 * RATE)),
    )
    pg.execute(
        """WITH who AS (INSERT INTO party(scheme,value) VALUES ('example-radio','EX-W1') RETURNING id)
        INSERT INTO event_party(event_id,party_id,role,t)
        SELECT e.id,who.id,'sender',e.t FROM event e,who WHERE e.event_key=%s""",
        (key,),
    )
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT r.start + g.second*interval '1 second',round(g.second*r.rate),g.frequency,
            g.key::uuid,decode(g.key||g.key,'hex'),r.id,e.decoder_id,e.protocol_id,'frame','passed'
        FROM recording r JOIN event e ON e.recording_id=r.id AND e.event_key=%s
        CROSS JOIN (SELECT md5('invented workbench frame '||i) AS key,
            CASE WHEN i<=3 THEN 20.31+i*0.001 ELSE 60+(i-4)*7139.0/(%s-4) END AS second,
            CASE WHEN i<=3 THEN %s+1000 ELSE %s+(i%%15-7)*5200 END AS frequency
            FROM generate_series(1,%s) g(i)) g WHERE r.uid=%s""",
        (key, DENSE, CENTRE, CENTRE, DENSE, finding),
    )
    pg.execute("ANALYZE event")
    return finding.hex, key, secret


@contextmanager
def with_spectrum(viewer: Viewer) -> Generator[tuple[Viewer, str, str, str]]:
    """Use the run's own database with a separate server that has the clips root set up."""
    from tools.viewer.run import Viewer

    with TemporaryDirectory() as name:
        folder = Path(name)
        (folder / "sets").mkdir()
        world = cast("World", SimpleNamespace(pg=viewer.pg, folder=folder))
        bench = LongSpectrum(world, folder / "sets")
        recording, key, secret = _fill(viewer, bench)
        cut = Cut(19, 3, wave=tone(-1650, -68))
        # Even a stale set that claims this cut exists must not show its encrypted region.
        bench.write(
            [cut, Cut(25, 3, wave=tone(1650, -68)), Cut(39, 3, centre=SECRET)],
            info={"recording_uid": digest("recording 1"), "source_samples": DURATION * RATE},
        )

        async def catalogue() -> bool:
            db = Database(viewer.pg.info.dsn, viewer.pg.info.dsn)
            await db.open()
            try:
                return await media.catch_up(db, bench.root)
            finally:
                await db.close()

        with ThreadPoolExecutor(1) as other:  # Playwright is running an event loop on this thread.
            assert other.submit(lambda: asyncio.run(catalogue())).result(90)
        viewer.pg.execute("SET search_path=radio,public")
        roots = "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
        with servers.viewer(folder, servers.as_reader(viewer.pg.info.dsn), roots) as url:
            yield Viewer(url, viewer.theme, viewer.pg), recording, key, secret
