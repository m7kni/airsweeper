"""Exercise online maintenance against both migrated search layouts."""

import os
from pathlib import Path

import pytest

from airsweeper import cli, listen_search
from airsweeper.harvest import replica
from airsweeper.viewer import migrate
from tests.viewer.data import servers, stores


def test_requires_private_connection(tmp_path: Path) -> None:
    path = tmp_path / "maintenance.dsn"
    path.touch(mode=0o600)
    args = ["viewer", "maintain", str(path), "--data", str(tmp_path)]
    assert cli.main(args) == cli.USAGE
    path.write_text("dbname=example")
    path.chmod(0o644)
    assert cli.main(args) == cli.FAILED


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
@pytest.mark.parametrize("monthly", [False, True], ids=["plain", "monthly"])
def test_maintain(tmp_path: Path, monthly: bool, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "maintenance.dsn"
    path.touch(mode=0o600)
    args = ["viewer", "maintain", str(path), "--data", str(tmp_path)]
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        path.write_text(dsn)
        if monthly:
            replica.initialise(pg)
            pg.execute("SELECT radio.ensure_telemetry_month('2025-01-01')")
        else:
            listen_search.initialise(pg)
            listen_search.sync(pg, next(stores(tmp_path)))
        with pg.transaction():
            migrate.lock(pg)
            migrate.finish(pg, pg.info.user)
        pg.execute('CREATE TABLE viewer_derived."Test Table" (n int)')
        pg.execute("""CREATE FUNCTION public.require_online() RETURNS event_trigger
            LANGUAGE plpgsql AS $$ BEGIN
                IF current_query() NOT ILIKE '%CONCURRENTLY%' THEN
                    RAISE EXCEPTION 'blocking index build';
                END IF;
            END $$;
            CREATE EVENT TRIGGER online ON ddl_command_start WHEN TAG IN ('CREATE INDEX')
                EXECUTE FUNCTION public.require_online()""")

        def indexes():
            return dict(
                pg.execute("""SELECT indexrelid::regclass::text, indexrelid
                FROM pg_index WHERE indrelid IN (SELECT oid FROM pg_class
                    WHERE relnamespace='radio'::regnamespace) AND indisvalid""").fetchall()
            )

        def statistics():
            return dict(
                pg.execute("""SELECT relname, analyze_count FROM pg_stat_user_tables
                WHERE schemaname IN ('radio','viewer_derived')""").fetchall()
            )

        before = indexes()
        assert "event_uid" in before
        event = "hot_event" if monthly else "event"
        tables = {event, "Test Table"}
        expected = {"event_words": event}
        if monthly:
            tables.update({"reading_minute", "frame_202501", "burst_202501"})
            expected["reading_searched"] = "reading_minute"
        for run in range(2):
            old = statistics()
            assert cli.main(args) == cli.OK
            after = statistics()
            for table in tables:
                assert after[table] == old[table] + 1
            current = indexes()
            assert current.keys() == before.keys() | expected.keys()
            assert before.items() <= current.items()
            if not run:
                before = current
            assert (
                dict(
                    pg.execute("""SELECT indexname, tablename FROM pg_indexes
                WHERE schemaname='radio' AND indexname IN ('event_words','reading_searched')""")
                )
                == expected
            )

        # IF NOT EXISTS must not hide an index of the same name on another table.
        pg.execute("DROP EVENT TRIGGER online")
        pg.execute("DROP INDEX radio.event_words")
        pg.execute("CREATE INDEX event_words ON radio.recording(id)")
        assert cli.main(args) == cli.FAILED
        assert "radio.event_words" in capsys.readouterr().err
