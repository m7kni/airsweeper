"""Named receivers only. The RTL subprocess loads only a test-owned fake."""

import sys
from pathlib import Path

import pytest

from airsweeper import config, sources
from airsweeper.cli import main
from airsweeper.sources import airspy, rtlsdr
from airsweeper.sources.session import SessionConfig
from tests.test_sources import NamedLibrary


@pytest.mark.parametrize(
    "settings",
    [
        "bias_t=true",
        '[[radio]]\nlabel="patch"\ndriver="airspy"\nbias_t=true',
        '[[radio]]\nlabel="patch"\ndriver="rtlsdr"\nbias_t=true',
        '[[radio]]\nlabel="patch"\ndriver="rtlsdr"\nserial="stick"\nbias_t=true\ndirect_sampling=1',
        '[[radio]]\nlabel="patch"\ndriver="soapy"\nsoapy_driver="hackrf"\nallowed_drivers=["hackrf"]\nserial="stick"\nbias_t=true',
        '[[radio]]\nlabel="patch"\ndriver="synthetic"\nserial="stick"\nbias_t=true',
        '[[radio]]\nlabel="patch"\ndriver="sdrplay"\nsoapy_driver="remote"\nallowed_drivers=["remote"]\nserial="stick"\nbias_t=true\nantenna="RX"\ndevice_args={remote="invented.invalid", "remote:driver"="sdrplay"}',
    ],
)
def test_refuse_power(tmp_path: Path, settings: str) -> None:
    path = tmp_path / "radios.toml"
    path.write_text(settings)
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_doctor_never_powers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(sources.lock.FOLDER, str(tmp_path / "locks"))
    library = NamedLibrary()
    monkeypatch.setattr(airspy, "_library", lambda: library)
    settings = tmp_path / "radios.toml"
    settings.write_text(
        '[[radio]]\nlabel="patch"\ndriver="airspy"\nserial="00000000000000ab"\nbias_t=true\n'
    )
    assert main(["doctor", "--data", str(tmp_path), "--config", str(settings)]) == 0
    output = capsys.readouterr().out
    assert "power requested, not confirmed" in output and "00000000000000ab" not in output
    assert library.power == [0]


def test_supervisor_cannot_add_power(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv(sources.lock.FOLDER, str(tmp_path / "locks"))
    monkeypatch.setenv(sources.FOUND, "[]")
    radio = config.Radio("patch", "airspy", "00000000000000ab", bias_t=True)
    info = airspy.Airspy(library=NamedLibrary()).describe()
    sources.share([(radio, info)])
    (tmp_path / "config.toml").write_text(
        '[[radio]]\nlabel="patch"\ndriver="airspy"\nserial="00000000000000ab"\n'
    )
    monkeypatch.setattr(sources, "_driver", lambda *_: pytest.fail("opened receiver"))
    assert main(["plan", "--data", str(tmp_path)]) != 0
    assert "matching local radio settings" in capsys.readouterr().err


def test_start_refused(tmp_path: Path) -> None:
    class Broken(NamedLibrary):
        def airspy_start_rx(self, device, callback, context) -> int:
            return -1

    library = Broken()
    radio = airspy.Airspy("00000000000000ab", library, bias_t=True)
    try:
        with pytest.raises(sources.SourceError):
            radio.capture(100_000_000, 2_500_000, 0.1, 1, tmp_path / "capture")
        assert library.power == [0, 1, 0]
    finally:
        radio.close()


_STICK = """
import runpy, sys, ctypes, ctypes.util
from pathlib import Path
log = Path(sys.argv.pop(1))
fault = sys.argv.pop(1)
class Stick:
    def rtlsdr_get_device_count(self): return 2 if fault == 'duplicate' else 1
    def rtlsdr_get_device_usb_strings(self, i, a, b, c):
        c.value = b'stick'
        return 0
    def rtlsdr_get_usb_strings(self, d, a, b, c):
        a.value = b'RTLSDRBlog'
        b.value = b'unknown' if fault == 'model' else b'Blog V4'
        c.value = b'other' if fault == 'swap' else b'stick'
        return 0
    def rtlsdr_set_bias_tee(self, dev, enabled):
        with log.open('a') as out: out.write(str(enabled))
        return -1 if fault == 'enable' and enabled else 0
    def rtlsdr_read_sync(self, dev, buf, size, total):
        total._obj.value = size
        return -1 if fault == 'read' else 0
    def __getattr__(self, key): return lambda *a: 0
ctypes.util.find_library = lambda name: 'fake'
ctypes.CDLL = lambda name: Stick()
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


@pytest.mark.parametrize(
    "fault,events",
    [
        ("", "010"),
        ("stream", "010"),
        ("default", "0"),
        ("duplicate", ""),
        ("swap", "0"),
        ("model", "0"),
        ("enable", "010"),
        ("read", "010"),
    ],
)
def test_rtl_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, events: str
) -> None:
    log = tmp_path / "log"
    log.touch()
    monkeypatch.setattr(
        rtlsdr, "PROGRAM", [sys.executable, "-c", _STICK, str(log), fault, rtlsdr.PROGRAM[1]]
    )
    monkeypatch.setattr(rtlsdr, "find_library", lambda _: "fake")
    source = rtlsdr.RtlSdr("stick", bias_t=fault != "default")
    if fault == "stream":
        stream = source.start(SessionConfig(100_000_000, 2_400_000, 10))
        try:
            assert next(stream).config.power_facts() == {
                "bias_t_requested": True,
                "bias_t_confirmed": False,
            }
        finally:
            stream.stop()
    elif fault in {"", "default"}:
        capture = source.capture(100_000_000, 2_400_000, 0.01, 10, tmp_path / "iq")
        if not fault:
            assert capture.rf_chain == {"bias_t_requested": True, "bias_t_confirmed": False}
    else:
        with pytest.raises(sources.SourceError):
            source.capture(100_000_000, 2_400_000, 0.01, 10, tmp_path / "iq")
    assert log.read_text() == events
