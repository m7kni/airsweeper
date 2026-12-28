"""Preview or deliver checked sonde telemetry to an explicit loopback receiver."""

import argparse
import json
import os
import random
import sqlite3
import stat
import sys
import time
import tomllib
from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection, HTTPException
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from airsweeper import listen_store, sondehub

_ROUTE = "/sondes/telemetry"
_APP_ID = int.from_bytes(b"ASSH", "big")
_BATCH_LIMIT = 100
_ATTEMPTS = 3
_MAX_WAIT = 30
_DECODED = (
    "type",
    "position_format",
    "latitude",
    "longitude",
    "altitude_m",
    "encrypted",
    "protected",
)
_RAW = ("type", "id", "frame", "lat", "lon", "alt", "sats", "datetime", "encrypted", "protected")


class _Stopped(Exception):
    """An error that is safe to print without paths or remote response text."""


class _Rejected(_Stopped):
    """Every attempt was known not to have been accepted."""


def _rows(path: Path) -> Generator[dict[str, object]]:
    if not path.is_file():
        raise _Stopped("choose an existing private listen database")
    # Project only the values the batcher can use. Never fetch the whole report,
    # the recordings table, or any message text. -> retains JSON booleans and nulls.
    fields = ("m.fields -> ?",) * (len(_DECODED) + len(_RAW))
    keys = tuple(f"$.decoded.{key}" for key in _DECODED) + tuple(
        f"$.decoded.telemetry.{key}" for key in _RAW
    )
    with closing(listen_store._open(path, read_only=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        for mode in sondehub.MODES:
            high = db.execute("SELECT max(id) FROM messages WHERE protocol=?", (mode,)).fetchone()[
                0
            ]
            if high is None:
                continue
            utc, ident = "", 0
            while rows := db.execute(
                f"""SELECT m.utc,m.id,m.frequency_hz,m.decoder,m.check_kind,p.latitude,p.longitude,
                    {",".join(fields)}
                    FROM messages m JOIN positions p ON p.message=m.id JOIN runs r ON r.id=m.run
                    WHERE m.protocol=? AND (m.utc,m.id)>(?,?) AND m.id<=?
                    AND m.passed=1 AND m.encrypted=0 AND m.text IS NULL AND m.raw IS NULL
                    AND m.frame_type=m.protocol AND m.variant IS NULL AND p.format=m.protocol
                    AND m.decoder IN ('listen_sondes','packet-'||m.protocol)
                    AND r.program IN ('listen','harvest') AND r.result='ok'
                    AND length(CAST(m.fields AS BLOB))<=65536 AND json_valid(m.fields)
                    ORDER BY m.utc,m.id LIMIT 256""",
                (*keys, mode, utc, ident, high),
            ).fetchall():
                utc, ident = rows[-1][:2]
                for stamp, _, hz, decoder, check, lat, lon, *data in rows:
                    try:
                        decoded = {
                            key: json.loads(value)
                            for key, value in zip(_DECODED, data[: len(_DECODED)], strict=True)
                            if value is not None
                        }
                        decoded["telemetry"] = {
                            key: json.loads(value)
                            for key, value in zip(_RAW, data[len(_DECODED) :], strict=True)
                            if value is not None
                        }
                    except ValueError, RecursionError:
                        continue
                    yield {
                        "mode": mode,
                        "format": mode,
                        "passed": True,
                        "utc": stamp,
                        "frequency_hz": hz,
                        "decoder": decoder,
                        "check": check,
                        "latitude": lat,
                        "longitude": lon,
                        "decoded": decoded,
                    }


def _local(endpoint: object) -> tuple[str, int]:
    if isinstance(endpoint, str):
        url = urlsplit(endpoint)
        port = url.port
        if (
            url.scheme == "http"
            and port
            and url.netloc in (f"127.0.0.1:{port}", f"[::1]:{port}")
            and url.path == _ROUTE
            and not (url.query or url.fragment)
        ):
            return ("::1" if url.netloc.startswith("[") else "127.0.0.1"), port
    raise _Stopped("endpoint needs numeric loopback HTTP, a port and the telemetry path")


def _paused(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM frames WHERE NOT accepted LIMIT 1").fetchone():
        raise _Stopped("a batch has unknown delivery status; check the receiver and keep the state")


@contextmanager
def _ledger(path: Path, receiver: tuple[str, int], callsign: str):
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077 or path.resolve() != path.absolute():
        raise _Stopped("use a state file in a private folder without symlinks")
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise _Stopped("use a private regular state file")
    binding = json.dumps((*receiver, callsign))
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if app == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                db.execute(f"PRAGMA application_id={_APP_ID}")
                db.execute("CREATE TABLE receiver(binding TEXT NOT NULL)")
                db.execute("INSERT INTO receiver VALUES (?)", (binding,))
                db.execute(
                    "CREATE TABLE frames(key BLOB NOT NULL PRIMARY KEY, accepted INTEGER NOT NULL)"
                )
                db.execute("CREATE INDEX pending ON frames(accepted) WHERE NOT accepted")
            elif app != _APP_ID:
                raise _Stopped("use a separate SondeHub state file")
            if db.execute("SELECT binding FROM receiver").fetchone() != (binding,):
                raise _Stopped("state belongs to a different receiver or uploader callsign")
            _paused(db)
        yield db


def _retry_after(value: str | None) -> float:
    if value is None:
        return 0
    if value.isascii() and value.strip().isdigit():
        digits = value.strip().lstrip("0")
        return int(digits or "0") if len(digits) <= 2 else _MAX_WAIT + 1
    try:
        at = parsedate_to_datetime(value)
        if at.tzinfo is not None:
            return max(0, (at - datetime.now(UTC)).total_seconds())
    except ValueError, OverflowError:
        pass
    return 0


def _put(receiver: tuple[str, int], batch: sondehub.Batch) -> tuple[int | None, str | None]:
    # Connect separately: only an error before writing can be retried on a broken socket.
    # A direct numeric connection neither reads proxy settings nor follows redirects.
    with closing(HTTPConnection(*receiver, timeout=5)) as client:
        try:
            client.connect()
        except OSError:
            return None, None
        try:
            client.request("PUT", _ROUTE, batch.body, batch.headers)
            with closing(client.getresponse()) as response:
                return response.status, response.getheader("Retry-After")
        except OSError, HTTPException:
            raise _Stopped(
                "delivery status is unknown; check the receiver and keep the state"
            ) from None


def _send(receiver: tuple[str, int], batch: sondehub.Batch) -> None:
    for attempt in range(_ATTEMPTS):
        status, after = _put(receiver, batch)
        if status in (200, 204):
            return
        if status is not None and status != 429:
            raise _Stopped(f"receiver returned HTTP {status}; check delivery and keep the state")
        delay = _retry_after(after)
        if delay > _MAX_WAIT:
            raise _Rejected("receiver retry delay is too long; try again later")
        if attempt + 1 < _ATTEMPTS:
            time.sleep(max(delay, random.uniform(0.5, 1) * 2**attempt))
    raise _Rejected("receiver unavailable after three attempts; try again later")


def _deliver(db: sqlite3.Connection, receiver: tuple[str, int], batch: sondehub.Batch) -> None:
    keys = [(key,) for key in batch.keys]
    with db:
        db.execute("BEGIN IMMEDIATE")
        _paused(db)
        db.executemany("INSERT INTO frames VALUES (?,0)", keys)
    try:
        _send(receiver, batch)
    except _Rejected:
        with db:
            db.executemany("DELETE FROM frames WHERE key=? AND NOT accepted", keys)
        raise
    with db:
        db.executemany("UPDATE frames SET accepted=1 WHERE key=?", keys)


def _settings(path: Path | None) -> dict:
    if path is None:
        return {}
    with path.open("rb") as stream:
        settings = tomllib.load(stream).get("sondehub", {})
    if not isinstance(settings, dict) or not isinstance(settings.get("enabled", False), bool):
        raise _Stopped("set sondehub.enabled to true or false")
    return settings


def _grid(settings: dict) -> sondehub.ReceiverGrid | None:
    receiver = settings.get("receiver", {})
    if not isinstance(receiver, dict) or not isinstance(receiver.get("enabled", False), bool):
        raise _Stopped("set sondehub.receiver.enabled to true or false")
    if receiver.get("enabled") is not True:
        return None
    return sondehub.ReceiverGrid(receiver["latitude"], receiver["longitude"], receiver["degrees"])


def command(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    """Run a one-shot preview or explicitly send to a private loopback receiver."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, help="TOML settings with an opt-in sondehub table")
    parser.add_argument("--database", type=Path, help="private listen or harvest SQLite results")
    parser.add_argument("--state", type=Path, help="private delivery state file for execute mode")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="print counts without sending (default)"
    )
    mode.add_argument(
        "--execute", action="store_true", help="send to the configured loopback receiver"
    )
    args = parser.parse_args(argv)
    try:
        settings = _settings(args.config)
        if settings.get("enabled") is not True:
            if args.execute:
                raise _Stopped("set sondehub.enabled before execute mode")
            print("SondeHub disabled")
            return 0
        database = args.database
        callsign = settings.get("uploader_callsign")
        if database is None or not isinstance(callsign, str):
            raise _Stopped("set a database and a public uploader callsign")
        grid = _grid(settings)
        receiver = _local(settings.get("endpoint")) if args.execute else None
        if receiver is not None and (
            args.state is None or args.state.resolve() == database.resolve()
        ):
            raise _Stopped("execute mode needs a separate private state file")
        state = (
            _ledger(args.state, receiver, callsign) if receiver is not None else nullcontext(None)
        )
        count = total = 0
        with state as db, closing(_rows(database)) as rows:

            def unseen(key: bytes) -> bool:
                return (
                    db is None
                    or db.execute("SELECT 1 FROM frames WHERE key=?", (key,)).fetchone() is None
                )

            prepared = sondehub.batches(
                rows,
                enabled=True,
                uploader_callsign=callsign,
                share_location=grid,
                batch_size=settings.get("batch_size", 100),
                include=unseen,
            )
            for batch in islice(prepared, _BATCH_LIMIT):
                if db is not None and receiver is not None:
                    _deliver(db, receiver, batch)
                total += batch.frames
                count += 1
        print(
            f"SondeHub {'sent' if args.execute else 'preview'}: {total} frames in {count} batches"
        )
        if count == _BATCH_LIMIT:
            print("SondeHub batch limit reached")
        return 0
    except _Stopped as error:
        print(f"SondeHub: {error}", file=sys.stderr)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        print(
            f"SondeHub: check private inputs and settings ({type(error).__name__})", file=sys.stderr
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(command())
