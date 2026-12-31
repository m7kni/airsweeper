"""Invented SDRplay samples through sweep and timed capture, without a driver."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from airsweeper import record, satellite_passes_cli, sigmf
from airsweeper.config import Config, ConfigError, PassPlan, Radio, Storage
from airsweeper.reductions import Reductions
from airsweeper.satellite_passes import Downlink, Pass
from airsweeper.sources.base import Capture, RadioInfo
from airsweeper.storage import Folder
from airsweeper.synth.interference import carrier

RADIO = Radio("bench", "sdrplay", bias_t=False)
INFO = RadioInfo(
    "sdrplay",
    1_000_000,
    500_000_000,
    (384_000, 96_000),
    0.8,
    (),
    "ci16_le",
    8192,
    rsp_model="RSPduo",
)
START = datetime(2025, 1, 1, tzinfo=UTC)


class Receiver:
    def __init__(self) -> None:
        self.choices: list[float | Reductions] = []

    def describe(self) -> RadioInfo:
        return INFO

    def close(self) -> None:
        pass

    def capture(
        self, centre_hz: int, rate_hz: int, seconds: float, gain: float | Reductions, path: Path
    ) -> Capture:
        self.choices.append(gain)
        assert isinstance(gain, Reductions), "expected paired gain reductions"
        count = round(seconds * rate_hz)
        rng = np.random.default_rng(21)
        # Step zero gives the best apparent SNR but overloads well before clipping.
        level = {0: 0.35, 2: 0.05}.get(gain.rfgr, 0.002)
        iq = level * carrier(rng, count / 48_000)
        raw = iq.view(np.float32) + rng.normal(0, 0.005, 2 * count)
        (raw * 8192).astype("<i2").tofile(path)
        return Capture(
            count,
            0,
            START + timedelta(seconds=len(self.choices)),
            seconds,
            rf_chain={"gains": gain.stages()},
        )


@pytest.mark.parametrize(("hz", "first"), [(55_000_000, 4), (65_000_000, 6)])
def test_probe_rejects_overload_without_clipping(tmp_path: Path, hz: int, first: int) -> None:
    source = Receiver()
    sweep(tmp_path, source, RADIO, mhz=hz / 1e6)
    assert source.choices[-2:] == [Reductions(2, 40)] * 2
    assert source.choices[0] == Reductions(first, 40)
    assert Reductions(0, 50) in source.choices
    assert len(source.choices) <= 6 + 2
    assert not list(Folder(tmp_path).recordings.glob("*.part"))


def sweep(
    tmp_path: Path, source: Receiver, radio: Radio, gain: str | float = "", mhz: float = 65
) -> None:
    plan = PassPlan("short", ((mhz, mhz + 0.01),), 0.1, visits=2, gain=gain)
    job = record.Recorder(
        Folder(tmp_path), Config(storage=Storage(reserve_gb=0)), radio, [(radio, INFO)], source
    )
    try:
        job.run([plan])
    finally:
        job.catalogue.close()


@pytest.mark.parametrize("fixed", [None, Reductions(1, 45), Reductions(3, None)])
def test_sweep_reuses_pair_and_saves_only_readback(
    tmp_path: Path, fixed: Reductions | None
) -> None:
    source = Receiver()
    radio = replace(RADIO, gains=fixed.stages(), agc=fixed.ifgr is None) if fixed else RADIO
    sweep(tmp_path, source, radio)
    expected = fixed or Reductions(2, 40)
    assert source.choices[-2:] == [expected, expected]
    assert len(source.choices) <= (2 if fixed else 8)
    paths = list(Folder(tmp_path).recordings.glob("*.sigmf-meta"))
    assert len(paths) == 2
    for path in paths:
        meta = sigmf.read_meta(path)
        assert meta.gain is None
        assert meta.rf_chain == {"gains": expected.stages()}


def test_numeric_pass_gain_rejected_even_with_fixed_stages(tmp_path: Path) -> None:
    source = Receiver()
    with pytest.raises(ConfigError, match=r"gains = \{ rfgr = 0, ifgr = 40 \}"):
        sweep(tmp_path, source, replace(RADIO, gains=Reductions().stages()), gain=0)
    assert not source.choices


def test_timed_capture_uses_starting_pair_without_probes(tmp_path: Path) -> None:
    source = Receiver()
    start = int(START.timestamp())
    event = Pass(Downlink(12345, 65_000_000, 10_000, "sat-telemetry"), start, start + 1, [0, 0])
    name = satellite_passes_cli._capture(
        tmp_path, source, INFO, RADIO, event, 96_000, simulate=True
    )
    assert source.choices == [Reductions(0, 40)]
    meta = sigmf.read_meta(tmp_path / name)
    assert meta.gain is None
    assert meta.rf_chain == {"gains": {"rfgr": 0, "ifgr": 40}}
