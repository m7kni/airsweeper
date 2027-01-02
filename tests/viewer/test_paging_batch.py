"""Search sync for invented checked pages replayed from a retained word list."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from airsweeper import cli, listen_fields, listen_paging_batch, listen_store
from airsweeper.synth.scene import write_scene
from tests.test_paging_batch import MODE, PAGES, invented_iq, invented_words

pytest_plugins = ("tests.test_listen_search",)


@pytest.mark.parametrize("first", [MODE, "pocsag"])
def test_paging_batch_cli_sync_deduplicates_pages(postgres, tmp_path, capsys, first):
    pg, dsn = postgres
    path = tmp_path / "listen.db"
    write_scene(
        tmp_path / "recordings", "invented-pages", invented_iq(invented_words()), 200_000_000, 48000
    )
    args = [
        "listen",
        "200",
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path),
        "--database",
        str(path),
    ]
    assert cli.main([*args, "--mode", MODE]) != 0
    assert not path.exists()

    second = "pocsag" if first == MODE else MODE
    for number, mode in enumerate((first, second, MODE)):
        assert cli.main([*args, "--save-data", "--mode", mode]) == 0
        if mode == MODE:
            with closing(sqlite3.connect(path)) as db:
                pages = db.execute(
                    "SELECT sample_offset,text,fields,raw FROM messages WHERE protocol='pocsag' ORDER BY sample_offset"
                ).fetchall()
                assert pages, "batch reader must write standard POCSAG pages"
                assert [text for _, text, _, _ in pages] == [p[-1] for p in PAGES]
                [(sync, fields)] = db.execute(
                    "SELECT sample_offset,fields FROM messages WHERE protocol=?", (MODE,)
                ).fetchall()
            batch = json.loads(fields)["decoded"]
            assert len(batch["words"]) == 16 and "pages" not in batch
            for (sample, _, fields, raw), (slot, _, _, _, _) in zip(pages, PAGES, strict=True):
                assert abs(sample - sync - (slot + 1) * 3000) < 192
                row = json.loads(fields)
                assert raw is not None and bytes.fromhex(row["decoded"]["frame_hex"]) == raw
                if number == 0:
                    assert row["decoder"] == MODE and row["decoder_version"] == 4
                    assert row["decoded"]["batch_first_word"] == slot
    assert "BATCH WORD CHECK ROW" not in capsys.readouterr().out
    assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
    assert pg.execute("""
        SELECT party.scheme, x.role, party.value, d.text
        FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
        JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party party ON party.id=x.party_id
        LEFT JOIN radio.document d ON d.event_id=e.id AND d.part='message'
        WHERE p.name='pocsag' ORDER BY e.sample_start
        """).fetchall() == [
        ("pocsag", "receiver", str(ric), text or None) for _, ric, _, _, text in PAGES
    ]
    assert pg.execute("SELECT text FROM radio.document WHERE text @@@ 'BATCH'").fetchall() == [
        ("BATCH WORD CHECK ROW",)
    ]


def test_paging_batch_replay_projects_standard_documents_and_parties(postgres, tmp_path):
    pg, dsn = postgres
    path = tmp_path / "paging.db"
    iq = invented_iq(invented_words())
    ((at, check, batch),) = listen_fields.packets(iq, 48000, MODE)
    assert "pages" in batch, "checked batch must expose completed pages"
    pages = listen_paging_batch.assemble_words(batch["words"], sync_errors=batch["sync_errors"])
    assert pages == batch["pages"]
    base = datetime(2025, 1, 1, tzinfo=UTC)
    common = {
        "frequency_hz": 200_000_000,
        "decoder": "packet-pocsag-512-batch",
        "decoder_version": listen_paging_batch.VERSION,
        "passed": True,
        "check": check,
    }
    with listen_store.run(path, {}) as (db, run), db:
        listen_store.insert(
            db,
            run,
            tmp_path,
            [
                (
                    "messages",
                    dict(
                        common,
                        mode="pocsag",
                        sample_offset=round(delay * 48000),
                        utc=(base + timedelta(seconds=delay)).isoformat(),
                        decoded=page,
                    ),
                )
                for page in pages
                for delay in [at + (1 + page["words"][0]["index"]) / 16]
            ],
            {"path": "invented-pages", "uid": "invented-pages"},
        )
    args = ["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    projected = pg.execute("""
        SELECT p.name, party.scheme, x.role, party.value, d.text, e.fields->'decoded'->'words'
        FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
        JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party party ON party.id=x.party_id
        LEFT JOIN radio.document d ON d.event_id=e.id AND d.part='message'
        ORDER BY e.sample_start
        """).fetchall()
    assert projected == [
        ("pocsag", "pocsag", "receiver", str(ric), text or None, page["words"])
        for (_, ric, _, _, text), page in zip(PAGES, pages, strict=True)
    ]
    assert pg.execute("SELECT text FROM radio.document WHERE text @@@ 'BATCH'").fetchall() == [
        ("BATCH WORD CHECK ROW",)
    ]

    # The ordinary reader must produce the same search projections for the same signal.
    normal = list(listen_fields.packets(iq, 48000, "pocsag"))
    with listen_store.run(path, {}) as (db, run), db:
        listen_store.insert(
            db,
            run,
            tmp_path,
            [
                (
                    "messages",
                    dict(
                        common,
                        mode="pocsag",
                        decoder="packet-pocsag",
                        utc=(base + timedelta(days=1, seconds=delay)).isoformat(),
                        check=check,
                        passed=bool(check),
                        sample_offset=round(delay * 48000),
                        decoded=page,
                    ),
                )
                for delay, check, page in normal
            ],
            {"path": "invented-control", "uid": "invented-control"},
        )
    assert cli.main(args) == 0
    assert pg.execute("""
        SELECT p.name, party.scheme, x.role, party.value, d.text
        FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
        JOIN radio.decoder decoder ON decoder.id=e.decoder_id
        JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party party ON party.id=x.party_id
        LEFT JOIN radio.document d ON d.event_id=e.id AND d.part='message'
        WHERE decoder.name='packet-pocsag' ORDER BY e.sample_start
        """).fetchall() == [row[:5] for row in projected]
