"""Exercise the receive-only SoapySDR C boundary with generated samples, never a radio."""

import ctypes as c
import subprocess
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import sources
from airsweeper.cli import main
from airsweeper.config import Radio
from airsweeper.sigmf import read_meta
from airsweeper.sources import SourceError, airspy, base, rtlsdr
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[c.CDLL]:
    from airsweeper.sources import soapy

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
    assert "standin" not in path.read_text()
    expected = mix([], 50_050_000, 2_000_000, 0.1500005, np.random.default_rng(7))
    assert (folder.recordings / meta.file).read_bytes() == expected[100_000:-1].astype(
        "<c8"
    ).tobytes()


@pytest.mark.parametrize("fault", ["timeout", "abrupt", "overflow", "rate", "activate"])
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
    from airsweeper.sources import soapy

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
