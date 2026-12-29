"""Install the private speaker schema alongside the dedicated monthly replica."""

from airsweeper.harvest import replica

pytest_plugins = ["tests.test_listen_search"]


def test_voice_migration_replay(postgres):
    pg, _ = postgres
    replica.initialise(pg)
    assert pg.execute("SELECT to_regclass('radio.hot_event') IS NOT NULL").fetchone() == (True,)
    ledger = "SELECT checksum,at FROM radio.migration WHERE name='0086_speaker-profiles'"
    installed = pg.execute(ledger).fetchall()
    assert len(installed) == 1, "speaker migration missing from dedicated replica"
    assert pg.execute("SELECT enabled,configured,revision FROM radio.voice_policy").fetchall() == [
        (True, True, 0)
    ]
    assert pg.execute("""SELECT indexdef LIKE '%USING hnsw (exemplar halfvec_cosine_ops)%'
        FROM pg_indexes WHERE schemaname='radio' AND indexname='voice_near'""").fetchall() == [
        (True,)
    ]
    pg.execute("UPDATE radio.voice_policy SET enabled=false,revision=1")
    replica.initialise(pg)
    assert pg.execute(ledger).fetchall() == installed
    assert pg.execute("SELECT enabled,revision FROM radio.voice_policy").fetchall() == [(False, 1)]
