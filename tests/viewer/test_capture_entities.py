"""Capture provenance through the loader, with invented SigMF samples only."""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen_search, listen_store, sigmf
from airsweeper.synth.base import fm
from airsweeper.viewer import migrate

pytest_plugins = ["tests.test_listen_search"]


def _capture(root: Path) -> sigmf.Meta:
    folder = root / "samples"
    folder.mkdir()
    iq = fm(np.arange(128, dtype=float), 8000)
    meta = sigmf.Meta(
        "example",
        "cf32_le",
        8000,
        100000,
        len(iq),
        "2025-01-01T00:00:00Z",
        "example.sigmf-data",
        radio="synthetic",
        usable_hz=6000,
        gain=2.5,
        pass_name="quick",
        visit=2,
        part=1,
        gaps=((0, 3), (100, 7)),
        dropped=10,
        synthetic=True,
    )
    (folder / meta.file).write_bytes(iq.astype("<c8").tobytes())
    sigmf.write_meta(folder, meta)
    return meta


def _sync(pg, root: Path, meta: sigmf.Meta) -> int:
    path = root / "results.db"
    source = {
        "path": str(root / "samples" / meta.file),
        "radio": meta.radio,
        "hz": meta.centre_hz,
        "fs": meta.rate_hz,
        "start": meta.start,
        "seconds": meta.seconds,
    }
    with listen_store.run(path, {}) as (db, run):
        listen_store.replace(
            db, run, root, [], source, frequency_hz=100000, decoder="example", generation=1
        )
    listen_search.sync(pg, path)
    (recording,) = pg.execute("SELECT id FROM radio.recording").fetchone()
    return recording


def test_capture_ingest(postgres, tmp_path: Path) -> None:
    pg, _ = postgres
    listen_search.initialise(pg)
    meta = _capture(tmp_path)
    recording = _sync(pg, tmp_path, meta)
    assert pg.execute("SELECT to_regclass('radio.media_asset') IS NOT NULL").fetchone() == (True,)
    from airsweeper import listen_capture

    sidecar = sigmf.meta_path(tmp_path / "samples", meta.name)
    for _ in range(2):
        listen_capture.ingest(pg, recording, sidecar, root=tmp_path, tier="local", pass_key="run-a")
    assert pg.execute("""SELECT p.name,r.visit,r.part,r.dropped,f.radio,f.format,f.rate_hz,f.usable_hz,
        f.gain,g.sample_offset,g.missing FROM radio.recording r
        JOIN radio.receiver_profile f ON f.id=r.receiver_profile_id
        JOIN radio.capture_pass p ON p.pass_key=r.capture_pass_key
        JOIN radio.capture_gap g ON g.recording_id=r.id ORDER BY g.sample_offset""").fetchall() == [
        ("quick", 2, 1, 10, "synthetic", "cf32_le", 8000, 6000, 2.5, 0, 3),
        ("quick", 2, 1, 10, "synthetic", "cf32_le", 8000, 6000, 2.5, 100, 7),
    ]
    data = sidecar.parent / meta.file
    digest = hashlib.sha256(data.read_bytes()).digest()
    assert pg.execute(
        "SELECT recording_id,tier,relative_path,size_bytes,sha256 FROM radio.media_asset"
    ).fetchall() == [(recording, "local", "samples/example.sigmf-data", 1024, digest)]
    data.write_bytes(data.read_bytes()[::-1])
    with pytest.raises(ValueError, match=r"example\.sigmf-data"):
        listen_capture.ingest(pg, recording, sidecar, root=tmp_path, tier="local", pass_key="run-a")
    assert pg.execute("SELECT sha256 FROM radio.media_asset").fetchall() == [(digest,)]


def test_network_scoped_parties(postgres) -> None:
    from airsweeper.harvest import leases, replica
    from airsweeper.listen_replace import Event, replace_reader

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    (rid,) = pg.execute("""INSERT INTO recording(uid,path,start,seconds)
        VALUES(gen_random_uuid(),'example','2025-01-01',1.123456) RETURNING id""").fetchone()
    (did,) = pg.execute(
        "INSERT INTO decoder(name,version) VALUES('example','1') RETURNING id"
    ).fetchone()
    sender = {"scheme": "dmr-radio", "value": "EX-A"}
    events = [
        Event(
            listen_store._key("example", number),
            "dmr",
            "frame",
            "2025-01-01T00:00:00Z",
            100000,
            {},
            {
                "decoded": {"network": network},
                "parties": [
                    {**sender, "role": "sender"},
                    {"scheme": "dmr-group", "value": "EX-B", "role": "group"},
                ],
                "measurements": [{"party": sender, "name": "level", "value": number, "unit": "dB"}],
            },
        )
        for number, network in enumerate(("first", "second", None))
    ]
    replace_reader(pg, rid, did, events)
    assert pg.execute(
        "SELECT scheme,value,count(*) FROM party GROUP BY 1,2 ORDER BY 1"
    ).fetchall() == [("dmr-group", "EX-B", 3), ("dmr-radio", "EX-A", 3)]
    assert pg.execute("""SELECT p.network,m.value FROM measurement m JOIN party p ON p.id=m.party_id
        JOIN event_party e USING(event_id,party_id) ORDER BY m.value""").fetchall() == [
        ("first", 0),
        ("second", 1),
        ("", 2),
    ]
    assert pg.execute("""SELECT seconds, lower(span)=start, upper(span)-start=interval '1.123456 seconds',
        upper_inc(span) FROM recording""").fetchone() == (1.123456, True, True, False)


def test_capture_refusal(postgres, tmp_path: Path) -> None:
    from airsweeper import listen_capture

    pg, _ = postgres
    listen_search.initialise(pg)
    meta = _capture(tmp_path)
    recording = _sync(pg, tmp_path, meta)
    sidecar = sigmf.meta_path(tmp_path / "samples", meta.name)
    data = sidecar.parent / meta.file
    data.rename(tmp_path / meta.file)
    data.symlink_to(tmp_path / meta.file)
    with pytest.raises(ValueError, match=r"example\.sigmf-data"):
        listen_capture.ingest(
            pg, recording, sidecar, root=sidecar.parent, tier="local", pass_key="run-a"
        )
    sigmf.write_meta(sidecar.parent, replace(meta, gaps=((129, 10),)))
    with pytest.raises(ValueError, match="gap"):
        listen_capture.ingest(pg, recording, sidecar, root=tmp_path, tier="local", pass_key="run-a")
    assert pg.execute(
        "SELECT receiver_profile_id,capture_pass_key FROM radio.recording"
    ).fetchall() == [(None, None)]
    assert pg.execute("SELECT count(*) FROM radio.media_asset").fetchone() == (0,)

    # Unknown loss and unknown gain are not zero. Replaying a passless file shares
    # one profile. An attempt to change the profile must roll back the new rows.
    bare = replace(meta, pass_name="", gain=None, dropped=None, gaps=())
    sigmf.write_meta(sidecar.parent, bare)
    for _ in range(2):
        listen_capture.ingest(pg, recording, sidecar, root=tmp_path, tier="local")
    sigmf.write_meta(sidecar.parent, meta)
    with pytest.raises(ValueError, match="conflicting capture"):
        listen_capture.ingest(pg, recording, sidecar, root=tmp_path, tier="local", pass_key="run-a")
    assert pg.execute("SELECT gain FROM radio.receiver_profile").fetchall() == [(None,)]
    assert pg.execute("SELECT dropped,capture_pass_key FROM radio.recording").fetchall() == [
        (None, None)
    ]
    assert pg.execute("SELECT name FROM radio.capture_pass").fetchall() == []


def test_capture_upgrade(postgres, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, _ = postgres
    prior = shutil.copytree(
        migrate._FOLDER,
        tmp_path / "prior",
        ignore=shutil.ignore_patterns("0082_capture-entities.sql"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "_FOLDER", prior)
        listen_search.initialise(pg)
    pg.execute("""INSERT INTO radio.recording(uid,path,start)
        VALUES(gen_random_uuid(),'results-only','2025-01-01')""")
    listen_search.initialise(pg)
    assert pg.execute(
        "SELECT path,receiver_profile_id,capture_pass_key FROM radio.recording"
    ).fetchall() == [("results-only", None, None)]
    monkeypatch.setattr(migrate, "_FOLDER", prior)
    with pytest.raises(ValueError, match="missing migration for radio"):
        listen_search.initialise(pg)
    assert pg.execute("SELECT path FROM radio.recording").fetchall() == [("results-only",)]
