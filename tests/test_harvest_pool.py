"""Exercise the Linux launcher with a stand-in core, never an installed decoder."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from airsweeper.harvest import decode, parse
from airsweeper.listen import decoder
from airsweeper.listen.pool import decoder_pool
from airsweeper.listen.sync import Transmission
from airsweeper.synth import fourfsk
from airsweeper.synth.scene import write_scene

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux decoder launcher")


@pytest.fixture
def launcher(tmp_path):
    core = tmp_path / "core.cpp"
    core.write_text(r"""
#include <csignal>
#include <filesystem>
#include <fstream>
#include <unistd.h>
extern "C" int dsd_core_main(int argc, char **argv) {
    if (std::filesystem::exists("kill")) raise(SIGKILL);
    auto root = std::filesystem::canonical("/proc/self/exe").parent_path();
    std::ofstream(root / "jobs", std::ios::app) << getppid() << ' ' << argv[0] << '\n';
    if (!std::filesystem::exists("input.wav")) return 9;
    std::ofstream("events") << "TGT: 1; SRC: 1; ENC;";
    return std::filesystem::exists(root / "fail") ? 17 : 0;
}
""")
    path = tmp_path / "pool"
    source = Path(__file__).resolve().parents[1] / "tools/dsd-pool.cpp"
    subprocess.run(["c++", "-std=c++17", source, core, "-o", path], check=True, timeout=30)
    return path


def test_pool_signal_status(launcher, tmp_path):
    iq = fourfsk.make_dmr_base(np.random.default_rng(2), 2)
    (tmp_path / "kill").touch()
    with decoder_pool(launcher) as reader:
        assert reader is not None
        with pytest.raises(ValueError, match=f"status {128 + signal.SIGKILL}$"):
            decoder.decode(reader, tmp_path, Transmission(0, iq.size, 0, "dmr"), iq)


def test_listen_keeps_legacy_wire_name(launcher, tmp_path, monkeypatch):
    (tmp_path / "dsd-fme-neo").symlink_to(launcher)
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = fourfsk.make_dmr_base(np.random.default_rng(2), 2)
    with decoder_pool(launcher) as reader:
        assert reader is not None
        decoder.decode(reader, tmp_path, Transmission(0, iq.size, 0, "dmr"), iq)
    assert (tmp_path / "jobs").read_text().split()[1:] == ["dsd-fme"]


@pytest.mark.parametrize("fail", [False, True])
def test_harvest_pool(launcher, tmp_path, monkeypatch, fail):
    program = tmp_path / "dsd-fme-neo"
    program.write_text("#!/bin/sh\nexit 99\n")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_HARVEST_DECODER_POOL", str(launcher))
    if fail:
        (tmp_path / "fail").touch()
    iq = fourfsk.make_dmr_base(np.random.default_rng(1), 2)
    meta = write_scene(tmp_path, "sample", iq, 440_000_000, 48000)
    plan = parse([f"{hz}:15000:listen-dmr" for hz in (440_000_000, 440_000_100)])
    work = decode.Work(tmp_path / "sample.sigmf-meta", meta, plan, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    jobs = tmp_path / "jobs"
    assert jobs.exists(), "harvest bypassed the configured decoder pool"
    first, second = jobs.read_text().splitlines()
    pid, name = first.split()
    assert name == "dsd-fme-neo" and second == first
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)
    calls = [item for row in rows.values() for kind, item in row.output if kind == "calls"]
    if fail:
        assert set(errors) == set(plan) and not calls
    else:
        assert not errors and calls and all(item["encrypted"] for item in calls)


def test_harvest_pool_matches_standalone(launcher, tmp_path, monkeypatch):
    program = tmp_path / "dsd-fme-neo"
    program.write_text(f"""#!{sys.executable}
from pathlib import Path
assert Path('input.wav').is_file()
with Path(__file__).with_name('standalone').open('a') as log:
    print('job', file=log)
Path('events').write_text('TGT: 1; SRC: 1; ENC;')
""")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = fourfsk.make_dmr_base(np.random.default_rng(1), 2)
    meta = write_scene(tmp_path, "sample", iq, 440_000_000, 48000)
    plan = parse(["440000000:15000:listen-dmr"])
    work = decode.Work(tmp_path / "sample.sigmf-meta", meta, plan, 0, False, tmp_path, True)

    monkeypatch.delenv("AIRSWEEPER_HARVEST_DECODER_POOL", raising=False)
    standalone, errors, _, digest = decode.scan(work, None)
    assert not errors and not (tmp_path / "jobs").exists()
    [result] = standalone.values()
    calls = [item for kind, item in result.output if kind == "calls"]
    assert result.visits > 0 and calls and all(item["encrypted"] for item in calls)
    assert (tmp_path / "standalone").read_text().splitlines() == ["job"]

    monkeypatch.setenv("AIRSWEEPER_HARVEST_DECODER_POOL", str(launcher))
    pooled, errors, _, pooled_digest = decode.scan(work, None)
    assert not errors and pooled_digest == digest
    assert (tmp_path / "jobs").read_text().split()[1:] == ["dsd-fme-neo"]
    assert (tmp_path / "standalone").read_text().splitlines() == ["job"]
    # Compare every Result field, including counters, call rows and sample ownership.
    assert pooled == standalone
