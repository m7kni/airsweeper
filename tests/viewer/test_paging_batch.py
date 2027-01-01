"""Search sync for invented checked pages replayed from a retained word list."""

from datetime import UTC, datetime, timedelta

from airsweeper import cli, listen_fields, listen_paging_batch, listen_store
from tests.test_paging_batch import MODE, PAGES, invented_iq, invented_words

pytest_plugins = ("tests.test_listen_search",)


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
