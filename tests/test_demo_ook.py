"""The demo promises plain keying, even when a reader knows remote controls."""

from pathlib import Path

import numpy as np
import pytest

from airsweeper import keying
from airsweeper.model import Certainty
from airsweeper.sources.synthetic import world
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.trial import analyse

HZ = 433_920_000
CENTRE = 433_950_000


def test_demo_ook_is_not_a_remote() -> None:
    scene = [Placement(g, hz, snr) for g, hz, snr in world() if abs(hz - CENTRE) < 1_000_000]
    device = next(p.generator for p in scene if p.generator.type == "ook-device")
    envelope = np.abs(device.make(np.random.default_rng(1), 1.0))
    assert not keying.read(envelope, device.rate_hz).remote, "demo repeats a remote code"
    seen = analyse(scene, CENTRE, 1.5, seed=CENTRE, detectors=["srd", "sensors"])
    assert any(
        abs(o.candidate.centre_hz - HZ) < 4000
        and o.named.type == "ook-device"
        and o.named.certainty == Certainty.MEASURED
        for o in seen
    )


def test_unchecked_remote_keeps_measured_keying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Model a reader that recognises the shared 24-bit generator, without a checksum.
    program = tmp_path / "rtl_433"
    program.write_text(
        '#!/bin/sh\necho \'{"model":"Generic-Remote","time":0.7}\'\n'
        'echo \'{"model":"Generic-Remote","time":0.75}\'\n'
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    device = generators()["ook-device"]
    envelope = np.abs(device.make(np.random.default_rng(1), 1.0))
    assert keying.read(envelope, device.rate_hz).remote
    seen = analyse([Placement(device, HZ, 25)], CENTRE, 1.5, detectors=["srd", "sensors"])
    (remote,) = [o for o in seen if o.named.type == "sensor-remote"]
    assert remote.named.certainty <= Certainty.MEASURED
    evidence = [f.evidence for f in remote.findings if f.evidence]
    assert any(e.type == "ook-device" and e.certainty == Certainty.MEASURED for e in evidence)
    levels = [e.certainty for e in evidence if e.type == "sensor-remote"]
    assert levels and max(levels) <= Certainty.MEASURED
