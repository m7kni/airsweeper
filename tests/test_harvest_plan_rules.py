"""Check channel rules through cluster-plan and the shared queue's plan reader."""

import json

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.harvest.leases import read_plan
from airsweeper.synth.scene import mix, write_scene

_RULES = """\
[[rules]]
kind = "channel"
reader = "observe"
centre_hz = 200_001_000
width_hz = 10_000

[[rules]]
kind = "channel"
reader = "observe"
centre_hz = 200_001_000
width_hz = 12_000

[[rules]]
kind = "channel"
reader = "observe"
centre_hz = 200_016_000
width_hz = 10_000

[[rules]]
kind = "channel"
reader = "observe"
centre_hz = 220_000_000
width_hz = 10_000

[[rules]]
kind = "mobile"
reader = "metadata-lte"
width_hz = 2_000_000
step_hz = 1_200_000

[[rules]]
kind = "exclude"
reader = "observe"
low_hz = 200_020_000
high_hz = 200_030_000

[[rules]]
kind = "exclude"
reader = "pocsag"
"""


@pytest.fixture
def captures(tmp_path):
    folder = tmp_path / "captures"
    folder.mkdir()
    centre, rate = 200_000_000, 6_000_000
    iq = mix([], centre, rate, 1, np.random.default_rng(23))
    write_scene(folder, "large", iq, centre, rate, usable_hz=5_000_000)
    write_scene(folder, "small", iq, centre, rate, usable_hz=1_950_000)
    return folder


def test_dry_run_and_saved_plan_use_the_same_rules(captures, tmp_path, capsys):
    rules = tmp_path / "rules.toml"
    rules.write_text(_RULES)
    args = [
        "cluster-plan",
        str(captures),
        "--reader",
        "observe",
        "--rules",
        str(rules),
        "--channel",
        "200032000:10000:pocsag",
        "--channel",
        "200040000:10000:observe",
    ]
    assert cli.main([*args, "--dry-run"]) == 0
    dry = capsys.readouterr()
    assert not dry.out
    assert set(tmp_path.iterdir()) == {captures, rules}
    assert "Rule 1 (channel): added 200001000:10000:observe" in dry.err
    assert "Rule 2 (channel): replaced with 200001000:12000:observe" in dry.err
    assert "Rule 3 (channel): added 200016000:10000:observe" in dry.err
    assert "Rule 4 (channel): 220000000:10000:observe outside" in dry.err
    assert "Rule 5 (mobile): added 201500000:2000000:metadata-lte" in dry.err
    assert "Rule 6 (exclude): removed 200016000:10000:observe" in dry.err
    assert "manual 200040000:10000:observe added" in dry.err
    assert "Rule 7 (exclude): removed 200032000:10000:pocsag" in dry.err
    assert "2 recording(s), 9 channels" in dry.err

    plan = tmp_path / "jobs.jsonl"
    assert cli.main([*args, "--output", str(plan)]) == 0
    output = capsys.readouterr()
    assert not output.out and plan.stat().st_mode & 0o077 == 0
    identity, (large, small) = read_plan(plan, "synthetic")
    assert large["channels"] == [
        "198500000:2000000:metadata-lte",
        "199700000:2000000:metadata-lte",
        "200001000:12000:observe",
        "200040000:10000:observe",
        "200900000:2000000:metadata-lte",
        "201500000:2000000:metadata-lte",
    ]
    assert small["channels"] == [
        "200000000:1950000:metadata-lte",
        "200001000:12000:observe",
        "200040000:10000:observe",
    ]
    assert large["rules"] == small["rules"]
    assert large["rules"][3]["centre_hz"] == 220_000_000
    assert len(large["rules"]) == 7

    rules.write_text("# Same choices\n" + _RULES)
    assert cli.main(args) == 0
    repeat = capsys.readouterr()
    assert repeat.out.encode() == plan.read_bytes()

    # A change even to an unused channel needs a new queue, with the same release and inputs.
    rules.write_text(_RULES.replace("220_000_000", "221_000_000"))
    changed = tmp_path / "changed.jsonl"
    assert cli.main([*args, "--output", str(changed)]) == 0
    new_identity, (new_large, new_small) = read_plan(changed, "synthetic")
    assert new_identity != identity
    assert new_large["channels"] == large["channels"]
    assert new_small["channels"] == small["channels"]


def test_legacy_plan_still_uses_manual_width(captures, tmp_path, capsys):
    args = ["cluster-plan", str(captures), "--reader", "observe"]
    manual = "200001000:14000:observe"
    plan = tmp_path / "legacy.jsonl"
    assert cli.main([*args, "--channel", manual, "--output", str(plan)]) == 0
    _, entries = read_plan(plan, "synthetic")
    assert all("rules" not in row and row["channels"] == [manual] for row in entries)

    rules = tmp_path / "rules.toml"
    rules.write_text(_RULES)
    capsys.readouterr()
    assert cli.main([*args, "--rules", str(rules), "--channel", manual]) == 0
    explained = capsys.readouterr()
    large, small = map(json.loads, explained.out.splitlines())
    assert f"manual {manual} replaces the selected channel" in explained.err
    assert all(manual in row["channels"] for row in (large, small))
    assert all("200001000:12000:observe" not in row["channels"] for row in (large, small))


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        (
            _RULES.replace('reader = "observe"', 'reader = "unrecognised-name"', 1),
            "unknown channel reader",
        ),
        (_RULES.replace("width_hz = 10_000", "width_hz = true", 1), "positive integer"),
        (_RULES.replace("high_hz = 200_030_000\n", ""), "give both low_hz and high_hz"),
        (_RULES.replace("step_hz = 1_200_000", "step_hz = 2_001_000"), "step no wider"),
        ("broken = [", "expected valid UTF-8 TOML"),
    ],
)
def test_invalid_rules_stop_before_planning(tmp_path, capsys, settings, error):
    rules = tmp_path / "rules.toml"
    rules.write_text(settings)
    plan = tmp_path / "jobs.jsonl"
    with pytest.raises(SystemExit) as stopped:
        cli.main(
            [
                "cluster-plan",
                str(tmp_path / "no-captures"),
                "--rules",
                str(rules),
                "--output",
                str(plan),
            ]
        )
    result = capsys.readouterr()
    assert stopped.value.code == 2 and error in result.err
    assert "unrecognised-name" not in result.err
    assert not result.out and not plan.exists()


@pytest.mark.parametrize("options", [["--rules", "rules.toml"], ["--dry-run"]])
def test_rule_planning_does_not_defer_to_workers(tmp_path, capsys, options):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["cluster-plan", str(tmp_path), "--defer-scan", *options])
    output = capsys.readouterr()
    assert stopped.value.code == 2
    assert "--defer-scan cannot be used" in output.err and not output.out


def test_mobile_rule_refuses_an_unbounded_grid(captures, tmp_path, capsys):
    rules = tmp_path / "rules.toml"
    rules.write_text(_RULES.replace("step_hz = 1_200_000", "step_hz = 1"))
    plan = tmp_path / "jobs.jsonl"
    assert (
        cli.main(["cluster-plan", str(captures), "--rules", str(rules), "--output", str(plan)]) == 1
    )
    assert "Rule 5 (mobile): more than 256 mobile channels" in capsys.readouterr().err
    assert not plan.exists()
