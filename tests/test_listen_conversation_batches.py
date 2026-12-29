"""Count the replica writer's batches against a real search database."""

from collections import Counter
from datetime import UTC, datetime, timedelta

from airsweeper import listen_search
from airsweeper.listen_conversations import rebuild

pytest_plugins = ["tests.test_listen_search"]


class _Transport:
    """Count insert calls while applying the parameterised SQL with foreign keys enabled."""

    def __init__(self, db, writes):
        self.db = db
        self.writes = writes

    def cursor(self):
        return _Transport(self.db.cursor(), self.writes)

    def transaction(self):
        return self.db.transaction()

    def __enter__(self):
        self.db.__enter__()
        return self

    def __exit__(self, *exc):
        return self.db.__exit__(*exc)

    def copy(self, sql):
        return self.db.copy(sql)

    def _sql(self, sql):
        for statement in sql.split(";"):
            if statement.strip().startswith("INSERT INTO "):
                self.writes[statement.split()[2]] += 1
        return sql

    def execute(self, sql, parameters=()):
        return self.db.execute(self._sql(sql), parameters)

    def executemany(self, sql, parameters):
        return self.db.executemany(self._sql(sql), parameters)


def test_replica_batches_writes(postgres):
    start = datetime(2000, 1, 1, tzinfo=UTC)

    def stamp(second):
        return start + timedelta(seconds=second)

    # The first receiver's copy is at the end of a batch. The better copy arrives
    # in the next batch, and the final singleton needs a partial batch of its own.
    times = [i * 10 for i in range(499)] + [4990, 4990.05, *range(4992, 5990, 2), 6000]
    db, _ = postgres
    listen_search.initialise(db)
    with db.transaction():
        db.execute("INSERT INTO protocol(name,family) VALUES ('dmr','voice')")
        db.execute("INSERT INTO decoder(name,version) VALUES ('example','1')")
        db.execute("""INSERT INTO recording(uid,path,radio,start)
            SELECT gen_random_uuid(),name,name,'2000-01-01'
            FROM (VALUES ('first'),('second')) AS names(name)""")
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO event(id,event_key_bytes,t,freq_hz,seconds,fields,recording_id,
                    protocol_id,decoder_id,kind,checked,uid) OVERRIDING SYSTEM VALUE
                SELECT %s,%s,%s,100000,1,%s::jsonb,r.id,p.id,d.id,'call','none',gen_random_uuid()
                FROM recording r,protocol p,decoder d
                WHERE r.radio=%s AND p.name='dmr' AND d.name='example'""",
                [
                    (
                        i,
                        i.to_bytes(32),
                        stamp(second),
                        '{"group":true,"destination":"group","source":"reply"}'
                        if 502 <= i <= 1000
                        else '{"group":true,"destination":"group","source":"first"}',
                        "second" if i == 501 else "first",
                    )
                    for i, second in enumerate(times, 1)
                ],
            )
        db.execute("""INSERT INTO call(event_id,status,slot,mp3,audio_seconds,
            observed_encrypted,observed_available,restricted)
            SELECT id,'audio',1,CASE id WHEN 501 THEN 'copy' END,1,false,id=501,false FROM event""")
        writes = Counter()
        counts = rebuild(_Transport(db, writes), replica=True, overrides=("dmr=3",))
        assert counts == {"calls": 1001, "copies": 1, "group": 501}
        assert db.execute(
            "SELECT half_seconds,total FROM conversation_gaps ORDER BY 1"
        ).fetchall() == [
            (2, 499),
            (18, 499),
            (22, 1),
        ]
        assert db.execute("""SELECT id,start_utc,end_utc,ordinal,call,copy_of,speaker,gap_seconds
            FROM conversation_parts ORDER BY start_utc,id,ordinal""").fetchall() == [
            *[
                (f"{i:064x}", stamp(second), stamp(second + 1), 0, i, None, "first", 0)
                for i, second in enumerate(times[:499], 1)
            ],
            (f"{500:064x}", stamp(4990), stamp(5989), 0, 500, 501, "first", 0),
            (f"{500:064x}", stamp(4990), stamp(5989), 1, 501, None, "first", 0),
            *[
                (
                    f"{500:064x}",
                    stamp(4990),
                    stamp(5989),
                    i - 500,
                    i,
                    None,
                    "reply",
                    0.95 if i == 502 else 1,
                )
                for i in range(502, 1001)
            ],
            (f"{1001:064x}", stamp(6000), stamp(6001), 0, 1001, None, "first", 0),
        ]
        assert 0 < writes["conversations"] <= 3 and 0 < writes["conversation_members"] <= 3, (
            "expected at most three write calls per replica table"
        )
