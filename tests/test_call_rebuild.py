"""Rebuild the search copy from invented call metadata, without any recordings."""

import random

import pytest

from airsweeper import cli, listen_conversations, listen_search


@pytest.fixture
def replica(postgres_template, tmp_path):
    from tests.viewer.data import servers

    with servers.copy(postgres_template, "calls") as own, servers.connect(own) as pg:
        dsn = tmp_path / "dsn"
        dsn.touch(mode=0o600)
        dsn.write_text(own)
        listen_search.initialise(pg)
        pg.execute("INSERT INTO protocol(name,family) VALUES ('dmr','voice')")
        pg.execute("INSERT INTO decoder(name,version) VALUES ('test','1')")
        pg.execute("""INSERT INTO recording(uid,path,radio,start)
            SELECT gen_random_uuid(),'take'||n,'receiver'||n,'2026-01-01' FROM generate_series(1,8) n""")
        yield pg, dsn


def put(pg, key, receiver, ms, slot, marked, *, available=True, offset=0, historical=False):
    event = pg.execute(
        """INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,seconds,protocol_id,
            decoder_id,kind,checked,encrypted,fields)
        SELECT '2026-01-01'::timestamptz + %s * interval '1 ms',440000000 + %s,
            gen_random_uuid(),%s,r.id,2,p.id,d.id,'call','none',%s,
            jsonb_build_object('source','left','encrypted',%s::boolean)
        FROM recording r,protocol p,decoder d WHERE r.radio=%s AND p.name='dmr' AND d.name='test'
        RETURNING id""",
        (ms, offset, key.to_bytes(32), marked, marked, f"receiver{receiver}"),
    ).fetchone()[0]
    available = available and not marked
    pg.execute(
        """INSERT INTO call(event_id,slot,audio_seconds,status,mp3,observed_encrypted,
            observed_available,restricted,historical_reason) VALUES (%s,%s,2,%s,%s,%s,%s,%s,%s)""",
        (
            event,
            slot,
            "encrypted-skip" if marked else "audio" if available else "unknown",
            "placeholder.mp3" if available else None,
            None if historical else marked,
            None if historical else available,
            marked,
            "accepted_without_observations" if historical else None,
        ),
    )


def snapshot(pg):
    return pg.execute("""SELECT e.event_key,m.conversation,p.event_key,m.ordinal,m.gap_seconds,
               c.observed_encrypted,c.observed_available,c.restricted
        FROM call c JOIN event e ON e.id=c.event_id LEFT JOIN conversation_members m ON m.call=e.id
        LEFT JOIN event p ON p.id=m.copy_of ORDER BY e.event_key""").fetchall()


def test_mixed_rebuild(replica):
    pg, dsn = replica
    put(pg, 1, 1, 0, 1, False)
    put(pg, 2, 2, 10, None, True)
    put(pg, 3, 3, 20, 2, False)
    put(pg, 4, 4, 25, 2, True, historical=True)
    put(pg, 5, 5, 30, 1, False, historical=True)

    def historical():
        return pg.execute("""SELECT record_send(e),record_send(c),c.xmin FROM call c
            JOIN event e ON c.event_id=e.id WHERE c.historical_reason IS NOT NULL
            ORDER BY e.event_key""").fetchall()

    before = historical()
    for _ in range(2):
        assert cli.main(["listen", "conversations", "--dsn-file", str(dsn)]) == 0
        assert historical() == before
        rows = snapshot(pg)
        assert [r[3] for r in rows] == [0, 1, 0, None, None]
        assert rows[1][2] == rows[0][0]
        assert [r[5:] for r in rows[:3]] == [
            (False, True, True),
            (True, False, True),
            (False, True, False),
        ]
        assert pg.execute("""SELECT e.encrypted,c.mp3 IS NOT NULL FROM call c
            JOIN event e ON e.id=c.event_id ORDER BY e.event_key""").fetchall() == [
            (True, True),
            (True, False),
            (False, True),
            (True, False),
            (False, True),
        ]

    pg.execute("DELETE FROM event WHERE id IN (SELECT event_id FROM call WHERE observed_encrypted)")
    assert cli.main(["listen", "conversations", "--dsn-file", str(dsn)]) == 0
    assert historical() == before
    assert snapshot(pg)[0][5:] == (False, True, False)
    # Once the noisy copy is gone, the original clear observation is restored.
    assert pg.execute("""SELECT e.encrypted,c.mp3 FROM call c JOIN event e ON e.id=c.event_id
        ORDER BY e.event_key LIMIT 1""").fetchone() == (False, "placeholder.mp3")


def test_regroup_keeps_the_original_status_of_a_withheld_call(replica):
    pg, _ = replica
    put(pg, 1, 1, 0, 1, True)
    pg.execute("UPDATE call SET status='encrypted'")
    put(pg, 2, 2, 10, 1, False)
    for _ in range(2):
        listen_conversations.rebuild(pg, replica=True)
        assert pg.execute("""SELECT c.status,c.mp3,e.encrypted FROM call c
            JOIN event e ON e.id=c.event_id ORDER BY e.event_key""").fetchall() == [
            ("encrypted", None, True),
            ("encrypted-skip", "placeholder.mp3", True),
        ]


def test_rebuild_requires_layout(replica, capsys):
    pg, dsn = replica
    put(pg, 1, 1, 0, 1, False)
    args = ["listen", "conversations", "--dsn-file", str(dsn)]
    assert cli.main(args) == 0
    before = snapshot(pg)
    pg.execute("ALTER TABLE call DROP CONSTRAINT call_observations")
    with pytest.raises(SystemExit):
        cli.main(args)
    assert "reload" in capsys.readouterr().err
    assert snapshot(pg) == before


def test_random_rebuild(replica):
    pg, _ = replica
    rng = random.Random(198)

    def load(rows, *, incremental=False):
        pg.execute("DELETE FROM event")
        for row in rows:
            put(pg, **row)
            if incremental:
                listen_conversations.rebuild(pg, replica=True)
        listen_conversations.rebuild(pg, replica=True)
        return snapshot(pg)

    with pg.transaction():
        for _ in range(8):
            rows = [
                {"key": 1, "receiver": 1, "ms": 0, "slot": 1, "marked": False},
                {"key": 2, "receiver": 2, "ms": 10, "slot": 1, "marked": True},
                {"key": 3, "receiver": 3, "ms": 20, "slot": None, "marked": False, "offset": 20000},
            ]
            rows.extend(
                {
                    "key": i,
                    "receiver": i % 4 + 1,
                    "ms": rng.choice([0, 10, 50, 180]),
                    "slot": rng.choice([None, 1, 2]),
                    "marked": rng.choice([True, False]),
                    "available": rng.choice([True, False]),
                    "offset": 400 * (i // 4),
                }
                for i in range(4, 12)
            )
            # A separate span crosses a COPY boundary, even on the first build.
            rows.append({"key": 12, "receiver": 5, "ms": 60000, "slot": 1, "marked": False})
            expected = load(rows)
            after = load([row for row in rows if not row["marked"]])
            rng.shuffle(rows)
            assert load(rows, incremental=True) == expected
            listen_conversations.rebuild(pg, replica=True)
            assert snapshot(pg) == expected
            pg.execute(
                "DELETE FROM event WHERE id IN (SELECT event_id FROM call WHERE observed_encrypted)"
            )
            listen_conversations.rebuild(pg, replica=True)
            assert snapshot(pg) == after
            assert pg.execute("""SELECT e.encrypted,c.mp3 FROM call c JOIN event e ON e.id=c.event_id
                WHERE e.freq_hz=440020000""").fetchone() == (False, "placeholder.mp3")
