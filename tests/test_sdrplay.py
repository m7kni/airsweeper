"""Exercise the SDRplay child with the compiled Soapy stub, including failed reads."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper import config, sources
from airsweeper.cli import main
from airsweeper.reductions import Reductions, configured, rf_steps
from airsweeper.sigmf import read_meta
from airsweeper.sources import airspy, rtlsdr, sdrplay, soapy
from airsweeper.sources.session import SessionConfig, applied_config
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


TUNING = SessionConfig(50_050_000, 2_000_000, 0)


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
        stream = source.start(TUNING)
        with pytest.raises(sources.SourceError):
            sdrplay.set_reductions(stream, Reductions(7, 40))
        first = next(stream)
        assert first.config.reductions == Reductions(0, 40)
        np.testing.assert_array_equal(
            first.iq,
            native[: first.iq.size].astype(np.float32).reshape(-1).view(np.complex64) / 4096,
        )


@pytest.mark.usefixtures("play")
@pytest.mark.parametrize("mode", ["pinned", "roving", "stream", "powered"])
def test_agent_reduction_metadata(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from airsweeper import agent

    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    path = tmp_path / "radio.toml"
    args = ["agent", "--configured", "--config", str(path), "--data", str(tmp_path)]
    if mode == "roving":
        path.write_text("""[[radio]]
label = "fixture"
driver = "sdrplay"
soapy_driver = "remote"
allowed_drivers = ["remote"]
channel = 1
device_args = { remote = "receiver.invalid", "remote:driver" = "sdrplay" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
bias_t = false
agc = true
gains = { rfgr = 2 }
""")
        watch = tmp_path / "watch.toml"
        watch.write_text("""[[tuner]]
label = "fixture"
antenna = "beam"
[[watch]]
centre_hz = 50050000
rate_hz = 2000000
chunks = 2
""")
        args += ["--roving", str(watch)]
        expected = {"rfgr": 2}
    else:
        args += ["--radio", "fixture", "--centre-hz", "50050000", "--rate-hz", "2000000"]
        if mode == "pinned":
            args += ["--pinned", "50000000", "50100000", "50050000", "--chunks", "2"]
            expected = {"rfgr": 0, "ifgr": 40}
        else:
            if mode == "powered":
                monkeypatch.setenv("TEST_POWER_LOG", str(tmp_path / "events"))
                path.write_text(
                    path.read_text() + 'serial="isolated"\nbias_t=true\nantenna="Tuner 2 50 ohm"\n'
                )
            path.write_text(path.read_text() + "gains = { rfgr = 3, ifgr = 22 }\n")
            monkeypatch.setattr(
                agent, "_commands", lambda continuous: iter(["record", "read 2", "stop", "quit"])
            )
            expected = {"rfgr": 3, "ifgr": 22}
    assert main(args) == 0
    (saved,) = (tmp_path / "recordings").glob("*.sigmf-meta")
    meta = read_meta(saved)
    if mode == "pinned":
        assert meta.format == "cf32_le"  # processed channel, not native samples
    else:
        assert meta.format == "ci16_le"
        assert meta.full_scale == (4096 if mode == "roving" else 2048)
    assert meta.gain is None, "recorded a placeholder combined gain"
    assert meta.rf_chain and meta.rf_chain["gains"] == expected
    assert meta.rf_chain["agc"] is (mode == "roving") and "gain" not in meta.rf_chain
    if mode == "powered":
        assert meta.rf_chain["bias_t_requested"] is meta.rf_chain["bias_t"] is True
        assert "isolated" not in saved.read_text()
        assert (tmp_path / "events").read_text().splitlines()[-2:] == ["true", "false"]


@pytest.mark.usefixtures("play")
@pytest.mark.parametrize("mode", ["ST", "remote", "DT"])
def test_usable_sdrplay_rates(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", "fast-rates")
    monkeypatch.setenv("TEST_DUO", "1")
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    path = tmp_path / "radio.toml"
    if mode == "remote":
        path.write_text("""[[radio]]
label = "fixture"
driver = "sdrplay"
soapy_driver = "remote"
allowed_drivers = ["remote"]
channel = 1
device_args = { remote = "receiver.invalid", "remote:driver" = "sdrplay" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
""")
    else:
        path.write_text(path.read_text() + f'device_args = {{ mode = "{mode}" }}\n')
    assert main(["doctor", "--data", str(tmp_path), "--config", str(path)]) == 0
    report = capsys.readouterr().out.splitlines()[0]
    assert "10.66" not in report, "advertised unusable SDRplay rate"
    if mode == "DT":
        assert "best rate 2 MS/s" in report and "2/1.536" in report
    else:
        assert "best rate 10 MS/s" in report and "10/8, 8/6.4, 2/1.6" in report
        (radio,) = config.load(path).radios
        with closing(sources.open_source(radio)) as source:
            rate = source.describe().rates[0]
            source.start(replace(TUNING, rate_hz=rate)).stop()


def test_sdrplay_rate_override(play, tmp_path: Path, capsys) -> None:
    path = tmp_path / "radio.toml"
    text = path.read_text()
    args = ["check-bandplan", "--data", str(tmp_path), "--config", str(path)]
    path.write_text(text + "rate_hz = 10000000\n")
    assert main(args) == 0
    path.write_text(text + "rate_hz = 10660000\n")
    assert main(args) != 0, "accepted an unusable SDRplay rate override"
    assert "10 MS/s" in capsys.readouterr().err


def test_worker_rate_override(play, monkeypatch: pytest.MonkeyPatch) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", "fast-rates")
    with (
        closing(sources.open_source(radio)) as source,
        pytest.raises(sources.SourceError, match="10 MS/s"),
    ):
        source.start(replace(TUNING, rate_hz=10_660_000))


def test_worker_capture_error_is_private(play, tmp_path: Path) -> None:
    radio, _ = play
    with closing(sources.open_source(radio)) as source:
        with pytest.raises(sources.SourceError) as refused:
            source.capture(50_050_000, 2_000_000, 0.1, 0, tmp_path / "missing" / "capture")
        assert str(refused.value) == "SDRplay worker refused capture"


def test_worker_activation_failure(play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", "activate")
    with closing(sources.open_source(radio)) as source:
        with pytest.raises(sources.SourceError) as refused:
            source.capture(50_050_000, 2_000_000, 0.1, 0, tmp_path / "capture")
        assert str(refused.value) == "SDRplay worker refused capture: could not activate reception"
        monkeypatch.delenv("TEST_SOAPY_FAULT")
        assert source.capture(50_050_000, 2_000_000, 0.1, 0, tmp_path / "retry").samples == 200000


def test_default_reductions(play, tmp_path: Path) -> None:
    radio, _ = play
    with closing(sources.open_source(radio)) as source:
        got = source.capture(50_050_000, 2_000_000, 0.1, 0, tmp_path / "capture")
    assert got.rf_chain is not None
    assert got.rf_chain.get("gains") == {"rfgr": 0, "ifgr": 40}
    assert got.gain is None and "gain" not in got.rf_chain


def test_worker_stream_gain_readback(play: tuple[config.Radio, np.ndarray]) -> None:
    radio, _ = play
    with closing(sources.open_source(radio)) as source:
        info = source.describe()
        assert info.rsp_model == "RSPduo" and info.rsp_hiz is False and not info.gains
        with pytest.raises(sources.SourceError, match=r"gains = \{ rfgr = 0, ifgr = 40 \}"):
            source.start(replace(TUNING, gain=10.8))
        stream = source.start(replace(TUNING, reductions=Reductions(6, 21)))
        assert next(stream).config.reductions == Reductions(6, 21)
        with pytest.raises(sources.SourceError, match=r"gains = \{ rfgr = 0, ifgr = 40 \}"):
            stream.set_gain(18.1)
        stream.retune(70_000_000)
        sdrplay.set_reductions(stream, Reductions(9, 59))
        # The stub accepts step 9 even below 60 MHz. Reject before tuning.
        with pytest.raises(sources.SourceError, match="retune"):
            stream.retune(TUNING.centre_hz)
        assert next(stream).config == SessionConfig(70_000_000, 2_000_000, 0, Reductions(9, 59))
        sdrplay.set_reductions(stream, Reductions(3, None))
        assert applied_config(
            stream, replace(TUNING, centre_hz=70_000_000)
        ).reductions == Reductions(3, None)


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
        sdrplay.set_reductions(stream, Reductions(5, 33))
        settled = next(stream)
        assert settled.config.reductions == Reductions(5, 33)
        assert settled.first == first.iq.size + 100_000
        assert settled.discarded == 100_000
        assert next(stream).discarded == 0
        stream.stop()
        assert next(stream, None) is None
        got = source.capture(50_050_000, 2_000_000, 0.1, Reductions(4, 27), tmp_path / "capture")
        assert (got.gain, got.samples) == (None, 200000)
        assert got.rf_chain and got.rf_chain["gains"] == {"rfgr": 4, "ifgr": 27}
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


@pytest.mark.parametrize(
    "fault", ["", "swapped", "unverified", "unknown-model", "bias-ignored", "timeout", "wrong-port"]
)
def test_powered_duo(play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    radio, _ = play
    antenna = "Tuner 1 50 ohm" if fault == "wrong-port" else "Tuner 2 50 ohm"
    radio = replace(radio, serial="isolated", antenna=antenna, bias_t=True)
    log = tmp_path / "events"
    monkeypatch.setenv("TEST_POWER_LOG", str(log))
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)

    def record():
        with closing(sources.open_source(radio)) as source:
            return source.capture(TUNING.centre_hz, TUNING.rate_hz, 0.1, 0, tmp_path / "out")

    if fault:
        with pytest.raises(sources.SourceError, match="antenna power"):
            record()
    else:
        capture = record()
        assert capture.rf_chain and capture.rf_chain["bias_t"] is True
        assert capture.rf_chain["bias_t_requested"] is True
    if fault == "wrong-port":
        assert not log.exists()
        return
    events = log.read_text().splitlines()
    assert events[0] == "false"
    if fault in {"", "bias-ignored", "timeout"}:
        assert events[-2:] == ["true", "false"]
    else:
        assert "true" not in events


@pytest.mark.parametrize("requested,reply", [(True, None), (True, "off"), (False, "on")])
def test_stream_rejects_missing_or_conflicting_power_evidence(
    play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: bool, reply: str | None
) -> None:
    radio, _ = play
    log = tmp_path / "events"
    monkeypatch.setenv("TEST_POWER_LOG", str(log))
    radio = replace(radio, serial="isolated", antenna="Tuner 2 50 ohm", bias_t=requested)
    with closing(sdrplay.SDRplay(radio)) as source:
        request = source.request

        def altered(command, **fields):
            header, data = request(command, **fields)
            if command == "start":
                header.pop("power", None)
                if reply is not None:
                    header["power"] = reply
            return header, data

        monkeypatch.setattr(source, "request", altered)
        with pytest.raises(sources.SourceError, match="antenna power"):
            source.start(TUNING)
        assert log.read_text().splitlines()[-1] == "false"


def test_discover_isolated_duo(play, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(airspy, "serials", list)
    monkeypatch.setattr(rtlsdr, "serials", list)
    monkeypatch.setattr(soapy, "serials", list)
    monkeypatch.setattr(soapy, "devices", lambda **kwargs: [])
    monkeypatch.setenv("TEST_DUO", "1")
    monkeypatch.delenv("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE", raising=False)
    assert not sources.discover()
    monkeypatch.setenv("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE", "1")
    monkeypatch.setenv("TEST_SOAPY_FAULT", "service-stopped")
    problems: list[str] = []
    assert not sources.discover(problems)
    assert any("service" in error for error in problems)
    monkeypatch.delenv("TEST_SOAPY_FAULT")
    (radio,) = sources.discover()
    assert radio.device_args == {"mode": "ST"}
    assert sources.describe(radio).rx_channels == 1


@pytest.mark.parametrize(
    "setting",
    [
        "bias_t = true",
        'device_args = {biasT_ctrl = "true"}',
        'device_args = {mode = "DT"}\nrate_hz = 3000000',
    ],
)
def test_unsafe_settings(play, tmp_path: Path, setting: str) -> None:
    cfg = tmp_path / "radio.toml"
    with cfg.open("a") as handle:
        handle.write(setting)
    with pytest.raises(config.ConfigError, match=r"antenna power|one tuner"):
        config.load(cfg)


@pytest.fixture
def duo_args(play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("TEST_DUO", "1")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    cfg = tmp_path / "radio.toml"
    cfg.write_text(
        """[[pass]]
name = "pair"
ranges_mhz = [[50.0,50.1],[51.0,51.1]]
seconds = 0.1
"""
        + "".join(
            f"""[[radio]]
label = "tuner-{ch}"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = {{mode = "DT"}}
channel = {ch}
gains = {{rfgr = {ch + 1}, ifgr = {ch + 30}}}
fm_notch = {str(ch == 1).lower()}
dab_notch = {str(ch == 0).lower()}
"""
            for ch in (0, 1)
        )
    )
    return ["--data", str(tmp_path), "--config", str(cfg)]


def test_power_only_on_second_tuner(
    duo_args, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_POWER_LOG", str(tmp_path / "events"))
    path = tmp_path / "radio.toml"
    both = path.read_text().replace(
        'driver = "sdrplay"\nsoapy_driver', 'driver = "sdrplay"\nserial = "isolated"\nsoapy_driver'
    )
    path.write_text(both + 'bias_t=true\nantenna="Tuner 2 50 ohm"\n')
    out = tmp_path / "pair"
    assert main(["record-duo", *duo_args, "--out", str(out), "--pass", "pair"]) == 0
    saved = [read_meta(p) for p in out.rglob("*.sigmf-meta")]
    assert {m.radio: m.rf_chain["bias_t"] for m in saved if m.rf_chain} == {
        "tuner-0": False,
        "tuner-1": True,
    }


@pytest.mark.parametrize("fault", ["startup-a", "startup-b"])
def test_duo_settle_restart(
    play, duo_args, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _, samples = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    if fault == "startup-a":
        monkeypatch.setenv("TEST_UNTIMED", "1")
    out = tmp_path / "pairs"
    assert main(["record-duo", *duo_args, "--out", str(out), "--pass", "pair"]) == 0
    (pair,) = out.iterdir()
    metas = {m.radio: m for m in map(read_meta, pair.glob("*.sigmf-meta"))}
    for ch in (0, 1):
        meta = metas[f"tuner-{ch}"]
        assert (pair / meta.file).read_bytes() == (samples * (-1 if ch else 1)).astype(
            "<i2"
        ).tobytes()
        if fault == "startup-a":
            assert meta.global_index is None and meta.dropped is None and not meta.gaps
        else:
            assert meta.global_index == 100000
            assert meta.gaps == (((4093, 17),) if ch else ())


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("startup-repeat", "pair-timeout"),
        ("startup-abrupt", "pair-failed"),
        ("startup-timeout", "pair-timeout"),
        ("kept-first", "pair-overflow"),
        ("kept-later", "pair-overflow"),
        ("kept-tail", "pair-overflow"),
    ],
)
def test_duo_settle_failure(
    duo_args, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, fault: str, reason: str
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    out = tmp_path / "pairs"
    assert main(["record-duo", *duo_args, "--out", str(out), "--pass", "pair"]) != 0
    assert not list(out.iterdir())
    assert capsys.readouterr().err.strip() == f"airsweeper: SDRplay worker refused pair: {reason}"


def test_single_settle_overflow_still_fails(
    play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", "startup-a")
    with closing(sources.open_source(radio)) as source, pytest.raises(sources.SourceError):
        source.capture(50_050_000, 2_000_000, 0.1, 0, tmp_path / "capture")


def test_pair_cli_and_reopen(
    play, duo_args, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _, samples = play
    cfg = tmp_path / "radio.toml"
    common = duo_args
    assert main(["doctor", *common]) == 0
    report = capsys.readouterr().out
    assert (
        "tuners 1 and 2" in report and "2/1.536" in report and "IFGR" in report and "RFGR" in report
    )
    out = tmp_path / "pairs"
    command = ["record-duo", *common, "--out", str(out), "--pass", "pair"]
    monkeypatch.setenv("TEST_SOAPY_FAULT", "duo-lost")
    assert main(command) != 0
    assert not list(out.iterdir())
    monkeypatch.delenv("TEST_SOAPY_FAULT")
    assert main(command) == 0
    (pair,) = out.iterdir()
    metas = {m.radio: m for m in map(read_meta, pair.glob("*.sigmf-meta"))}
    for ch in (0, 1):
        meta = metas[f"tuner-{ch}"]
        assert meta.centre_hz == 50_050_000 + ch * 1_000_000
        assert meta.rf_chain is not None
        assert meta.gain is None and "gain" not in meta.rf_chain
        assert meta.rf_chain["channel"] == ch
        assert meta.rf_chain["gains"] == {"rfgr": ch + 1, "ifgr": ch + 30}
        assert meta.rf_chain["fm_notch"] == (ch == 1)
        assert meta.rf_chain["dab_notch"] == (ch == 0)
        assert meta.gaps == (((4093, 17),) if ch else ())
        assert (pair / meta.file).read_bytes() == (samples * (-1 if ch else 1)).astype(
            "<i2"
        ).tobytes()
    monkeypatch.setenv("TEST_FIXED", "1")
    assert main([*command, "--fixed-hz", "50050000"]) == 0
    fixed = [
        read_meta(path)
        for folder in out.iterdir()
        if folder != pair
        for path in folder.glob("*.sigmf-meta")
    ]
    assert sorted(m.centre_hz for m in fixed if m.radio == "tuner-0") == [50_050_000, 51_050_000]
    assert [m.centre_hz for m in fixed if m.radio == "tuner-1"] == [50_050_000, 50_050_000]
    cfg.write_text(
        cfg.read_text().split("[[radio]]")[0]
        + """[[radio]]
label = "solo"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = {mode = "ST"}
"""
    )
    assert sources.describe(config.load(cfg).radios[0]).rx_channels == 1


@pytest.mark.parametrize(
    "fault,step", [("unknown-model", 1), ("hiz", 5), ("bad-reduction", 3), ("bad-mode", 2)]
)
def test_reduction_limits(play, monkeypatch, tmp_path, fault, step) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    path = tmp_path / "capture"
    with closing(sources.open_source(radio)) as source, pytest.raises(sources.SourceError):
        source.capture(TUNING.centre_hz, TUNING.rate_hz, 0.1, Reductions(step, 40), path)
    assert not path.exists()


def test_fixed_rf_agc(play, monkeypatch, tmp_path) -> None:
    radio, _ = play
    monkeypatch.setenv("TEST_SOAPY_FAULT", "agc-only")
    with closing(sources.open_source(replace(radio, agc=True, gains={"rfgr": 2}))) as source:
        got = source.capture(TUNING.centre_hz, TUNING.rate_hz, 0.1, 0, tmp_path / "capture")
        assert got.rf_chain and got.rf_chain["agc"] is True
        assert got.rf_chain["gains"] == {"rfgr": 2}
    with pytest.raises(sources.SourceError, match="not ifgr"):
        sources.open_source(replace(radio, agc=True, gains={"rfgr": 2, "ifgr": 40}))


@pytest.mark.parametrize("value", [19, 60, 23.5, True, float("nan")])
def test_invalid_reductions(value) -> None:
    with pytest.raises(ValueError):
        configured({"rfgr": 0, "ifgr": value})


@pytest.mark.parametrize("value", [-1, 28, 0.5, True, float("nan")])
def test_invalid_steps(value) -> None:
    with pytest.raises(ValueError):
        configured({"rfgr": value, "ifgr": 40})


def test_rf_attenuation_order_and_band_edges() -> None:
    # SDRplay API 3.15 section 5: index is not attenuation, even for adjacent steps.
    assert list(rf_steps("RSP1", 100_000_000).items()) == [(0, 0), (2, 19), (1, 24), (3, 43)]
    assert list(rf_steps("RSP2", 1_200_000_000)) == [0, 1, 3, 4, 2, 5]
    assert 7 not in rf_steps("RSP1B", 50_000_000)
    assert 7 in rf_steps("RSP1B", 50_000_001)
    assert 7 not in rf_steps("RSP1A", 50_000_001)
    assert 5 not in rf_steps("RSPduo", 60_000_000, hiz=True)
    assert 9 not in rf_steps("RSPduo", 1_000_000_000)
    assert 21 in rf_steps("RSPdx-R2", 1_999_999, hdr=True)
    assert 21 not in rf_steps("RSPdx", 2_000_000, hdr=True)
    assert 27 in rf_steps("RSPdx", 250_000_001)
    assert 27 not in rf_steps("RSPdx", 250_000_000)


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
