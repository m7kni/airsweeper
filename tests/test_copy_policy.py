"""Exercise receiver metadata across radio schema upgrades and repeat loads."""

import pytest

from airsweeper import listen_search, listen_store
from airsweeper.harvest import mark_copies
from airsweeper.viewer import migrate

pytest_plugins = ["tests.test_listen_search"]
POLICY = "0100_copy-policy"


@pytest.mark.parametrize("populated", [False, True])
def test_copy_policy_upgrade(postgres, tmp_path, populated):
    pg, _ = postgres
    if populated:
        with pg.transaction():
            migrate.apply(pg, "radio", only=set(migrate._scripts("radio")) - {POLICY})
    else:
        listen_search.initialise(pg)
    pg.execute("SET search_path=radio,public")
    if pg.execute("SELECT to_regclass('radio.encrypted_copy')").fetchone() == (None,):
        # Older writers installed the ledger on the first operator decision.
        pg.execute(mark_copies.SCHEMA, prepare=False)
    path = tmp_path / "calls.db"
    row = {
        "mode": "dmr",
        "frequency_hz": 440000000,
        "seconds": 2,
        "utc": "2026-01-01T00:00:00Z",
        "recording": "one",
        "slot": 1,
        "status": "audio",
        "file": "placeholder.mp3",
        "encrypted": False,
    }
    (tmp_path / row["file"]).touch()

    def load(batch):
        with listen_store.run(path, {}) as (db, run):
            listen_store.write(
                db,
                run,
                tmp_path,
                [("calls", dict(row, snr_db=batch)), ("calls", dict(row, slot=2))],
            )
        listen_search.sync(pg, path)

    load(1)
    event, key, recording = pg.execute("""SELECT e.id,e.event_key,r.uid FROM event e
        JOIN recording r ON r.id=e.recording_id JOIN call c ON c.event_id=e.id
        WHERE e.kind='call' AND c.slot=1""").fetchone()
    pg.execute(
        """INSERT INTO encrypted_copy(recording,event_key,status,encrypted)
        VALUES (%s,%s,'audio',false)""",
        (recording, key),
    )
    pg.execute("SELECT encrypted_copy_mark(%s::bigint[])", ([event],))
    if populated:
        assert pg.execute("SELECT mp3 IS NOT NULL FROM encrypted_copy").fetchone() == (True,)
        pg.execute("""INSERT INTO encrypted_copy(recording,event_key,status,encrypted,mp3)
            VALUES (gen_random_uuid(),'absent','audio',false,'old.mp3')""")

    def check():
        assert pg.execute("SELECT count(*),count(mp3) FROM encrypted_copy").fetchone() == (
            1 + int(populated),
            0,
        )
        assert pg.execute("""SELECT e.event_key,e.encrypted,c.status,c.mp3,
            e.fields ?| ARRAY['file','mp3'] FROM event e JOIN call c ON c.event_id=e.id
            WHERE c.slot=1""").fetchall() == [(key, True, "encrypted-skip", None, False)]

        assert pg.execute("""SELECT e.encrypted,c.mp3 IS NOT NULL,e.fields->>'file'
            FROM event e JOIN call c ON c.event_id=e.id WHERE c.slot=2""").fetchall() == [
            (False, True, row["file"])
        ]

    listen_search.initialise(pg)
    check()
    for batch in (2, 3):
        load(batch)
        check()
        listen_search.initialise(pg)
        check()
    assert pg.execute("SELECT count(*) FROM migration WHERE name=%s", (POLICY,)).fetchone() == (1,)
    assert (tmp_path / row["file"]).exists()
