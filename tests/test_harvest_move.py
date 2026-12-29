"""Release changes on generated recordings only."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from airsweeper import harvest
from airsweeper.harvest import bundles, recording
from tests.test_harvest_cluster import example


def inventory(tmp_path, release, package, tools):
    versions = tmp_path / f"tools-{release}"
    versions.write_text(json.dumps(tools))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.harvest.move",
            "inventory",
            release,
            str(package),
            str(versions),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_move_inventory(tmp_path):
    package = tmp_path / "package"
    shutil.copytree(
        Path(harvest.__file__).parents[1], package, ignore=shutil.ignore_patterns("__pycache__")
    )
    sensor = "packet-sensor-rtl433"
    tools = {
        "runtime": {"python": "synthetic"},
        "readers": {sensor: {"rtl_433": "one"}, "observe": {}},
    }
    policy = package / "data/rtl_433.toml"
    policy.write_text("fictional = 7\n")
    old = inventory(tmp_path, "old", package, tools)
    policy.write_text("fictional = 8\n")
    new = inventory(tmp_path, "new", package, tools)
    from airsweeper.harvest.move import differences

    assert differences(old, new, sensor) == ["data/rtl_433.toml"]
    assert differences(old, new, "observe") == []
    assert differences(old, new, "listen-am")
    tools["readers"][sensor]["rtl_433"] = "two"
    changed = inventory(tmp_path, "third", package, tools)
    assert differences(new, changed, sensor) == ["tool:rtl_433"]
    assert differences(new, changed, "observe") == []


def test_move_reader_inputs(tmp_path):
    from airsweeper.harvest.move import decide, differences

    row = example(tmp_path, 3)
    row["channels"] = ["200000000:15000:observe", "200015000:6000:metadata-dab"]
    folder = tmp_path / "sealed"
    recording.record({"release": "old"}, row, folder, folder)
    digest = bundles.sha(folder / "manifest.json")
    package = tmp_path / "package"
    for source in (
        "harvest/decode.py",
        "harvest/store.py",
        "harvest/events.py",
        "detectors/broadcast.py",
    ):
        path = package / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# original\n")
    tools = {
        "runtime": {"python": "synthetic"},
        "readers": {"metadata-dab": {}, "observe": {}, "former-reader": {}},
    }
    old = inventory(tmp_path, "old", package, tools)
    (package / "detectors/broadcast.py").write_text("# changed\n")
    scoped = inventory(tmp_path, "scoped", package, tools)
    (package / "future.py").write_text("# new helper\n")
    shared = inventory(tmp_path, "shared", package, tools)
    assert differences(old, scoped, "former-reader") == ["detectors/broadcast.py"]
    for name in ("observe", "metadata-dab"):
        assert differences(scoped, shared, name) == ["future.py"]
        assert differences(shared, scoped, name) == ["future.py"]
    with bundles.immutable(folder / "harvest.db") as db:
        report = decide(row, db, old, scoped, rerun=set(), keep={})
        assert report["dependencies"] == []
        assert report["readers"]["observe"] == {
            "action": "rerun",
            "reason": "detectors/broadcast.py",
        }
        assert report["readers"]["metadata-dab"]["action"] == "adopt", (
            "unrelated reader marked stale"
        )
        Path(row["metadata"]).rename(tmp_path / "offline")
        gone = decide(row, db, old, shared, rerun=set(), keep={})
        assert gone["dependencies"] == []
        for name in ("observe", "metadata-dab"):
            assert gone["readers"][name] == {"action": "unavailable", "reason": "missing original"}
    bundles.verify(folder, digest)


def test_move_fast_pair_inputs(tmp_path):
    import numpy as np
    from scipy.signal import resample_poly

    from airsweeper.harvest.move import decide
    from airsweeper.synth.fast_pair import bursts
    from airsweeper.synth.scene import mix, write_scene

    rng = np.random.default_rng(61)
    wave = resample_poly(bursts(rng, 1), 500000, 614400)
    iq = 0.4 * wave + mix([], 0, 500000, 1, rng, noise_rms=0.001)
    write_scene(tmp_path, "pair", iq, 200000000, 500000)
    row = {
        "metadata": str(tmp_path / "pair.sigmf-meta"),
        "channels": ["200000000:155000:fast-pair", "200200000:15000:observe"],
        "memory_mib": 512,
    }
    folder = tmp_path / "sealed"
    recording.record({"release": "old"}, row, folder, folder)
    tools = {"runtime": {"python": "synthetic"}, "readers": {"fast-pair": {}, "observe": {}}}
    old = inventory(tmp_path, "old", Path(harvest.__file__).parents[1], tools)
    with bundles.immutable(folder / "harvest.db") as db:
        for source in (
            "detectors/fast_pair.py",
            "framing.py",
            "packet_rules.py",
            "data/packets/repeated-fsk-header.toml",
        ):
            new = {**old, "release": "new", "files": {**old["files"], source: "a" * 64}}
            report = decide(row, db, old, new, rerun=set(), keep={})
            assert report["readers"]["fast-pair"] == {"action": "rerun", "reason": source}
            assert report["readers"]["observe"]["action"] == "adopt", source


def test_move_reader_inputs_exclude_planner(monkeypatch):
    from airsweeper.harvest import decode, move

    # The inventory and the saved build must agree about planner-only edits.
    path = Path(move.__file__)
    read = Path.read_bytes
    old = decode.build("observe")
    decode.build.cache_clear()
    try:
        monkeypatch.setattr(
            Path, "read_bytes", lambda p: read(p) + (b"# edit" if p == path else b"")
        )
        assert decode.build("observe") == old, "move-only edit invalidated saved reader work"
    finally:
        decode.build.cache_clear()


def test_move_overlap_and_disappearance(tmp_path):
    from airsweeper.harvest.move import decide

    row = example(tmp_path, 2)
    row["channels"][0] = "200000000:15000:metadata-dab"
    folder = tmp_path / "sealed"
    recording.record({"release": "old"}, row, folder, folder)
    digest = bundles.sha(folder / "manifest.json")
    tools = {
        "runtime": {"python": "synthetic"},
        "readers": {"metadata-dab": {}, "observe": {}},
    }
    package = Path(harvest.__file__).parents[1]
    old = inventory(tmp_path, "old", package, tools)
    new = inventory(tmp_path, "new", package, tools)
    options = {"rerun": {"observe"}, "keep": {}}
    with bundles.immutable(folder / "harvest.db") as db:
        decision = decide(row, db, old, new, **options)
        assert decision["dependencies"] == ["metadata-dab"]
        assert decision["readers"]["observe"]["action"] == "rerun"
        Path(row["metadata"]).unlink()
        gone = decide(row, db, old, new, **options)
        for name in ("observe", "metadata-dab"):
            assert gone["readers"][name] == {"action": "unavailable", "reason": "missing original"}
    bundles.verify(folder, digest)
