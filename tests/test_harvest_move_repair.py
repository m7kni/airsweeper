"""Guard the evidence boundary and the published views on failed release moves."""

import hashlib
import json
from pathlib import Path

import pytest

from airsweeper import harvest
from airsweeper.harvest import bundles, cluster, leases, move
from tests.test_harvest_move_pg import half_finished, indexed_calls, run_queue, successor

pytest_plugins = ["tests.test_listen_search"]


@pytest.mark.parametrize(
    ("reader", "program"),
    [
        ("packet-tyre-rtl433", "rtl_433"),
        ("packet-toyota-tpms", "rtl_433"),
        ("packet-eurochron", "rtl_433"),
        ("packet-x3d", "rtl_433"),
        ("packet-rs41", "rs41mod"),
        ("packet-lrpt", "satdump"),
        ("packet-inmarsat-aero-1200", "satframe"),
        ("listen-ft8", "jt9"),
        ("listen-nfm", "ffmpeg"),
    ],
)
def test_missing_tool_evidence(reader, program):
    tools = {"runtime": {"python": "synthetic"}, "readers": {reader: {}, "observe": {}}}
    old = move.inventory("old", Path(harvest.__file__).parents[1], tools)
    new = {**old, "release": "new"}
    assert f"missing {program} version" in move.differences(old, new, reader)
    assert move.differences(old, new, "observe") == []
    tools["readers"][reader][program] = "one"
    assert move.differences(old, new, reader) == []


def test_flex_tool_evidence_is_optional_but_changes_are_reported():
    tools = {"runtime": {"python": "synthetic"}, "readers": {"packet-flex": {}}}
    native = move.inventory("old", Path(harvest.__file__).parents[1], tools)
    assert move.differences(native, native, "packet-flex") == []
    compatibility = {
        **native,
        "tools": {**tools, "readers": {"packet-flex": {"multimon-ng": "invented-version"}}},
    }
    assert move.differences(native, compatibility, "packet-flex") == ["tool:multimon-ng"]


def published(pg, dsn, tmp_path):
    args, old, _ = half_finished(pg, dsn, tmp_path)
    settings = json.loads(Path(args[0]).read_bytes())
    prior = tmp_path / "prior"
    prior.write_text(json.dumps({**settings, "release": "old"}))
    for action in ("load", "conversations"):
        cluster.command([str(prior), action])
    [(key,)] = pg.execute("SELECT event_key FROM radio.event")
    return args, old, settings, prior, key


def test_rejected_source_refuses_stage(postgres, tmp_path):
    pg, dsn = postgres
    args, old, _, prior, key = published(pg, dsn, tmp_path)
    cluster.command([str(prior), "reject", "--ordinal", "1"])
    assert leases.counts(pg, old) == {"ready": 2, "loaded": 0}
    assert pg.execute("SELECT event_key FROM radio.event").fetchall() == [(key,)]
    with pytest.raises(leases.PlanError, match=r"finish and load.*ordinal 1"):
        move.command(["stage", *args])
    assert pg.execute("SELECT DISTINCT plan FROM radio.harvest_job").fetchall() == [(old,)]
    assert pg.execute("SELECT to_regclass('radio.harvest_move')").fetchone() == (None,)
    assert pg.execute("SELECT event_key FROM radio.event").fetchall() == [(key,)]


def test_later_failure_and_direct_revert(postgres, tmp_path):
    # Each recording commits independently even without a batch-size override.
    pg, dsn = postgres
    args, old, settings, _, key = published(pg, dsn, tmp_path)
    root = Path(settings["results"])
    plan, _ = leases.read_plan(Path(settings["plan"]), "new")
    original = root / old / "1/1"
    digest = bundles.sha(original / "manifest.json")

    def check_views():
        bundles.verify(original, digest)
        with bundles.immutable(original / "harvest.db") as db:
            assert db.execute("SELECT event_key FROM calls").fetchall() == [(key,)]
        assert pg.execute("SELECT event_key FROM radio.event").fetchall() == [(key,)]
        assert pg.execute(
            "SELECT event_key FROM radio.event JOIN radio.conversation_parts ON event.id=conversation_parts.call"
        ).fetchall() == [(key,)]

    check_views()
    move.command(["stage", *args, "--rerun", "observe"])
    run_queue(args)
    (root / plan / "2/1/manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="manifest"):
        move.command(["accept", args[0]])
    assert leases.counts(pg, plan) == {"done": 2, "loaded": 1}
    assert pg.execute(
        "SELECT source_plan FROM radio.harvest_winner WHERE ordinal=1 AND reader='observe'"
    ).fetchone() == (plan,)
    check_views()
    move.command(["revert", args[0]])
    assert leases.counts(pg, plan) == {"done": 2, "loaded": 0}
    assert pg.execute("SELECT DISTINCT source_plan FROM radio.harvest_winner").fetchall() == [
        (old,)
    ]
    check_views()


def test_second_move(postgres, tmp_path, capsys):
    pg, dsn = postgres
    first, original, settings, prior, _ = published(pg, dsn, tmp_path)
    middle, entries = leases.read_plan(Path(settings["plan"]), "new")
    root = Path(settings["results"])

    def views(args):
        capsys.readouterr()
        move.command(["index", args[0]])
        jobs = json.loads(capsys.readouterr().out)["recordings"]
        expected = indexed_calls(root, jobs)
        calls = pg.execute(
            """SELECT event_key,mp3,d.name,d.version FROM radio.event e
            JOIN radio.call c ON e.id=c.event_id JOIN radio.decoder d ON d.id=e.decoder_id
            ORDER BY event_key"""
        ).fetchall()
        assert expected == [row[:2] for row in calls]
        assert all(Path(audio).is_file() for _, audio in expected)
        sources = pg.execute(
            "SELECT source,digest FROM radio.harvest_source ORDER BY source"
        ).fetchall()
        return jobs, calls, sources

    move.command(["stage", *first, "--rerun", "observe"])
    run_queue(first)
    move.command(["accept", first[0]])
    before = views(first)
    seals = {p: bundles.sha(p) for p in root.rglob("manifest.json")}
    assert {Path(row[1]).relative_to(root).parts[0] for row in before[1]} == {original, middle}
    # Restore the original one-move constraint around a real accepted selection.
    pg.execute("""CREATE UNIQUE INDEX IF NOT EXISTS harvest_one_move ON radio.harvest_move((true))
        WHERE phase<>'reverted';
        DROP INDEX IF EXISTS radio.harvest_one_transition, radio.harvest_one_successor""")
    second = successor(first, "third")
    capsys.readouterr()
    move.command(["stage", *second, "--ordinal", "2", "--rerun", "listen-am"])
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {"adopt": 3, "rerun": 1}
    with pytest.raises(leases.PlanError, match="active"):
        move.command(["stage", *successor(first, "competing")])
    with pytest.raises(leases.PlanError, match="active"):
        move.command(["revert", first[0]])
    with pytest.raises(leases.PlanError, match="move command"):
        cluster.command([first[0], "load"])
    run_queue(second)
    for item in (str(prior), second[0]):
        cluster.command([item, "hold-load"])
    with pytest.raises(leases.PlanError, match="source held"):
        move.command(["accept", second[0]])
    assert leases.counts(pg, report["plan"])["loaded"] == 0
    cluster.command([str(prior), "allow-load"])
    with pytest.raises(leases.PlanError, match="held result"):
        move.command(["accept", second[0]])
    assert leases.counts(pg, report["plan"])["loaded"] == 1
    with pytest.raises(leases.PlanError, match="finish accepting"):
        move.command(["index", second[0]])
    cluster.command([second[0], "allow-load"])
    move.command(["accept", second[0]])
    assert pg.execute(
        """SELECT ordinal,reader,source_plan FROM radio.harvest_winner
        WHERE plan=%s ORDER BY ordinal,reader""",
        (report["plan"],),
    ).fetchall() == [
        (1, "listen-am", original),
        (1, "observe", middle),
        (2, "listen-am", report["plan"]),
        (2, "observe", middle),
    ]
    after = views(second)
    assert {Path(row[1]).relative_to(root).parts[0] for row in after[1]} == {
        original,
        report["plan"],
    }
    assert [s for s, _ in after[2]] == [s for s, _ in before[2]]
    with pytest.raises(leases.PlanError, match="superseded"):
        move.command(["revert", first[0]])
    for manifest in root.rglob("manifest.json"):
        seals.setdefault(manifest, bundles.sha(manifest))
    for entry in entries:
        Path(entry["metadata"]).unlink()
    cluster.command([first[0], "hold-load"])
    with pytest.raises(leases.PlanError, match="source held"):
        move.command(["revert", second[0]])
    cluster.command([first[0], "allow-load"])
    move.command(["revert", second[0]])
    assert views(second) == views(first) == before
    assert leases.counts(pg, middle) == {"done": 2, "loaded": 2}
    for manifest, digest in seals.items():
        bundles.verify(manifest.parent, digest)


def test_three_sources_and_lost_original(postgres, tmp_path, capsys):
    pg, dsn = postgres
    first, original, entries = half_finished(pg, dsn, tmp_path, third_reader=True)
    old = json.loads(Path(first[1]).read_bytes())
    old["tools"]["readers"]["listen-am"]["ffmpeg"] = "earlier"
    Path(first[1]).write_text(json.dumps(old))
    keep = ["--keep", "listen-am", "retain previous audio", "--ordinal", "1"]
    move.command(["stage", *first, "--rerun", "observe", *keep])
    run_queue(first)
    move.command(["accept", first[0]])
    second = successor(first, "third")
    capsys.readouterr()
    move.command(["dry-run", *second])
    # A's tool differs from C's even though B and C list the same tool.
    readers = json.loads(capsys.readouterr().out)["recordings"][0]["readers"]
    assert readers["listen-am"] == {"action": "rerun", "reason": "tool:ffmpeg"}
    move.command(["stage", *second, "--rerun", "pocsag", *keep])
    run_queue(second)
    move.command(["accept", second[0]])
    middle, latest = [leases.read_plan(tmp_path / "plan", name)[0] for name in ("new", "third")]
    assert pg.execute(
        """SELECT reader,source_plan FROM radio.harvest_winner
        WHERE plan=%s AND ordinal=1 ORDER BY reader""",
        (latest,),
    ).fetchall() == [("listen-am", original), ("observe", middle), ("pocsag", latest)]
    root = tmp_path / "results"
    versions = []
    for name, source in (("listen-am", original), ("observe", middle), ("pocsag", latest)):
        with bundles.immutable(root / source / "1/1/harvest.db") as db:
            [(build,)] = db.execute(
                "SELECT json_extract(settings,'$.build') FROM work WHERE decoder=?", (name,)
            )
            versions.append((name, build))
    assert (
        pg.execute(
            """SELECT d.name,d.version FROM radio.reading r JOIN radio.decoder d ON d.id=r.decoder_id
        JOIN radio.harvest_source s USING(recording_id) WHERE s.source=%s ORDER BY d.name""",
            (hashlib.sha256(f"recording:{original}:1".encode()).hexdigest(),),
        ).fetchall()
        == versions
    )
    third = successor(second, "fourth")
    move.command(["stage", *third, "--rerun", "listen-am", "--ordinal", "1"])
    # D has no new attempt. The original disappears after the stage transaction.
    Path(entries[0]["metadata"]).unlink()
    move.command(["accept", third[0]])
    capsys.readouterr()
    move.command(["index", third[0]])
    jobs = json.loads(capsys.readouterr().out)["recordings"]
    layers = jobs[0]["layers"]
    assert [layer["plan"] for layer in layers] == [original, middle, latest]
    calls = indexed_calls(root, jobs)
    assert {Path(p).relative_to(root).parts[0] for _, p in calls} == {original, middle}
    assert (
        calls
        == pg.execute(
            "SELECT event_key,mp3 FROM radio.event JOIN radio.call ON event.id=call.event_id ORDER BY event_key"
        ).fetchall()
    )
