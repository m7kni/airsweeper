"""Opt-in synthetic receiver for exercising the control plane without a device."""

from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg

from airsweeper.heartbeats import Capabilities
from airsweeper.listen_search import private
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream

if TYPE_CHECKING:
    from airsweeper.pinned_spool import Outbox

_PIN = 100_000_000
_SWEEP = (_PIN, _PIN + 48_000, _PIN + 96_000)


def register(pg: psycopg.Connection, slot: int, radio: Capabilities) -> int:
    """Return a new fencing generation, keeping any assignment for this slot."""
    with pg.transaction():
        row = pg.execute(
            """INSERT INTO control.agent AS a
            (slot,generation,sequence,low_hz,high_hz,rates,usable)
            VALUES (%s,1,0,%s,%s,%s,%s) ON CONFLICT (slot) DO UPDATE SET
            generation=a.generation+1,sequence=0,received=clock_timestamp(),
            low_hz=excluded.low_hz,high_hz=excluded.high_hz,rates=excluded.rates,
            usable=excluded.usable,applied=NULL,centre_hz=NULL RETURNING generation""",
            (slot, radio.low_hz, radio.high_hz, list(radio.rates), radio.usable),
        ).fetchone()
        assert row
        return row[0]


class SyntheticAgent:
    """Read one bounded chunk per heartbeat, without restarting the source on a change."""

    def __init__(self, pg: psycopg.Connection, slot: int, spool: Outbox | None = None) -> None:
        self.slot = slot
        self.generation = register(pg, slot, Capabilities(_PIN, _SWEEP[-1], (48_000,), 1))
        self.spool = spool
        self.pinned_until = 0.0
        source = SyntheticStream(
            _PIN if spool else _PIN + 1000, chunk_samples=48_000, test_burst=bool(spool)
        )
        self.session = Synthetic(source).start(SessionConfig(_PIN, 48_000, 0))
        self.captured = False

    def step(self, pg: psycopg.Connection) -> IQChunk:
        """Acknowledge an assignment only after reading at the requested tuning."""
        with pg.transaction():
            row = pg.execute(
                """SELECT mode,revision,sequence FROM control.agent
                WHERE slot=%s AND generation=%s""",
                (self.slot, self.generation),
            ).fetchone()
        if not row:
            raise ValueError("another session owns this radio")
        mode, revision, sequence = row
        self.pinned_until = time.monotonic() + 10 if mode == "pinned" else 0.0
        self.session.retune(_PIN if mode == "pinned" else _SWEEP[sequence % len(_SWEEP)])
        chunk = next(self.session)
        # Seal locally before the next network operation. A lost acknowledgement
        # must neither lose the completed call nor generate a second one this tick.
        if self.spool and mode == "pinned":
            self.spool.capture(chunk)
            self.captured = True
        with pg.transaction():
            result = pg.execute(
                """UPDATE control.agent SET sequence=sequence+1,received=clock_timestamp(),
                applied=%s,centre_hz=%s WHERE slot=%s AND generation=%s AND sequence=%s""",
                (revision, chunk.config.centre_hz, self.slot, self.generation, sequence),
            )
            if not result.rowcount:
                raise ValueError("another session owns this radio")
        if self.spool:
            self.spool.flush(pg)
        self.captured = False
        return chunk

    def disconnected(self) -> None:
        """Keep the last pinned tuning only until its heartbeat would expire."""
        if self.spool and not self.captured and time.monotonic() < self.pinned_until:
            self.spool.capture(next(self.session))
        self.captured = False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", type=Path, required=True)
    parser.add_argument("--slot", type=int, required=True)
    parser.add_argument(
        "--spool",
        type=Path,
        help="opt in to saving synthetic calls and flushing them to this database",
    )
    args = parser.parse_args()
    try:
        serve(args.dsn_file, args.slot, args.spool)
    except ValueError as exc:
        parser.error(str(exc))


def serve(dsn_file: Path, slot: int, folder: Path | None) -> None:
    """Run the synthetic agent until interrupted. Only explicit control mode connects."""
    try:
        from airsweeper.pinned_spool import Outbox

        spool = Outbox(folder) if folder else None
        dsn = private(dsn_file)
        pg = psycopg.connect(dsn, autocommit=True, connect_timeout=3)
        try:
            agent = SyntheticAgent(pg, slot, spool)
            try:
                while True:
                    try:
                        if pg.closed:
                            pg = psycopg.connect(dsn, autocommit=True, connect_timeout=3)
                        agent.step(pg)
                    except psycopg.OperationalError:
                        pg.close()
                        agent.disconnected()
                    time.sleep(1)
            finally:
                agent.session.stop()
        finally:
            pg.close()
    except KeyboardInterrupt:
        return
    except (OSError, ValueError, psycopg.Error, sqlite3.Error) as exc:
        raise ValueError(f"cannot run the synthetic agent ({type(exc).__name__})") from exc


if __name__ == "__main__":
    main()
