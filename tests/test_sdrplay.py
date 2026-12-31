"""Exercise the SDRplay child with the compiled Soapy stub, including failed reads."""

from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import config, sources
from airsweeper.sources import sdrplay, soapy
from airsweeper.sources.session import SessionConfig
from airsweeper.synth.scene import mix


@pytest.fixture
def play(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[config.Radio, np.ndarray]:
    import subprocess

    stub = tmp_path / "libSoapySDR.so.0.8"
    subprocess.run(
        ["cc", "-shared", "-fPIC", Path(__file__).with_name("soapy_stub.c"), "-o", stub],
        check=True,
        timeout=15,
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", str(tmp_path))
    monkeypatch.setenv("DYLD_LIBRARY_PATH", str(tmp_path))
    monkeypatch.setattr(soapy, "CDLL", lambda _: pytest.fail("loaded SoapySDR in the parent"))
    monkeypatch.delenv("TEST_SOAPY_FAULT", raising=False)
    cfg = tmp_path / "radio.toml"
    cfg.write_text("""[[radio]]
label = "fixture"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
""")
    (radio,) = config.load(cfg).radios
    iq = mix([], 50_050_000, 2_000_000, 0.1500005, np.random.default_rng(31))
    samples = np.rint(iq.view(np.float32) * 2048).astype(np.int16).reshape(-1, 2)
    samples.tofile(tmp_path / "input")
    monkeypatch.setenv("TEST_PLAY_IQ", str(tmp_path / "input"))
    return radio, samples[100000:-1]


TUNING = SessionConfig(50_050_000, 2_000_000, 10)


def test_remote_play_needs_isolation(play: tuple[config.Radio, np.ndarray], tmp_path: Path) -> None:
    _, native = play
    cfg = tmp_path / "radio.toml"
    options = """[[radio]]
label = "test"
soapy_driver = "remote"
allowed_drivers = ["remote"]
channel = 1
device_args = { remote = "receiver.invalid", "remote:driver" = "sdrplay" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
"""
    cfg.write_text(options + 'driver = "soapy"')
    with pytest.raises(config.ConfigError, match="separate process"):
        config.load(cfg)
    cfg.write_text(options + 'driver = "sdrplay"')
    (radio,) = config.load(cfg).radios
    with closing(sources.open_source(radio)) as source:
        first = next(source.start(TUNING))
        np.testing.assert_array_equal(
            first.iq,
            native[: first.iq.size].astype(np.float32).reshape(-1).view(np.complex64) / 4096,
        )


def test_worker_stream_gain_readback(play: tuple[config.Radio, np.ndarray]) -> None:
    radio, _ = play
    with closing(sources.open_source(radio)) as source:
        stream = source.start(SessionConfig(TUNING.centre_hz, TUNING.rate_hz, 10.8))
        assert next(stream).config.gain == 11
        stream.set_gain(18.1)
        assert next(stream).config.gain == 18


def test_isolated_stream_and_file(play: tuple[config.Radio, np.ndarray], tmp_path: Path) -> None:
    radio, native = play
    with closing(sources.open_source(radio)) as source:
        info = source.describe()
        assert (info.driver, info.format, info.full_scale) == ("sdrplay", "ci16_le", 2048)
        stream = source.start(TUNING)
        first = next(stream)
        assert first.first == 0 and not first.iq.flags.writeable
        np.testing.assert_array_equal(
            first.iq,
            native[: first.iq.size].astype(np.float32).reshape(-1).view(np.complex64) / 2048,
        )
        with pytest.raises(sources.SourceError, match="retune"):
            stream.retune(0)
        stream.set_gain(15)
        settled = next(stream)
        assert settled.config.gain == 15
        assert settled.first == first.iq.size + 100_000
        assert settled.discarded == 100_000
        assert next(stream).discarded == 0
        stream.stop()
        assert next(stream, None) is None
        got = source.capture(50_050_000, 2_000_000, 0.1, 12, tmp_path / "capture")
        assert (got.gain, got.samples) == (12, 200000)
        assert (tmp_path / "capture").read_bytes() == native.astype("<i2").tobytes()


@pytest.mark.parametrize(
    ("failure", "reason"), [("crash-read", "disconnected"), ("stall-read", "timed out")]
)
def test_worker_failure_allows_fresh_session(
    play: tuple[config.Radio, np.ndarray],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    reason: str,
) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", failure)
    with closing(sources.open_source(radio)) as source:
        stream = source.start(TUNING)
        with monkeypatch.context() as short:
            short.setattr(sdrplay, "TIMEOUT", 0.4)
            with pytest.raises(sources.SourceError, match=reason):
                next(stream)
        monkeypatch.delenv("TEST_SOAPY_FAULT")
        fresh = source.start(TUNING)
        assert next(stream, None) is None
        assert next(fresh).first == 0


@pytest.mark.parametrize("failure", ["bias-write", "bias-stuck"])
def test_refuse_unconfirmed_power_off(
    play: tuple[config.Radio, np.ndarray], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", failure)
    with pytest.raises(sources.SourceError):
        sources.describe(radio)


def test_worker_open_has_deadline(
    play: tuple[config.Radio, np.ndarray], monkeypatch: pytest.MonkeyPatch
) -> None:
    radio, _ = play
    with monkeypatch.context() as stalled:
        stalled.setenv("TEST_SOAPY_FAULT", "stall-open")
        stalled.setattr(sdrplay, "TIMEOUT", 1.5)
        with pytest.raises(sources.SourceError, match="timed out during open"):
            sources.open_source(radio)
    with closing(sources.open_source(radio)) as source:
        assert source.describe().driver == "sdrplay"
