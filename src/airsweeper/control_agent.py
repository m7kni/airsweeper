"""Follow viewer assignments. The standalone module uses only an invented receiver."""

from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import Timer
from typing import TYPE_CHECKING

import psycopg

from airsweeper.heartbeats import Capabilities
from airsweeper.listen_search import private
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream

if TYPE_CHECKING:
    from airsweeper.config import Radio
    from airsweeper.pinned_spool import Outbox
    from airsweeper.sources.session import SourceSession

_PIN = 100_000_000
_SPAN = 96_000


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


class ControlAgent:
    """Follow assignments within the three centres authorised by the local operator."""

    def __init__(
        self,
        pg: psycopg.Connection,
        slot: int,
        session: SourceSession,
        limits: Capabilities,
        spool: Outbox | None = None,
    ) -> None:
        self.slot = slot
        self.generation = register(pg, slot, limits)
        self.sweep = (limits.low_hz, limits.low_hz + _SPAN // 2, limits.high_hz)
        self.spool = spool
        self.pinned_until = 0.0
        self.session = session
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
        centre = self.sweep[0 if mode == "pinned" else sequence % len(self.sweep)]
        self.session.retune(centre)
        chunk = next(self.session)
        if chunk.config.centre_hz != centre:
            raise ValueError("receiver did not apply the requested tuning")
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


class SyntheticAgent(ControlAgent):
    """Exercise assignment and optional call ingest with an invented signal."""

    def __init__(self, pg: psycopg.Connection, slot: int, spool: Outbox | None = None) -> None:
        source = SyntheticStream(
            _PIN if spool else _PIN + 1000, chunk_samples=48_000, test_burst=bool(spool)
        )
        session = Synthetic(source).start(SessionConfig(_PIN, 48_000, 0))
        try:
            super().__init__(
                pg, slot, session, Capabilities(_PIN, _PIN + _SPAN, (48_000,), 1), spool
            )
        except BaseException:
            session.stop()
            raise


@contextmanager
def _control_deadline(pg: psycopg.Connection) -> Generator[None]:
    """Break a stalled control exchange even if the server cannot answer a cancel."""
    # A statement timeout alone cannot wake libpq on a silent connection. Keep a
    # duplicate so a concurrent disconnect cannot redirect shutdown to a reused fd.
    with socket.socket(fileno=os.dup(pg.fileno())) as channel:

        def interrupt() -> None:
            with suppress(OSError):  # The peer may have disconnected first.
                channel.shutdown(socket.SHUT_RDWR)

        timer = Timer(5, interrupt)
        timer.start()
        try:
            yield
        finally:
            timer.cancel()
            timer.join()


def _receive(pg: psycopg.Connection, slot: int, radio: Radio, centre: int) -> None:
    from airsweeper.agent_pool import Claimed

    gain = 0 if isinstance(radio.gain, str) else radio.gain
    config = SessionConfig(centre, radio.rate_hz, gain)
    end = centre + _SPAN
    session = Claimed(replace(radio, bias_t=False), config, sweep_end=end)
    try:
        rate = session.config.rate_hz
        limits = Capabilities(centre, end, (rate,), session.usable / rate)
        with _control_deadline(pg):
            agent = ControlAgent(pg, slot, session, limits)
        while True:
            with _control_deadline(pg):
                agent.step(pg)
            # Drain push drivers between heartbeats and yield to planned recordings.
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                next(session)
    finally:
        session.stop()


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


def serve(
    dsn_file: Path,
    slot: int,
    folder: Path | None,
    *,
    radio: Radio | None = None,
    centre: int = _PIN,
) -> None:
    """Run until interrupted. Release a physical receiver on loss of control."""
    if radio is not None:
        if folder or radio.driver != "airspy" or radio.bias_t:
            raise ValueError(
                "viewer control requires an Airspy with antenna power off and no spool"
            )
        if radio.rate_hz < 1_000_000:
            raise ValueError("set an Airspy rate_hz of at least 1000000 for viewer control")
    try:
        from airsweeper.pinned_spool import Outbox

        spool = Outbox(folder) if folder else None
        dsn = private(dsn_file)
        pg = psycopg.connect(dsn, autocommit=True, connect_timeout=3)
        try:
            if radio is not None:
                return _receive(pg, slot, radio, centre)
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
        raise ValueError(f"cannot run the viewer agent ({type(exc).__name__})") from exc


if __name__ == "__main__":
    main()
