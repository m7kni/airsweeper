"""Populate measured shapes through the operator CLI on an invented search copy."""

import json
import subprocess
import sys
from pathlib import Path
from stat import S_IMODE

from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_unknown import family

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "airsweeper", "viewer", "backfill-unknown-shapes", *args],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )


def test_unknown_shape_backfill_batch_cap(tmp_path: Path) -> None:
    # Deliberately invalid config: even the accepted limit cannot connect to a database.
    config = tmp_path / "viewer.toml"
    config.write_text("[invalid")
    args = ("--config", str(config), "--checkpoint", str(tmp_path / "progress"), "--apply")
    accepted = cli(*args, "--batches", "1000")
    assert accepted.returncode == 1, "viewer unknown shape backfill does not accept --batches"
    for value in ("0", "1001"):
        rejected = cli(*args, "--batches", value)
        assert rejected.returncode == 2 and "batch count must be from 1 to 1000" in rejected.stderr


def test_unknown_shape_backfill(world: World) -> None:
    assert cli("--help").returncode == 0, "viewer unknown shape backfill command is unavailable"
    pg = world.pg
    load(world, family(size=8))
    catch_up(world)
    keys = [
        key for (key,) in pg.execute("SELECT key FROM viewer_derived.unknown_signal ORDER BY key")
    ]
    assert len(keys) == 8
    # One stale projected row and a different recording's copy of an otherwise matching key.
    pg.execute(
        "DELETE FROM radio.signal_shape WHERE event_id=(SELECT id FROM radio.event WHERE event_key=%s)",
        (keys[0],),
    )
    pg.execute(
        """INSERT INTO viewer_derived.unknown_signal(recording,key,t,family)
        SELECT '00000000-0000-0000-0000-000000000000',key,t,family
        FROM viewer_derived.unknown_signal WHERE key=%s""",
        (keys[2],),
    )
    # A valid source outside the projection is not inserted by the backfill.
    pg.execute("DELETE FROM viewer_derived.unknown_signal WHERE key=%s", (keys[7],))
    for key, (evidence, occupied, line) in zip(
        keys[1:],
        [
            ("named", 100, 16),
            ("structured", 120, 32),
            ("strong", 140, 64),
            ("strong", 160, 96),
            ("structured", "NaN", "Infinity"),
            ("strong", -10, 0),
            ("strong", 180, 128),
        ],
        strict=True,
    ):
        pg.execute(
            """UPDATE radio.signal_shape s SET (evidence,occupied_hz,line_hz)=(%s,%s::real,%s::real)
            FROM radio.event e WHERE e.id=s.event_id AND e.event_key=%s""",
            (evidence, occupied, line, key),
        )
    pg.execute("UPDATE viewer_derived.unknown_signal SET occupied_hz=77 WHERE key=%s", (keys[3],))
    pg.execute("""INSERT INTO viewer_derived.unknown_move(recording,key,t,family,joined)
        SELECT recording,key,t,family,true FROM viewer_derived.unknown_signal""")

    def facts() -> list:
        return pg.execute("""SELECT to_jsonb(u)-'occupied_hz'-'line_hz'
            FROM viewer_derived.unknown_signal u ORDER BY recording,key""").fetchall()

    def shapes() -> list:
        return pg.execute("""SELECT occupied_hz,line_hz,xmin::text
            FROM viewer_derived.unknown_signal ORDER BY recording,key""").fetchall()

    def other_tables() -> list:
        return [
            pg.execute(f"SELECT to_jsonb(r) FROM {table} r ORDER BY to_jsonb(r)").fetchall()
            for table in (
                "radio.signal_shape",
                "viewer.edit",
                "viewer_derived.loaded",
                "viewer_derived.unknown_move",
                "viewer_derived.search_item",
            )
        ]

    def layout() -> list:
        return pg.execute("""SELECT c.oid,c.relname,c.relfilenode,c.relacl,a.attname,a.atttypid
            FROM pg_class c LEFT JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0
            WHERE c.relnamespace IN ('viewer'::regnamespace,'viewer_derived'::regnamespace)
            ORDER BY c.oid,a.attnum""").fetchall()

    before = facts(), other_tables(), layout()
    checkpoint = world.folder / "shapes.json"
    untouched = shapes()
    without_apply = cli("--config", str(world.config), "--checkpoint", str(checkpoint))
    assert without_apply.returncode == 2 and "--apply" in without_apply.stderr
    assert not checkpoint.exists() and shapes() == untouched

    def run(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return cli(
            "--config",
            str(world.config),
            "--checkpoint",
            str(path),
            "--batch-size",
            "2",
            "--apply",
            *args,
        )

    def batch(path: Path, *args: str, scanned: int, updated: int, done: bool = False) -> None:
        result = run(path, *args)
        assert result.returncode == 0, result.stderr
        assert not result.stderr
        assert json.loads(result.stdout) == {"scanned": scanned, "updated": updated, "done": done}

    batch(checkpoint, scanned=2, updated=0)  # The default is one entirely unmatched page.
    assert S_IMODE(checkpoint.stat().st_mode) == 0o600
    unmatched = checkpoint.read_bytes()

    def refused(result: subprocess.CompletedProcess[str]) -> None:
        assert result.returncode == 1 and not result.stdout
        assert "Could not backfill unknown shapes" in result.stderr
        assert not any(key in result.stderr for key in keys)

    # An exposed checkpoint must not be read or advanced, even on a page with a match.
    before_refusal = shapes()
    checkpoint.chmod(0o644)
    refused(run(checkpoint, "--batches", "3"))
    assert (shapes(), checkpoint.read_bytes()) == (before_refusal, unmatched)
    checkpoint.chmod(0o600)

    # Page two commits even if page three fails in the same invocation.
    pg.execute("ALTER TABLE viewer_derived.unknown_signal ADD CHECK (line_hz <> 96)")
    refused(run(checkpoint, "--batches", "3"))
    assert [row[:2] for row in shapes()] == [(None, None)] * 3 + [(120, 32), (77, None)] + [
        (None, None)
    ] * 3
    assert S_IMODE(checkpoint.stat().st_mode) == 0o600 and checkpoint.read_bytes() != unmatched

    # Retrying a failed page cannot advance the file or leave part of that page committed.
    previous = shapes(), checkpoint.read_bytes()
    refused(run(checkpoint))
    assert (shapes(), checkpoint.read_bytes()) == previous
    pg.execute(
        "ALTER TABLE viewer_derived.unknown_signal DROP CONSTRAINT unknown_signal_line_hz_check"
    )

    # Raise the same SQLSTATE as a statement timeout without waiting for the timer.
    pg.execute("""CREATE FUNCTION viewer_derived.cancel_shape_batch() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE query_canceled USING MESSAGE='invented server detail', DETAIL=NEW.key;
        END; $$;
        CREATE TRIGGER cancel_shape_batch BEFORE UPDATE ON viewer_derived.unknown_signal
        FOR EACH ROW EXECUTE FUNCTION viewer_derived.cancel_shape_batch()""")
    cancelled = run(checkpoint)
    assert cancelled.returncode == 1 and not cancelled.stdout
    assert "same checkpoint" in cancelled.stderr and "smaller --batch-size" in cancelled.stderr, (
        "cancellation did not recommend the same checkpoint and smaller batch size"
    )
    assert not any(
        value in cancelled.stderr
        for value in ("invented server detail", str(checkpoint), str(world.config), *keys)
    )
    assert (shapes(), checkpoint.read_bytes()) == previous
    pg.execute("DROP TRIGGER cancel_shape_batch ON viewer_derived.unknown_signal")

    batch(checkpoint, "--batches", "10", scanned=4, updated=2, done=True)
    assert [row[:2] for row in shapes()] == [(None, None)] * 3 + [
        (120, 32),
        (77, 64),
        (160, 96),
    ] + [(None, None)] * 2
    assert (facts(), other_tables(), layout()) == before

    # The output of the same viewer reader changes without refreshing any steps.
    reply = world.browser().get("/api/v1/unknown", params={"occupied_hz": "120", "explained": "1"})
    assert reply.status_code == 200
    assert [(row["key"], row["line_hz"]) for row in reply.json()["items"]] == [(keys[2], 32)]

    result = shapes()
    retry = world.folder / "retry.json"
    batch(retry, "--batches", "2", scanned=4, updated=0)
    batch(retry, "--batches", "10", scanned=4, updated=0, done=True)
    assert shapes() == result
