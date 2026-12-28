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
