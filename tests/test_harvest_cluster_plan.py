"""Build plans from synthetic SigMF pairs and from the same scan saved in SQLite."""

import json
import shutil
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.catalogue import Catalogue
from airsweeper.examine import Examiner
from airsweeper.harvest import bundles, cluster, decode, leases, recording
from airsweeper.sigmf import Reader, meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.taxonomy import load
from tests.test_paging_batch import MODE, invented_iq, invented_words


@pytest.fixture
def scan(tmp_path):
    folder = Folder(tmp_path / "scan")
    folder.make()
    page = Placement(generators()["pocsag"], 200031000, 28)
    iq = mix([page], 200000000, 192000, 2, np.random.default_rng(1))
    meta = write_scene(folder.recordings, "page", iq, 200000000, 192000)
    with Reader(folder.recordings, meta) as reader:
        analysis = Examiner(reader, serial=True).run()
    with closing(Catalogue(folder.catalogue)) as db:
        ident = db.add_recording(meta, (folder.recordings / meta.file).stat().st_size)
        db.store(ident, analysis)
    return folder


def test_scan_and_catalogue_feed_the_same_plan_to_a_worker(scan, tmp_path, capsys):
    assert cli.main(["cluster-plan", str(scan.recordings)]) == 0
    preview = capsys.readouterr()
    assert "MiB" in preview.err and "channel-second" in preview.err
    plan = tmp_path / "plan.jsonl"
    assert cli.main(["cluster-plan", str(scan.catalogue), "--output", str(plan)]) == 0
    assert not capsys.readouterr().out
    assert plan.read_bytes() == preview.out.encode()
    assert plan.stat().st_mode & 0o077 == 0
    _, (entry,) = leases.read_plan(plan, "synthetic")
    assert entry["metadata"] == str(scan.recordings / "page.sigmf-meta")
    assert entry["seconds"] == 2 and entry["cost"] > 0
    assert any(channel.endswith(":pocsag") for channel in entry["channels"])
    result = tmp_path / "result"
    recording.record({"release": "synthetic"}, entry, result, result)
    with bundles.immutable(result / "harvest.db") as db:
        assert db.execute("SELECT protocol FROM harvest WHERE decoder='pocsag'").fetchone() == (
            "pocsag",
        )


def test_remote_scan_uses_staged_samples(scan, tmp_path, monkeypatch, capsys):
    args = ["cluster-plan", str(scan.recordings), "--reader", "pocsag"]
    assert cli.main(args) == 0
    expected = json.loads(capsys.readouterr().out)
    assert cli.main([*args, "--defer-scan"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert "channels" not in row
    destination = tmp_path / "remote"
    row["metadata"] = str(destination / Path(row["metadata"]).name)

    @contextmanager
    def upload(entry, cfg):
        assert cfg["node"] == "second"
        assert Path(entry["metadata"]).parent == destination
        shutil.copytree(scan.recordings, destination)
        yield

    # Prepare changes the worker environment, so isolate it from other tests.
    monkeypatch.setattr(recording.os, "environ", dict(recording.os.environ))
    monkeypatch.setattr(recording, "hook", lambda spec: upload)
    cfg = {"node": "second", "input": "mock:upload", "copy_slots": 1, "results": str(tmp_path)}
    root = cluster.setup(cfg, "p", row, leases.Lease(1, 1, 1024, 1), 1, tmp_path)
    recording.execute(root)
    actual = json.loads((root / "receipt.json").read_bytes())["scan"]
    assert actual == dict(expected, metadata=row["metadata"])


@pytest.mark.parametrize("baud", [512, 1200, 2400])
def test_batch_discovery_plans_for_any_pocsag(tmp_path, capsys, baud):
    folder = Folder(tmp_path / "scan")
    folder.make()
    burst = invented_iq(invented_words(), baud=baud)
    generator = replace(generators()["pocsag"], make=lambda *_: np.tile(burst, 3))
    placed = Placement(generator, 200031000, 28)
    iq = mix([placed], 200000000, 192000, 7, np.random.default_rng(1477))
    meta = write_scene(folder.recordings, "invented-pages", iq, 200000000, 192000)
    with Reader(folder.recordings, meta) as reader:
        analysis = Examiner(reader, serial=True).run()
    with closing(Catalogue(folder.catalogue)) as db:
        ident = db.add_recording(meta, (folder.recordings / meta.file).stat().st_size)
        db.store(ident, analysis)
    for source in (folder.recordings, folder.catalogue):
        assert cli.main(["cluster-plan", str(source)]) == 0
        names = {
            entry.rsplit(":", 1)[-1] for entry in json.loads(capsys.readouterr().out)["channels"]
        }
        assert "packet-pocsag" in names
        assert f"packet-{MODE}" in names, "pocsag planning must include the batch reader"
    with closing(Catalogue(folder.catalogue)) as db, db.db:
        db.db.execute("UPDATE evidence SET facts='{}' WHERE detector='pocsag'")
    assert cli.main(["cluster-plan", str(folder.catalogue)]) == 0
    channels = json.loads(capsys.readouterr().out)["channels"]
    assert any(row.endswith(":packet-pocsag") for row in channels)
    assert any(row.endswith(f":packet-{MODE}") for row in channels)


def test_default_plan_seals_pager_messages(tmp_path):
    # Four seconds carry complete batches as well as the checked words used for naming.
    page = Placement(generators()["pocsag"], 200031000, 28)
    iq = mix([page], 200000000, 192000, 4, np.random.default_rng(1))
    write_scene(tmp_path, "batches", iq, 200000000, 192000)
    plan = tmp_path / "plan.jsonl"
    assert cli.main(["cluster-plan", str(tmp_path), "--output", str(plan)]) == 0
    _, (entry,) = leases.read_plan(plan, "synthetic")
    result = tmp_path / "result"
    recording.record({"release": "synthetic"}, entry, result, result)
    with bundles.immutable(result / "harvest.db") as db:
        assert db.execute(
            "SELECT 1 FROM messages WHERE decoder='packet-pocsag' AND passed"
        ).fetchone()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            [],
            ["gen2-query", "homematic", "packet-e9ca", "packet-wmbus"],
        ),
        (["--reader", "packet-e9ca"], ["packet-e9ca"]),
        (["--detectors-only"], ["homematic"]),
    ],
)
def test_homematic_plan_keeps_e9ca_reader(tmp_path, capsys, options, expected):
    wake = Placement(generators()["homematic"], 868_300_000, 20)
    iq = mix([wake], 868_000_000, 2_400_000, 1, np.random.default_rng(1))
    write_scene(tmp_path, "wake", iq, 868_000_000, 2_400_000)
    status = cli.main(["cluster-plan", str(tmp_path), *options])
    preview = capsys.readouterr()
    assert status == 0, preview.err
    channels = json.loads(preview.out)["channels"]
    assert [channel.rsplit(":", 1)[1] for channel in channels] == expected


def test_every_reader_has_a_selection_rule():
    from airsweeper.harvest import readers

    mapped = set().union(*readers.BY_TYPE.values())
    assert readers.BY_TYPE.keys() <= load().keys()
    assert not mapped.intersection(readers.MANUAL)
    assert all(reason.strip() for reason in readers.MANUAL.values())
    assert mapped | readers.MANUAL.keys() == decode.EXTRA
    assert set().union(*readers.selection(True).values()) == decode.registry().keys()


@pytest.mark.parametrize(
    "kind,reader,tool,required",
    [
        ("flex", "packet-flex", "multimon-ng", False),
        ("sensor-weather", "packet-sensor-rtl433", "rtl_433", True),
    ],
)
def test_reader_preview_reports_tools_without_changing_the_plan(
    scan, capsys, monkeypatch, tmp_path, kind, reader, tool, required
):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE observation SET type=?", (kind,))
    args = ["cluster-plan", str(scan.catalogue), "--reader", reader]
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli.main(args) == 0
    missing = capsys.readouterr()
    assert (f"{reader} needs {tool} (missing" in missing.err) is required
    program = tmp_path / tool
    program.write_text("#!/bin/sh\nexit 1\n")
    program.chmod(0o700)
    assert cli.main(args) == 0
    available = capsys.readouterr()
    assert available.out == missing.out
    assert (f"{reader} needs {tool} (installed" in available.err) is required


@pytest.mark.parametrize(
    ("kind", "reader"),
    [
        ("inmarsat-aero-600", "packet-inmarsat-aero-600"),
        ("inmarsat-aero-1200", "packet-inmarsat-aero-1200"),
        ("inmarsat-aero-10500", "packet-inmarsat-aero-10500"),
        ("inmarsat-aero-8400", "packet-inmarsat-aero-8400"),
    ],
)
def test_aero_preview_selects_reader_by_rate(scan, capsys, monkeypatch, tmp_path, kind, reader):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE observation SET type=?", (kind,))
    args = ["cluster-plan", str(scan.catalogue)]
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli.main(args) == 0
    automatic = capsys.readouterr()
    channels = json.loads(automatic.out)["channels"]
    assert [channel.rsplit(":", 1)[1] for channel in channels] == [reader]
    assert f"{reader} needs satframe (missing" in automatic.err


def test_aero_preview_accepts_explicit_channel(scan, capsys, monkeypatch, tmp_path):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE observation SET type='inmarsat-aero-1200'")
    args = ["cluster-plan", str(scan.catalogue)]
    monkeypatch.setenv("PATH", str(tmp_path))
    channel = "200031000:12000:packet-inmarsat-aero-1200"
    assert cli.main([*args, "--channel", channel]) == 0
    manual = capsys.readouterr()
    assert channel in json.loads(manual.out)["channels"]
    assert "packet-inmarsat-aero-1200 needs satframe (missing" in manual.err


@pytest.mark.parametrize("kind", ["wfm", "rds", "dab", "lte", "nr", "gsm", "umts"])
def test_protected_scan_types_never_select_audio(kind):
    from airsweeper.harvest import readers

    names = readers.selection(False)[kind]
    assert "metadata-" + kind in names
    assert not any(name.startswith("listen-") for name in names)


def test_review_choices_before_seeding(scan, capsys):
    # One detector covers several types. The type name alone is not a reader name.
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE observation SET type='dmr'")
    args = ["cluster-plan", str(scan.catalogue)]
    assert cli.main(args) == 0
    row = json.loads(capsys.readouterr().out)
    assert any(channel.endswith(":fourfsk") for channel in row["channels"])
    assert any(channel.endswith(":listen-dmr") for channel in row["channels"])
    assert any(channel.endswith(":packet-dmr") for channel in row["channels"])
    custom = "200001000:10000:observe"
    assert cli.main([*args, "--reader", "pocsag", "--channel", custom]) == 0
    changed = capsys.readouterr()
    assert json.loads(changed.out)["channels"] == [custom]
    assert "fourfsk" in changed.err and "filtered" in changed.err


def test_catalogue_skips_missing_uncovered_and_unknown(scan, capsys):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE observation SET type=NULL")
        db.db.execute("""
            INSERT INTO recording(name, radio, centre_hz, rate_hz, usable_hz, start, seconds,
                                  format, state, bytes)
            SELECT 'missing', radio, centre_hz, rate_hz, usable_hz, start, seconds,
                   format, 'done', bytes FROM recording
        """)
    assert (
        cli.main(["cluster-plan", str(scan.catalogue), "--channel", "300000000:10000:observe"]) == 1
    )
    result = capsys.readouterr()
    assert not result.out
    assert "unknown" in result.err and "outside" in result.err and "missing" in result.err


def test_catalogue_rejects_stale_scan(scan, capsys):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE recording SET seconds=seconds+1")
    assert cli.main(["cluster-plan", str(scan.catalogue)]) == 1
    result = capsys.readouterr()
    assert not result.out
    assert "no longer matches" in result.err


@pytest.mark.parametrize(
    ("catalogue_start", "sidecar_start", "matches"),
    [
        pytest.param(
            "2026-01-01T00:00:00.000000Z",
            "2025-12-31T23:00:00-01:00",
            True,
            id="same-instant",
        ),
        pytest.param(
            "2026-01-01T00:00:00.000000Z",
            "2025-12-31T23:00:00.000001-01:00",
            False,
            id="one-microsecond-later",
        ),
        pytest.param("not a time", "not a time", False, id="matching-invalid-text"),
    ],
)
def test_catalogue_checks_scan_start(scan, capsys, catalogue_start, sidecar_start, matches):
    path = meta_path(scan.recordings, "page")
    write_meta(scan.recordings, replace(read_meta(path), start=sidecar_start))
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("UPDATE recording SET start=?", (catalogue_start,))
    status = cli.main(["cluster-plan", str(scan.catalogue)])
    result = capsys.readouterr()
    if matches:
        assert status == 0, "equivalent capture times must produce a plan"
        assert json.loads(result.out)["metadata"] == str(path)
    else:
        assert status == 1 and not result.out
        assert "scan no longer matches recording" in result.err


def test_catalogue_with_a_failed_detector_is_not_a_complete_scan(scan, capsys):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("""UPDATE analysis SET errors='["flex: private words"]'""")
    assert cli.main(["cluster-plan", str(scan.catalogue)]) == 1
    told = capsys.readouterr()
    assert not told.out and "detector errors" in told.err and "private" not in told.err


def test_catalogue_scan_without_a_crashed_detector_is_not_complete(scan, capsys):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("""UPDATE analysis SET turned_off='["flex"]'""")
    assert cli.main(["cluster-plan", str(scan.catalogue)]) == 1
    told = capsys.readouterr()
    assert not told.out and "without a detector that crashed" in told.err


def test_same_choice_in_different_orders_is_one_plan(scan, capsys):
    args = ["cluster-plan", str(scan.catalogue)]
    first = ["--channel", "200001000:10000:observe"]
    second = ["--channel", "200002000:10000:observe"]
    assert cli.main([*args, *first, *second]) == 0
    a = capsys.readouterr().out
    assert cli.main([*args, *second, *first, *first]) == 0
    assert capsys.readouterr().out == a
    row = json.loads(a)
    assert row["channels"][:2] == [first[1], second[1]]
    assert [channel.rsplit(":", 1)[1] for channel in row["channels"][2:]] == [
        "packet-pocsag",
        "packet-pocsag-512-batch",
        "pocsag",
    ]
    # The detected 512 baud batch adds one reader, not another pass.
    assert row["seconds"] == 2 and row["passes"] == 1
    assert row["cost"] == 10


def test_manual_width_replaces_duplicate_tunings(scan, capsys):
    with closing(Catalogue(scan.catalogue)) as db:
        db.db.execute("""
            INSERT INTO observation(recording, centre_hz, low_hz, high_hz, type,
                                    snr_db, peak_db, duty, bursts, certainty, disputed, examined, spans)
            SELECT recording, centre_hz, centre_hz-10000, centre_hz+10000, type,
                   snr_db, peak_db, duty, bursts, certainty, disputed, examined, spans
            FROM observation
        """)
    args = ["cluster-plan", str(scan.catalogue), "--detectors-only"]
    assert cli.main(args) == 0
    automatic = capsys.readouterr()
    (channel,) = json.loads(automatic.out)["channels"]
    hz, width, name = channel.split(":")
    assert (width, name) == ("20000", "pocsag")
    manual = f"{hz}:15000:pocsag"
    assert cli.main([*args, "--channel", manual]) == 0
    assert json.loads(capsys.readouterr().out)["channels"] == [manual]


def test_no_output_for_an_invalid_manual_reader(scan, tmp_path, capsys):
    plan = tmp_path / "new"
    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "cluster-plan",
                str(scan.catalogue),
                "--output",
                str(plan),
                "--channel",
                "200031000:12000:unknown-reader",
            ]
        )
    assert error.value.code == 2 and not plan.exists()
    assert "detector" in capsys.readouterr().err


def test_plan_does_not_overwrite_an_existing_file(scan, tmp_path, capsys):
    target = tmp_path / "plan"
    target.write_bytes(b"already in use")
    assert cli.main(["cluster-plan", str(scan.catalogue), "--output", str(target)]) == 1
    assert "exists" in capsys.readouterr().err
    assert target.read_bytes() == b"already in use"
