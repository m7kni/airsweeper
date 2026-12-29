"""Opt-in synthetic receiver for exercising the control plane without a device."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import psycopg

from airsweeper.heartbeats import Capabilities
from airsweeper.listen_search import private
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.synthetic_session import SyntheticStream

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

    def __init__(self, pg: psycopg.Connection, slot: int) -> None:
        self.slot = slot
        self.generation = register(pg, slot, Capabilities(_PIN, _SWEEP[-1], (48_000,), 1))
        self.session = SyntheticStream(_PIN + 1000, chunk_samples=48_000).start(
            SessionConfig(_PIN, 48_000, 0)
        )
        self.sequence = 0

    def step(self, pg: psycopg.Connection) -> IQChunk:
        """Acknowledge an assignment only after reading at the requested tuning."""
        with pg.transaction():
            row = pg.execute(
                """SELECT mode,revision FROM control.agent
                WHERE slot=%s AND generation=%s AND sequence=%s FOR UPDATE""",
                (self.slot, self.generation, self.sequence),
            ).fetchone()
            if not row:
                raise ValueError("another session owns this radio")
            mode, revision = row
            self.session.retune(_PIN if mode == "pinned" else _SWEEP[self.sequence % len(_SWEEP)])
            chunk = next(self.session)
            pg.execute(
                """UPDATE control.agent SET sequence=sequence+1,received=clock_timestamp(),
                applied=%s,centre_hz=%s WHERE slot=%s""",
                (revision, chunk.config.centre_hz, self.slot),
            )
        self.sequence += 1
        return chunk


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", type=Path, required=True)
    parser.add_argument("--slot", type=int, required=True)
    args = parser.parse_args()
    try:
        with psycopg.connect(private(args.dsn_file), autocommit=True, connect_timeout=5) as pg:
            agent = SyntheticAgent(pg, args.slot)
            try:
                while True:
                    agent.step(pg)
                    time.sleep(1)
            finally:
                agent.session.stop()
    except KeyboardInterrupt:
        return
    except (OSError, ValueError, psycopg.Error) as exc:
        parser.error(f"cannot run the synthetic agent ({type(exc).__name__})")


if __name__ == "__main__":
    main()
