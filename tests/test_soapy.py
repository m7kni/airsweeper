"""Exercise the receive-only SoapySDR C boundary with generated samples, never a radio."""

import ctypes as c
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import config, sources
from airsweeper.cli import main
from airsweeper.config import PassPlan, Radio
from airsweeper.live import dsp
from airsweeper.plan import slices
from airsweeper.sigmf import Reader, export_pair, read_meta
from airsweeper.sources import SourceError, airspy, base, rtlsdr, soapy
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.stay import Stay
from airsweeper.storage import Folder
from airsweeper.supervise import Supervisor
from airsweeper.synth.scene import mix
from airsweeper.taxonomy import load


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[c.CDLL]:
    stub = tmp_path / "standin.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", Path(__file__).with_name("soapy_stub.c"), "-o", stub],
        check=True,
        timeout=15,
    )
    lib = c.CDLL(str(stub))
    monkeypatch.setattr(soapy, "CDLL", lambda name: lib)
    monkeypatch.setattr(airspy, "serials", list)
    monkeypatch.setattr(rtlsdr, "serials", list)
    monkeypatch.delenv(sources.FOUND, raising=False)
    monkeypatch.delenv("TEST_SOAPY_FAULT", raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    # 50 ms of settling, 100 ms of recording and a final delayed overflow check.
    iq = mix([], 50_050_000, 2_000_000, 0.1500005, np.random.default_rng(7)).astype(np.complex64)
    c.c_void_p.in_dll(lib, "iq").value = iq.ctypes.data
    c.c_size_t.in_dll(lib, "samples").value = iq.size
    yield lib
    for name in ("allocated", "active", "streams", "opened"):
        assert c.c_int.in_dll(lib, name).value == 0, name


def test_hackrf_native_rx_only(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_HACK", "1")
    monkeypatch.delenv("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE", raising=False)
    (radio,) = [item for item in sources.discover() if item.soapy_driver == "hackrf"]
    for fault in ("bias-write", "bias-stuck", "unverified"):
        monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
        with pytest.raises(SourceError, match="bias"):
            sources.describe(radio)
    monkeypatch.delenv("TEST_SOAPY_FAULT")
    path = tmp_path / "native"
    with closing(sources.open_source(radio)) as source:
        info = source.describe()
        assert (info.format, info.full_scale) == ("ci8", 128)
        assert set(info.gain_stages) == {"AMP", "LNA", "VGA"}
        monkeypatch.setenv("TEST_SOAPY_FAULT", "fast-rates")
        assert source.describe().rates[0] == 10_660_000
        monkeypatch.setenv("TEST_SOAPY_FAULT", "timeout")
        with pytest.raises(SourceError, match="timeout"):
            source.capture(50_050_000, 2_000_000, 0.1, 70, path)
        monkeypatch.setenv("TEST_SOAPY_FAULT", "bias-stuck")
        with pytest.raises(SourceError, match="bias"):
            source.capture(50_050_000, 2_000_000, 0.1, 70, path)
        monkeypatch.delenv("TEST_SOAPY_FAULT")
        capture = source.capture(50_050_000, 2_000_000, 0.1, 70, path)
        assert capture.rf_chain == {
            "bias_t": False,
            "gains": {"amp": 0, "lna": 40, "vga": 30},
            "gain": 70,
            "channel": 0,
        }
        iq = mix([], 50_050_000, 2_000_000, 0.1500005, np.random.default_rng(7)).astype(
            np.complex64
        )
        assert path.read_bytes() == (iq[100000:-1].view(np.float32) * 128).astype(np.int8).tobytes()
        stream = source.start(SessionConfig(50_050_000, 2_000_000, 10))
        stream.set_gain(80)
        chunk = next(stream)
        assert chunk.config.gain == 80
        expected = np.fromfile(path, dtype=np.int8).astype(np.float32).view(np.complex64) / 128
        np.testing.assert_array_equal(chunk.iq, expected[: chunk.iq.size])
    assert c.c_int.in_dll(library, "tx_calls").value == 0


@pytest.mark.parametrize("command", ["plan", "run"])
def test_bladerf_disk_estimate(
    library: c.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    command: str,
) -> None:
    Folder(tmp_path).config.write_text("""[storage]
reserve_gb = 0.0
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 1.0
""")
    monkeypatch.setenv(sources.FOUND, "[]")
    monkeypatch.setattr(Supervisor, "run", lambda _: 0)
    assert main([command, "--data", str(tmp_path)]) == 0
    # One channel at two million pairs of floats per second. Allow no compression saving.
    output = capfd.readouterr().out
    assert "16 MB to 16 MB" in output
    assert "64 MB more" in output


def test_registry_does_not_assume_a_fixed_tuning_range(
    library: c.CDLL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", "wide")
    radio = Radio("test", "soapy")
    planned = slices(PassPlan("dect", ((1880, 1900),)), [(radio, sources.describe(radio))])
    assert any(1_880_000_000 <= item.centre_hz <= 1_900_000_000 for item in planned)
    known = load()
    assert known["dect"].recognition == "detector"
    assert known["dect"].told_by == "marker"
    reasons = {key: item.reason for key, item in known.items() if item.recognition == "none"}
    assert reasons["wifi"]
    assert all(reasons.values())
    assert not {
        key: reason
        for key, reason in reasons.items()
        if "tuning range of the supported radios" in reason or "radios cannot tune" in reason
    }


@pytest.mark.parametrize(("rate", "supported"), [(1_500_000, True), (2_500_000, False)])
def test_private_rate_check(library: c.CDLL, tmp_path: Path, rate: int, supported: bool) -> None:
    from tools.private_checks import _hil

    path = tmp_path / "radio.toml"
    path.write_text(f'[[radio]]\nlabel="test"\ndriver="soapy"\nserial="standin"\nrate_hz={rate}\n')
    assert list(_hil(path)) == [supported]


def test_doctor_and_record_bladerf(
    library: c.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    folder = Folder(tmp_path)
    folder.config.write_text("""[storage]
reserve_gb = 0.0
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 0.1
gain = 12.0
""")
    assert main(["doctor", "--data", str(tmp_path)]) == 0
    doctor = capfd.readouterr()
    assert "radio soapy (soapy): 40 to 300 MHz, best rate 2 MS/s" in doctor.out
    assert "standin" not in doctor.out + doctor.err
    monkeypatch.setenv("TEST_SOAPY_FAULT", "retry")
    assert main(["record", "--data", str(tmp_path)]) == 0
    assert c.c_int.in_dll(library, "attempts").value == 2
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert (meta.format, meta.samples, meta.rate_hz, meta.centre_hz) == (
        "cf32_le",
        200_000,
        2_000_000,
        50_050_000,
    )
    assert meta.dropped is None and meta.gaps == ()
    assert meta.gain == 12
    assert "standin" not in path.read_text()
    expected = mix([], 50_050_000, 2_000_000, 0.1500005, np.random.default_rng(7))
    assert (folder.recordings / meta.file).read_bytes() == expected[100_000:-1].astype(
        "<c8"
    ).tobytes()


@pytest.mark.parametrize("gain", ["12.8", '"auto"'])
def test_record_uses_the_applied_gain_after_a_retry(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gain: str
) -> None:
    folder = Folder(tmp_path)
    folder.config.write_text(f"""[storage]
reserve_gb = 0.0
[[radio]]
label = "test"
driver = "soapy"
rate_hz = 1_000_000
gain = {gain}
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 0.4
""")
    iq = mix([], 50_050_000, 1_000_000, 0.450001, np.random.default_rng(9))
    c.c_void_p.in_dll(library, "iq").value = iq.ctypes.data
    c.c_size_t.in_dll(library, "samples").value = iq.size
    monkeypatch.setenv("TEST_SOAPY_FAULT", "retry")
    assert main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert (meta.rate_hz, meta.samples) == (1_000_000, 400_000)
    assert meta.gain == c.c_double.in_dll(library, "gain").value
    if gain == "12.8":
        assert meta.gain == 13
    assert not list(folder.recordings.glob("*.part"))


@pytest.mark.parametrize("fault", ["timeout", "abrupt", "overflow", "rate", "gain", "activate"])
def test_bad_stream_is_not_a_clean_recording(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    with (
        closing(sources.open_source(Radio("test", "soapy"))) as source,
        pytest.raises(
            SourceError, match={"abrupt": "overflow", "activate": "activate"}.get(fault, fault)
        ),
    ):
        source.capture(50_050_000, 2_000_000, 0.1, 12, tmp_path / "iq")


def test_consecutive_files_hold_what_one_file_would(library: c.CDLL, tmp_path: Path) -> None:
    rate = 2_000_000
    paths = [tmp_path / "first", tmp_path / "second"]
    with closing(sources.open_source(Radio("test", "soapy"))) as source:
        assert source.stays
        source.capture(50_050_000, rate, 0.1, 12, tmp_path / "one")
        offset = c.c_size_t.in_dll(library, "offset")
        offset.value = 0
        files = Stay(paths, [80_000, 120_000], rate, 8)
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(source.capture, 50_050_000, rate, 0.1, 12, paths[0], stay=files)
            first, second = files.captures(job)
    assert b"".join(path.read_bytes() for path in paths) == (tmp_path / "one").read_bytes()
    assert (first.samples, second.samples) == (80_000, 120_000)
    assert first.gain == second.gain and first.rf_chain == second.rf_chain
    assert first.gain is not None and first.rf_chain


def test_an_error_after_the_last_sample_rejects_a_whole_file(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", "overflow")
    rate = 2_000_000
    with closing(sources.open_source(Radio("test", "soapy"))) as source:
        files = Stay([tmp_path / "one"], [rate // 10], rate, 8)
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(
                source.capture, 50_050_000, rate, 0.1, 12, tmp_path / "one", stay=files
            )
            with pytest.raises(SourceError, match="overflow"):
                next(files.captures(job))
    assert (tmp_path / "one").stat().st_size == rate // 10 * 8


def test_clock_reports_a_persistent_gap(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rate = 1_000_000
    iq = mix([], 50_050_000, rate, 2.550001, np.random.default_rng(8)).astype(np.complex64)
    c.c_void_p.in_dll(library, "iq").value = iq.ctypes.data
    c.c_size_t.in_dll(library, "samples").value = iq.size
    offset = c.c_size_t.in_dll(library, "offset")

    def clock() -> float:
        # A tenth of a second goes missing after the first hundred short reads kept.
        kept = offset.value - 50_000
        return kept / rate + (0.1 if kept > 100 * 4093 else 0)

    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=clock))
    with closing(sources.open_source(Radio("test", "soapy"))) as source:
        capture = source.capture(50_050_000, rate, 2.5, 12, tmp_path / "iq")
    assert capture.dropped == 100_000
    assert capture.gaps == ((409_300, 100_000),)


def test_only_open_the_exact_device(library: c.CDLL, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", "two")
    for serial in ("", "oth", "other,driver=bad"):
        with pytest.raises(SourceError):
            sources.open_source(Radio("test", "soapy", serial))
    with closing(sources.open_source(Radio("test", "soapy", "other"))) as source:
        assert source.describe().gains[-1] == 25
    monkeypatch.setenv("TEST_SOAPY_FAULT", "swapped")
    with pytest.raises(SourceError):
        sources.open_source(Radio("test", "soapy", "standin"))


def test_failed_probe_releases_the_device(
    library: c.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", "range")
    assert main(["plan", "--data", str(tmp_path)]) == 1
    error = capfd.readouterr().err
    assert "FPGA" in error and "standin" not in error


@pytest.mark.parametrize("fault", ["module", "abi", "library", "permission", "duplicate"])
def test_optional_driver_failure_preserves_native_radios(
    library: c.CDLL, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(airspy, "serials", lambda: ["native"])
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    if fault == "library":

        def missing(name: str) -> None:
            raise OSError("missing")

        monkeypatch.setattr(soapy, "CDLL", missing)
    problems: list[str] = []
    assert sources.discover(problems) == [Radio("airspy", "airspy", "native")]
    assert problems and "SoapySDR" in problems[0]
    with pytest.raises(SourceError):
        sources.open_source(Radio("test", "soapy"))


@pytest.mark.parametrize(
    ("driver", "channel", "serial", "rate", "full_scale"),
    [
        pytest.param("bladerf", 0, "standin", 2_000_000, 2048.0, id="bladerf"),
        pytest.param("fixture", 1, "", 2_400_000, 8192.0, id="local"),
        pytest.param("remote", 1, "remote-choice", 2_400_000, 4096.0, id="remote"),
    ],
)
def test_configured_module_records_native_cs16(
    library: c.CDLL,
    tmp_path: Path,
    driver: str,
    channel: int,
    serial: str,
    rate: int,
    full_scale: float,
) -> None:
    centre = 50_050_000
    settle, kept = rate // 20, rate // 10
    iq = mix([], centre, rate, (settle + kept + 1) / rate, np.random.default_rng(10))
    native = np.rint(iq.view(np.float32) * full_scale).astype(np.int16).reshape(-1, 2)
    c.c_void_p.in_dll(library, "native_iq").value = native.ctypes.data
    c.c_size_t.in_dll(library, "samples").value = len(native)
    device_args = (
        {"remote": "receiver.invalid", "remote:driver": "fixture"} if driver == "remote" else {}
    )
    stream_args = {"remote:mtu": 1400, "remote:window": 65536} if driver == "remote" else {}
    choices = soapy.devices(soapy_driver=driver, allowed_drivers=(driver,), device_args=device_args)
    selection = {"serial": serial} if serial else {"path": "receiver-slot"}
    assert choices == [{"driver": driver} | device_args | selection]
    path = tmp_path / "samples"
    with closing(
        soapy.Soapy(
            serial,
            soapy_driver=driver,
            allowed_drivers=(driver,),
            channel=channel,
            device_args=device_args,
            stream_args=stream_args,
        )
    ) as radio:
        info = radio.describe()
        assert info.format == "ci16_le" and radio.full_scale == full_scale
        assert info.rates[0] == rate
        capture = radio.capture(centre, rate, 0.1, 12.8, path)
    assert (capture.samples, capture.gain) == (kept, 13.0)
    assert (capture.dropped, capture.gaps) == (None, ())
    assert path.read_bytes() == native[settle:-1].astype("<i2").tobytes()


def test_applied_agc_and_first_kept_hardware_time(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(tmp_path)
    folder.config.write_text("""[storage]
reserve_gb = 0.0
[[radio]]
label = "test"
driver = "soapy"
agc = true
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 0.1
""")
    monkeypatch.setenv("TEST_SOAPY_FAULT", "timed-agc")
    assert main(["record", "--data", str(tmp_path)]) == 0
    assert c.c_int.in_dll(library, "attempts").value == 1
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert meta.gain == 17.5
    assert meta.rf_chain == {"channel": 0, "agc": True, "gain": 17.5}
    assert meta.global_index == 2_100_000  # 1 second plus 50 ms settling at 2 MS/s
    with Reader(folder.recordings, meta) as reader:
        export_pair(reader, tmp_path / "export", "copy")
    copied = (tmp_path / "export" / "copy.sigmf-meta").read_text()
    assert "rf_chain" not in copied and "global_index" not in copied


def test_requested_control_cannot_be_silently_ignored(library: c.CDLL) -> None:
    with (
        closing(sources.open_source(Radio("test", "soapy", clock_source="external"))) as source,
        pytest.raises(SourceError, match="ClockSource"),
    ):
        source.start(SessionConfig(50_050_000, 2_000_000, 12))


def test_configured_rf_chain_records_readbacks(library: c.CDLL, tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    folder.config.write_text("""[storage]
reserve_gb = 0.0
[[radio]]
label = "test"
driver = "soapy"
clock_source = "gpsdo"
time_source = "external"
antenna = "RX2"
antenna_port = 1
ppm = -1.25
bandwidth_hz = 1200044
gains = { lna = 3.2, mixer = 4, vga = 5 }
agc = false
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 0.1
""")
    assert main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    assert read_meta(path).rf_chain == {
        "clock_source": "gpsdo",
        "time_source": "external",
        "antenna": "RX2",
        "antenna_port": 1,
        "channel": 0,
        "gain": 12,
        "agc": False,
        "gains": {"lna": 3, "mixer": 4, "vga": 5},
        "ppm": -1.25,
        "bandwidth_hz": 1200000,
    }
    with (
        closing(
            sources.open_source(Radio("test", "soapy", antenna="RX", antenna_port=1))
        ) as source,
        pytest.raises(SourceError, match="antenna_port"),
    ):
        source.start(SessionConfig(50_050_000, 2_000_000, 12))


@pytest.mark.parametrize(
    ("action", "expected"), [("start", 13), ("change", 16), ("same-step", 13), ("retune", 9.5)]
)
def test_stream_gain_readback(
    library: c.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, expected: float
) -> None:
    requested = SessionConfig(50_050_000, 1_000_000, 12.8)
    with closing(sources.open_source(Radio("test", "soapy"))) as source:
        stream = RecordingSession(
            source.start(requested),
            requested,
            epoch=datetime(2026, 1, 1, tzinfo=UTC),
            synthetic=True,
            max_bytes=8 * 17,
        )
        try:
            if action != "start":
                next(stream)
                if action == "retune":
                    monkeypatch.setenv("TEST_SOAPY_FAULT", "limit")
                    stream.retune(51_050_000)
                else:
                    stream.set_gain(15.7 if action == "change" else 13.2)
            stream.start_recording(tmp_path)
            chunk = next(stream)
            saved = stream.stop_recording()
            assert saved is not None
            meta = read_meta(tmp_path / f"{saved.name}.sigmf-meta")
            assert meta.samples == chunk.iq.size
            assert meta.gain == expected
            assert chunk.config.gain == expected
            assert chunk.discarded == (0 if action == "start" else 50_000)
        finally:
            stream.stop()


@pytest.mark.parametrize("fault", ["gain", "gain-status"])
def test_stream_gain_readback_failure(
    library: c.CDLL, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    with closing(sources.open_source(Radio("test", "soapy"))) as source:
        stream = source.start(SessionConfig(50_050_000, 1_000_000, 12))
        next(stream)
        monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
        with pytest.raises(SourceError, match="gain"):
            stream.set_gain(15)
        assert next(stream, None) is None  # cannot label changed hardware with stale gain


def test_remote_config_to_record_and_stream(library: c.CDLL, tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    folder.config.write_text("""[storage]
reserve_gb = 0.0
[[radio]]
label = "test"
driver = "soapy"
soapy_driver = "remote"
allowed_drivers = ["remote"]
channel = 1
device_args = { remote = "receiver.invalid", "remote:driver" = "fixture" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
gain = 12.0
[[pass]]
name = "sample"
ranges_mhz = [[50.0, 50.1]]
seconds = 0.1
""")
    rate = 2_400_000
    iq = mix([], 50_050_000, rate, 360001 / rate, np.random.default_rng(17))
    native = np.rint(iq.view(np.float32) * 4096).astype(np.int16).reshape(-1, 2)
    c.c_void_p.in_dll(library, "native_iq").value = native.ctypes.data
    c.c_size_t.in_dll(library, "samples").value = len(native)
    assert main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert (meta.format, meta.full_scale, meta.samples) == ("ci16_le", 4096, 240000)
    assert "receiver.invalid" not in path.read_text() and "remote-choice" not in path.read_text()
    expected = native[120000:-1].astype(np.float32).reshape(-1).view(np.complex64) / 4096
    with Reader(folder.recordings, meta) as reader:
        np.testing.assert_array_equal(reader.read(0, meta.samples), expected)
    data = (folder.recordings / meta.file).read_bytes()
    np.testing.assert_array_equal(dsp.samples(data, meta.format, meta.full_scale), expected)
    (radio,) = config.load(folder.config).radios
    with closing(sources.open_source(radio)) as source:
        stream = source.start(SessionConfig(50_050_000, rate, 12))
        first = next(stream)
        with pytest.raises(SourceError, match="tune"):
            stream.retune(0)
        second = next(stream)
        assert second.first == first.iq.size and second.config == first.config
        assert not first.iq.flags.writeable
        np.testing.assert_array_equal(first.iq, expected[: first.iq.size])
        stream.set_gain(14)
        assert next(stream).config.gain == 14
    assert next(stream, None) is None


def test_probe_needs_an_allowed_driver_and_explicit_remote_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(soapy, "CDLL", lambda _: pytest.fail("loaded SoapySDR before validation"))
    with pytest.raises(SourceError, match="not allowed"):
        soapy.devices(soapy_driver="fixture")
    with pytest.raises(SourceError, match="explicit endpoint"):
        soapy.Soapy(soapy_driver="remote", allowed_drivers=("remote",))
    with pytest.raises(SourceError, match="separate process"):
        soapy.Soapy(soapy_driver="sdrplay", allowed_drivers=("sdrplay",))


@pytest.mark.parametrize(
    ("channel", "fault", "error"),
    [
        (5, "", "RX channel is not available"),
        (0, "native-format", "does not provide native CS16"),
        (0, "native-scale", "invalid CS16 full scale"),
    ],
)
def test_native_probe_releases_the_device_on_failure(
    library: c.CDLL, monkeypatch: pytest.MonkeyPatch, channel: int, fault: str, error: str
) -> None:
    monkeypatch.setenv("TEST_SOAPY_FAULT", fault)
    with pytest.raises(SourceError, match=error):
        soapy.Soapy(soapy_driver="bladerf", channel=channel)
