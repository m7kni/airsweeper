"""A private, disposable replica and invented worker results only."""

import hashlib
import json
from pathlib import Path

import pytest

from airsweeper import archive, cli
from tests.viewer.data import trunked
from tests.viewer.test_partitions import _install

pytest_plugins = ["tests.test_listen_search"]


def populate(pg, folder):
    _install(pg)
    trunked.fill(pg, folder, replica=True)
    pg.execute("""INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,decoder_id,empty)
        SELECT uid,t,0,freq_hz,recording_id,decoder_id,false FROM radio.frame""")
    pg.execute("""INSERT INTO radio.measurement(event_id,t,name,value)
        SELECT id,t,'example',42 FROM radio.frame ORDER BY t LIMIT 1""")
    pg.execute("""INSERT INTO radio.transcript(event_key,model,version,state,attempts,priority,
        settings,run_started,source,digest) SELECT event_key,'example','1','no speech',1,1,
        '{}',t,'example','example' FROM radio.event WHERE kind='call' AND NOT encrypted""")


def _online(pg):
    return pg.execute("""SELECT
        (SELECT array_agg(id ORDER BY id) FROM radio.recording),
        (SELECT array_agg(event_key ORDER BY event_key) FROM radio.event WHERE kind='message'),
        (SELECT array_agg(event_key ORDER BY event_key) FROM radio.call JOIN radio.event ON id=event_id),
        (SELECT array_agg(event_key ORDER BY event_key) FROM radio.position JOIN radio.event ON id=event_id),
        (SELECT array_agg(event_key ORDER BY event_key) FROM radio.measurement JOIN radio.event ON id=event_id),
        (SELECT array_agg(event_key ORDER BY event_key) FROM radio.transcript),
        (SELECT sum(events) FROM radio.recording_activity),
        (SELECT sum(events) FROM radio.activity_hour)""").fetchone()


def _args(dsn, root):
    return [
        "archive",
        "detach-partitions",
        "--dsn-file",
        str(dsn),
        "--directory",
        str(root),
        "--before",
        "2025-01-15",
    ]


def test_verified_detach(postgres, tmp_path, capsys):
    import pyarrow.parquet as pq

    pg, dsn = postgres
    populate(pg, tmp_path)
    root = tmp_path / "exports"
    root.mkdir(mode=0o700)
    before = _online(pg)
    assert all(before)
    args = _args(dsn, root)
    assert cli.main(args) == 0
    assert pg.execute("SELECT count(*) FROM radio.frame WHERE t<'2025-01-01'").fetchone() == (1,)
    assert pg.execute("SELECT count(*) FROM radio.archived_month").fetchone() == (0,)
    capsys.readouterr()
    assert cli.main([*args, "--detach"]) == 0
    folder = Path(capsys.readouterr().out.strip())
    manifest = (folder / "manifest.json").read_bytes()
    digest = hashlib.sha256(manifest).hexdigest()
    assert (folder / "manifest.sha256").read_text() == digest
    assert pg.execute(
        "SELECT encode(manifest_sha256,'hex') FROM radio.archived_month"
    ).fetchall() == [(digest,)]
    entries = json.loads(manifest)["partitions"]
    assert [entry["file"] for entry in entries] == ["burst_202412.parquet", "frame_202412.parquet"]
    for entry in entries:
        path = folder / entry["file"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"]
        assert pq.read_metadata(path).row_group(0).column(0).compression == "ZSTD"
        [record] = pq.read_table(path).to_pylist()
        assert (
            record["t"].month == 12 and json.loads(record["data"])["freq_hz"] == record["freq_hz"]
        )
    assert pg.execute("""SELECT to_regclass('radio.frame_202412'),to_regclass('radio.burst_202412'),
        (SELECT count(*) FROM radio.frame WHERE frame_type='channel grant'),
        (SELECT count(*) FROM radio.burst WHERE t<'2025-01-01')""").fetchone() == (
        None,
        None,
        45,
        0,
    )
    assert _online(pg) == before
    assert cli.main([*args, "--detach"]) == 0
    assert len(list(root.iterdir())) == 2  # No re-export of a detached month.
    # The next month also owns the calls, messages, positions and transcript.
    assert cli.main([*args[:-1], "2025-02-01", "--detach"]) == 0
    assert pg.execute("SELECT count(*) FROM radio.frame").fetchone() == (0,)
    assert _online(pg) == before


@pytest.mark.parametrize("damage", ["manifest.json", "manifest.sha256", "frame_202412.parquet"])
def test_damaged_archive_stays_online(postgres, tmp_path, monkeypatch, damage):
    pg, dsn = postgres
    populate(pg, tmp_path)
    original = archive._verify

    def damage_on_disk(folder, manifest):
        with (folder / damage).open("ab") as stream:
            stream.write(b"damaged")
        original(folder, manifest)

    monkeypatch.setattr(archive, "_verify", damage_on_disk)
    assert cli.main([*_args(dsn, tmp_path), "--detach"]) == 1
    assert (
        pg.execute("""SELECT (SELECT count(*) FROM radio.frame_202412),
        (SELECT count(*) FROM radio.burst_202412),(SELECT count(*) FROM radio.archived_month)""").fetchone()
        == (1, 1, 0)
    )


def test_bad_export_counts_do_not_detach(postgres, tmp_path, monkeypatch):
    pg, dsn = postgres
    populate(pg, tmp_path)
    original = archive._export

    def wrong_count(pg, folder, name):
        result = original(pg, folder, name)
        result["count"] += 1
        return result

    monkeypatch.setattr(archive, "_export", wrong_count)
    assert cli.main([*_args(dsn, tmp_path), "--detach"]) == 1
    assert pg.execute("SELECT count(*) FROM radio.frame_202412").fetchone() == (1,)
    assert pg.execute("SELECT count(*) FROM radio.burst_202412").fetchone() == (1,)
