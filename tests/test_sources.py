"""The radio drivers, against stand-ins for the driver library and the outside program."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import threading
import time
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from airsweeper import sources
from airsweeper.cli import main
from airsweeper.config import PassPlan, Radio
from airsweeper.plan import slices
from airsweeper.sources import airspy, rtlsdr
from airsweeper.sources.airspy import Airspy, _Transfer
from airsweeper.sources.base import SETTLE_S, Pace, SourceError, Writer
from airsweeper.sources.rtlsdr import RtlSdr, serials

RATE = 1_000_000
BLOCK = 65_536


def _paced(
    seconds: float, late: Callable[[float], float] = lambda t: 0.0, rate: float = RATE
) -> Pace:
    """What the clock makes of blocks of 20 ms that arrive late(t) seconds after they were sampled."""
    pace = Pace(RATE)
    for n in range(1, round(seconds * 50) + 1):
        pace.add(round(rate / 50), at=n / 50 + late(n / 50))
    return pace


def test_clock_finds_each_gap_and_its_place() -> None:
    lost, gaps = _paced(10, lambda t: 0.25 * (t > 3) + 0.1 * (t > 7)).finish()
    assert lost == pytest.approx(0.35 * RATE, abs=10)
    assert [at for at, _ in gaps] == [3 * RATE, 7 * RATE]
    assert [count for _, count in gaps] == pytest.approx([0.25 * RATE, 0.1 * RATE], abs=10)


@pytest.mark.parametrize(
    "late",
    [
        lambda t: 0.8 * (3 < t < 4),  # a stall, after which everything still comes
        lambda t: 0.015 * (round(50 * t) % 7) / 7,  # blocks that are never quite on time
        lambda t: 1e-4 * t,  # a radio whose clock is out by 100 parts in a million
        lambda t: 0.95 * (t > 9.9),  # the last samples are handed over late
    ],
    ids=["stall", "jitter", "crystal", "end"],
)
def test_clock_does_not_take_a_delay_for_loss(late: Callable[[float], float]) -> None:
    assert _paced(10, late).finish() == (0, ())


def test_clock_counts_many_gaps_that_are_each_too_short_to_place() -> None:
    lost, gaps = _paced(10, lambda t: 0.01 * int(4 * t)).finish()
    assert lost == pytest.approx(0.36 * RATE, rel=0.05)
    assert gaps == ()


def test_clock_adds_what_the_driver_reports_only_once() -> None:
    pace = Pace(RATE, driver_tells=True)
    for n in range(1, 501):
        if n == 200:
            pace.lose(RATE // 10)
        pace.add(RATE // 50, at=n / 50 + 0.1 * (n >= 200))
    assert pace.finish() == (RATE // 10, ((199 * RATE // 50, RATE // 10),))


def test_a_short_capture_is_not_called_whole() -> None:
    assert _paced(1.5).finish() == (None, ())


def test_a_radio_that_is_too_fast_is_found_in_a_short_recording() -> None:
    pace = Pace(6 * RATE)
    for n in range(1, 151):  # asked for 5 seconds at 6 million, and got them in 3 at 10 million
        pace.add(RATE // 5, at=n / 50)
    with pytest.raises(SourceError, match=r"gives 10\.\d+ million samples a second, not 6\.00"):
        pace.finish()


@pytest.mark.parametrize("share", [0.6, 1.7])
def test_another_rate_than_asked_for_is_an_error(share: float) -> None:
    with pytest.raises(SourceError, match=f"gives {share:.2f} million samples a second, not 1.00"):
        _paced(10, rate=share * RATE).finish()


class Library:
    """Sends a rising count as samples, so that a missing or repeated one shows."""

    rates = (2_500_000, 10_000_000)

    def __init__(self, refuse: str = "", drop: int = 0, *, stall: bool = False) -> None:
        self.refuse = refuse
        self.drop = drop
        self.stall = stall
        self.calls: list[tuple[str, int]] = []
        self.running = threading.Event()
        self.thread: threading.Thread | None = None

    def airspy_error_name(self, code: Any) -> bytes:
        return b"AIRSPY_ERROR_MADE_UP"

    def airspy_get_samplerates(self, device: Any, out: Any, count: Any) -> int:
        if count.value == 0:
            out._obj.value = 2
        else:
            out[0], out[1] = self.rates
        return 0

    def airspy_open(self, out: Any) -> int:
        self.calls.append(("airspy_open", 0))
        if self.refuse == "airspy_open":
            return -1
        out._obj.value = 1  # an invented handle, never dereferenced
        return 0

    def airspy_close(self, device: Any) -> int:
        self.calls.append(("airspy_close", device.value))
        return 0

    def airspy_start_rx(self, device: Any, callback: Any, context: Any) -> int:
        self.calls.append(("airspy_start_rx", 0))
        self.running.set()
        if self.stall:
            return 0

        def send() -> None:
            sent = 0
            while self.running.is_set():
                numbers = np.arange(sent, sent + BLOCK, dtype=np.uint32)
                sent += BLOCK
                transfer = _Transfer(
                    None, None, numbers.ctypes.data, BLOCK, self.drop if sent == 4 * BLOCK else 0, 2
                )
                if callback(ctypes.pointer(transfer)) != 0:
                    return

        self.thread = threading.Thread(target=send)
        self.thread.start()
        return 0

    def airspy_stop_rx(self, device: Any) -> int:
        self.calls.append(("airspy_stop_rx", 0))
        self.running.clear()
        if self.thread is not None:
            self.thread.join()
        return 0

    def __getattr__(self, name: str) -> Any:
        def call(device: Any, value: Any = None) -> int:
            self.calls.append((name, getattr(value, "value", 0)))
            return -1 if name == self.refuse else 0

        return call


class NamedLibrary(Library):
    copies = 1
    number = 0xAB

    def airspy_list_devices(self, found: Any, count: int) -> int:
        for i in range(self.copies):
            found[i] = 0xAB
        return self.copies

    def airspy_open_sn(self, out: Any, number: Any) -> int:
        assert number.value == 0xAB
        return self.airspy_open(out)

    def airspy_board_partid_serialno_read(self, device: Any, out: Any) -> int:
        out._obj.serial_no[3] = self.number
        return 0

    @property
    def power(self) -> list[int]:
        return [value for key, value in self.calls if key == "airspy_set_rf_bias"]


def test_named_aerial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import closing

    from airsweeper import config, sources
    from airsweeper.sources.session import SessionConfig

    settings = tmp_path / "radio.toml"
    settings.write_text(
        '[[radio]]\nlabel="patch"\ndriver="airspy"\nserial="00000000000000ab"\nbias_t=true\n'
    )
    library = NamedLibrary()
    monkeypatch.setattr(airspy, "_library", lambda: library)
    monkeypatch.setenv(sources.lock.FOLDER, str(tmp_path / "locks"))
    (radio,) = config.load(settings).radios
    with closing(sources.open_source(radio)) as source:
        source.describe()
        assert library.power == [0]
        got = source.capture(100_000_000, RATE, 0.01, 12, tmp_path / "iq")
        assert library.power == [0, 1, 0]
        assert got.rf_chain == {"bias_t_requested": True, "bias_t": True}
        session = source.start(SessionConfig(100_000_000, 2_500_000, 10))
        assert library.power[-1] == 1
        session.stop()
        assert library.power == [0, 1, 0, 1, 0]


@pytest.mark.parametrize(
    "field,value", [("copies", 0), ("copies", 2), ("number", 0), ("number", 5)]
)
def test_unverified_aerial(field: str, value: int) -> None:
    library = NamedLibrary()
    setattr(library, field, value)
    with pytest.raises(SourceError, match="serial"):
        Airspy("00000000000000ab", library=library, bias_t=True)
    assert 1 not in library.power


class MiniLibrary(Library):
    rates = (3_000_000, 6_000_000)


def test_airspy_mini_shared_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(sources.FOUND, "[]")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    info = Airspy(library=MiniLibrary()).describe()
    radio = Radio("mini", "airspy", rate_hz=3_000_000)
    sources.share([(radio, info)])
    (tmp_path / "config.toml").write_text("""[storage]
reserve_gb = 0
[[pass]]
name = "flat"
ranges_mhz = [[40, 44]]
""")
    assert main(["plan", "--data", str(tmp_path)]) == 0
    assert "pass flat: 3 slices" in capsys.readouterr().out
    assert sources.shared() == [(radio, info)]
    covered = 40_000_000
    for item in slices(PassPlan("flat", ((40, 44),)), sources.shared()):
        assert item.usable_hz == 1_900_000
        assert item.centre_hz - 950_000 <= covered
        covered = item.centre_hz + 950_000
    assert covered >= 44_000_000


def test_old_shared_description_uses_its_original_share(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sources.FOUND, "[]")
    info = Airspy(library=MiniLibrary()).describe()
    sources.share([(Radio("mini", "airspy", rate_hz=3_000_000), info)])
    saved = json.loads(os.environ[sources.FOUND])
    del saved[0][1]["widths_hz"]
    monkeypatch.setenv(sources.FOUND, json.dumps(saved))
    (item,) = slices(PassPlan("flat", ((40, 41),)), sources.shared())
    assert item.usable_hz == 2_400_000


def test_airspy_mini_fixed_channel_at_edge() -> None:
    info = Airspy(library=MiniLibrary()).describe()
    radio = Radio("mini", "airspy", rate_hz=3_000_000)
    # Mode S needs 700 kHz on each side, so the first tuning falls 50 kHz short.
    made = slices(PassPlan("air", ((1089.3, 1090.1),)), [(radio, info)])
    assert [(s.centre_hz, s.usable_hz) for s in made] == [
        (1_089_700_000, 1_900_000),
        (1_090_000_000, 1_900_000),
    ]


@pytest.mark.parametrize(
    ("library", "rate", "width"),
    [(MiniLibrary, 0, 4_800_000), (Library, 0, 8_000_000), (Library, 2_500_000, 2_000_000)],
)
def test_other_airspy_widths(library: type[Library], rate: int, width: int) -> None:
    info = Airspy(library=library()).describe()
    radio = Radio("test", "airspy", rate_hz=rate)
    (item,) = slices(PassPlan("flat", ((40, 41),)), [(radio, info)])
    assert item.usable_hz == width


def test_airspy_keeps_every_sample_after_settling(tmp_path: Path) -> None:
    library = Library()
    radio = Airspy(library=library)
    captured = radio.capture(100_000_000, RATE, 0.5, 14.0, tmp_path / "iq")
    numbers = np.fromfile(tmp_path / "iq", np.uint32)
    first = round(SETTLE_S * RATE)
    assert captured.samples == numbers.size == RATE // 2
    assert np.array_equal(numbers, np.arange(first, first + RATE // 2))
    assert captured.dropped == 0
    assert ("airspy_set_packing", 0) in library.calls
    assert ("airspy_set_freq", 100_000_000) in library.calls
    assert ("airspy_set_linearity_gain", 14) in library.calls
    assert ("airspy_set_rf_bias", 0) in library.calls  # power on the aerial socket stays off


def test_airspy_rejects_power_and_keeps_socket_off(tmp_path: Path) -> None:
    library = Library()
    with pytest.raises(SourceError, match="power"):
        Airspy(library=library, bias_t=True)
    assert not library.calls
    radio = Airspy(library=library, bias_t=False)
    try:
        radio.describe()
        assert ("airspy_set_rf_bias", 1) not in library.calls
        captured = radio.capture(100_000_000, RATE, 0.5, 14.0, tmp_path / "iq")
        assert captured.rf_chain == {"bias_t": False}
        assert ("airspy_set_rf_bias", 1) not in library.calls
        assert library.calls[-2:] == [
            ("airspy_start_rx", 0),
            ("airspy_stop_rx", 0),
        ]
    finally:
        radio.close()


def test_airspy_reports_what_the_driver_dropped(tmp_path: Path) -> None:
    captured = Airspy(library=Library(drop=1234)).capture(
        100_000_000, RATE, 0.5, 14.0, tmp_path / "iq"
    )
    assert captured.dropped == 1234
    assert captured.gaps == ((3 * BLOCK - round(SETTLE_S * RATE), 1234),)


def test_airspy_counts_a_whole_block_that_finds_no_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(Writer):
        """Has no room once, for the block of which only a part is still wanted."""

        refused = False

        def full(self) -> bool:
            refuse = not self.refused and RATE // 2 - self._given // 4 < BLOCK
            self.refused = self.refused or refuse
            return refuse

    monkeypatch.setattr("airsweeper.sources.airspy.Writer", Full)
    captured = Airspy(library=Library()).capture(100_000_000, RATE, 0.5, 14.0, tmp_path / "iq")
    numbers = np.fromfile(tmp_path / "iq", np.uint32)
    assert captured.dropped == numbers[-1] - numbers[0] + 1 - numbers.size == BLOCK
    assert captured.gaps[0][1] == BLOCK


def test_airspy_offers_its_best_rate_first() -> None:
    assert Airspy(library=Library()).describe().rates == (10_000_000, 2_500_000)


def test_airspy_never_starts_without_a_file_to_write(tmp_path: Path) -> None:
    library = Library()
    with pytest.raises(FileNotFoundError):
        Airspy(library=library).capture(100_000_000, RATE, 0.1, 14.0, tmp_path / "gone" / "iq")
    assert library.thread is None


def test_airspy_that_refuses_is_an_error(tmp_path: Path) -> None:
    radio = Airspy(library=Library(refuse="airspy_set_samplerate"))
    with pytest.raises(SourceError, match="AIRSPY_ERROR_MADE_UP"):
        radio.capture(100_000_000, RATE, 0.1, 14.0, tmp_path / "iq")
    with pytest.raises(SourceError, match="cannot open"):
        Airspy(library=Library(refuse="airspy_open"))


def test_capture_driver_airspy_tunes_before_receiving(tmp_path: Path) -> None:
    library = Library()
    path = tmp_path / "iq"
    Airspy(library=library).capture(100_000_000, RATE, 0.01, 14.0, path)
    assert library.calls.index(("airspy_set_freq", 100_000_000)) < library.calls.index(
        ("airspy_start_rx", 0)
    ), "Airspy started receiving before tuning"


def test_capture_driver_airspy_stall_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = Library(stall=True)
    ticks = iter((0.0, 10.0))
    monkeypatch.setattr(airspy, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(SourceError, match="no samples"):
        Airspy(library=library).capture(100_000_000, RATE, 0.01, 14.0, tmp_path / "iq")
    assert not library.running.is_set()


@pytest.mark.parametrize("serial", ["not-hex", "-1", "1" + "0" * 16])
def test_capture_driver_airspy_rejects_invalid_serial_before_open(serial: str) -> None:
    library = Library()
    with pytest.raises(SourceError, match="hexadecimal"):
        Airspy(serial, library=library)
    assert library.calls == []


@pytest.mark.parametrize(
    "setting", ["airspy_set_packing", "airspy_set_sample_type", "airspy_set_rf_bias"]
)
def test_capture_driver_airspy_closes_after_initial_setting_fails(setting: str) -> None:
    library = Library(refuse=setting)
    with pytest.raises(SourceError, match="AIRSPY_ERROR_MADE_UP"):
        Airspy(library=library)
    assert [call for call in library.calls if call[0] == "airspy_close"] == [("airspy_close", 1)]


@pytest.mark.parametrize(("gain", "expected"), [(-2.0, 0), (25.0, 21)])
def test_capture_driver_airspy_clamps_gain(tmp_path: Path, gain: float, expected: int) -> None:
    library = Library()
    Airspy(library=library).capture(100_000_000, RATE, 0.01, gain, tmp_path / "iq")
    assert ("airspy_set_linearity_gain", expected) in library.calls


PROGRAM = """#!/usr/bin/env python3
import sys, time
arguments = sys.argv[1:]
if "--list" in arguments:
    sys.stderr.write("Found 2 device(s):\\n  0:  Realtek, RTL2838UHIDIR, SN: 00000001\\n")
    sys.stderr.write("  1:  Realtek, RTL2838UHIDIR, SN: made-up-2\\n\\nNo supported devices.\\n")
    sys.exit(1)
open(WHERE, "w").write(" ".join(arguments))
if STUCK:
    time.sleep(30)
count = 2 * int(arguments[arguments.index("-n") + 1])
sys.stdout.buffer.write((bytes(range(250)) * (count // 250 + 1))[: count if GOOD else 0])
"""


def _program(
    folder: Path, monkeypatch: pytest.MonkeyPatch, good: bool = True, stuck: bool = False
) -> Path:
    arguments = folder / "arguments"
    text = (
        PROGRAM.replace("WHERE", repr(str(arguments)))
        .replace("GOOD", str(good))
        .replace("STUCK", str(stuck))
    )
    _install_program(folder, monkeypatch, text)
    return arguments


def _install_program(folder: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = folder / "rtl_sdr"
    path.write_text(text)
    monkeypatch.setattr(rtlsdr, "PROGRAM", [str(path)])
    monkeypatch.setattr(rtlsdr, "find_library", lambda _: "invented")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=":")


def test_rtlsdr_lists_radios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _program(tmp_path, monkeypatch)
    assert serials() == ["00000001", "made-up-2"]


def test_rtlsdr_keeps_every_sample_after_settling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = _program(tmp_path, monkeypatch)
    captured = RtlSdr("made-up-2").capture(433_000_000, 2_048_000, 0.2, 28.0, tmp_path / "iq")
    data = np.fromfile(tmp_path / "iq", np.uint8)
    first = 2 * round(SETTLE_S * 2_048_000)
    assert captured.samples == data.size // 2 == round(0.2 * 2_048_000)
    assert np.array_equal(data, (np.arange(first, first + data.size) % 250).astype(np.uint8))
    assert "-f 433000000 -s 2048000 -g 28.0" in arguments.read_text()
    assert "-d made-up-2" in arguments.read_text()


@pytest.mark.parametrize("mode", [1, 2])
def test_rtlsdr_direct_input_and_ppm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    from contextlib import closing

    from airsweeper.config import Radio
    from airsweeper.sources import open_source

    usage = "-D direct_sampling_mode" if mode == 1 else "-D enable direct sampling"
    args = ["-D", "1"] if mode == 1 else ["-D"]
    text = f"""#!/usr/bin/env python3
import sys
if '-h' in sys.argv:
    print('{usage}',file=sys.stderr)
    sys.exit(1)
if '--list' in sys.argv:
    sys.exit(1)
assert sys.argv[7:sys.argv.index('-n')] == {[*args, "-p", "-4"]!r}
print('Enabled direct sampling mode, input {mode}/{"I" if mode == 1 else "Q"}.',file=sys.stderr)
print('Tuner error set to -4 ppm.',file=sys.stderr)
sys.stdout.buffer.write(bytes(300000))
"""
    _install_program(tmp_path, monkeypatch, text)
    with closing(open_source(Radio("fixture", "rtlsdr", direct_sampling=mode, ppm=-4))) as source:
        capture = source.capture(10_000_000, 1_000_000, 0.1, 0, tmp_path / "iq")
        assert capture.rf_chain == {"direct_sampling": mode, "ppm": -4}
    if mode == 2:
        with pytest.raises(SourceError, match="does not advertise"):
            RtlSdr(direct_sampling=1)


def test_rtlsdr_that_hangs_is_given_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _program(tmp_path, monkeypatch, stuck=True)
    monkeypatch.setattr("airsweeper.sources.rtlsdr.PATIENCE_S", 0.5)
    began = time.monotonic()
    with pytest.raises(SourceError, match="no samples"):
        RtlSdr().capture(433_000_000, 2_048_000, 0.1, 28.0, tmp_path / "iq")
    assert time.monotonic() - began < 10


def test_rtlsdr_with_no_samples_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program(tmp_path, monkeypatch, good=False)
    with pytest.raises(SourceError, match="no samples"):
        RtlSdr().capture(433_000_000, 2_048_000, 0.1, 28.0, tmp_path / "iq")


def test_capture_driver_rtlsdr_keeps_complete_pairs_across_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OddChunks(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            return super().read(3 if size is None or size < 0 else min(size, 3))

    child = MagicMock()
    child.stdout = OddChunks(bytes(range(21)))
    child.__enter__.return_value = child
    child.poll.return_value = child.wait.return_value = 0
    monkeypatch.setattr(rtlsdr, "find_library", lambda _: "invented")
    monkeypatch.setattr(rtlsdr.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(rtlsdr.select, "select", lambda *args: ([child.stdout], [], []))

    # Five pairs settle the radio. Another five follow, with one unpaired byte at EOF.
    path = tmp_path / "iq"
    captured = RtlSdr().capture(433_000_000, 100, 0.1, 28.0, path)
    assert path.read_bytes() == bytes(range(10, 20))
    assert captured.samples == 5


INVENTED_INVENTORY = (
    b"\nFound 1 device(s):\n  0: Invented Vendor, Invented Device, SN: fixture-token\n"
)


@pytest.mark.parametrize(
    ("stderr", "hint"),
    [
        pytest.param(
            INVENTED_INVENTORY + b"unexpected error: No matching devices found. (not a match)\n",
            "",
            id="unknown",
        ),
        pytest.param(
            INVENTED_INVENTORY + b"No supported devices found.\n",
            ": no supported RTL-SDR device was found",
            id="no-devices",
        ),
        pytest.param(
            INVENTED_INVENTORY + b"No matching devices found.\n",
            ": the requested RTL-SDR device was not found",
            id="no-match",
        ),
        pytest.param(
            INVENTED_INVENTORY + b"usb_open error -3\nFailed to open rtlsdr device #0.\n",
            ": check USB permissions for the RTL-SDR device",
            id="permissions",
        ),
        pytest.param(
            INVENTED_INVENTORY + b"usb_claim_interface error -6\n",
            ": the RTL-SDR USB interface is busy; check for another program or a kernel driver",
            id="busy",
        ),
        pytest.param(
            b"not a diagnostic: "
            + b"No matching devices found.\n".ljust(4096 - len(INVENTED_INVENTORY), b".")
            + INVENTED_INVENTORY,
            "",
            id="cut-at-start",
        ),
        pytest.param(INVENTED_INVENTORY + b"No matching devices found.", "", id="no-final-newline"),
    ],
)
def test_capture_driver_rtlsdr_reports_safe_diagnostics_on_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: bytes, hint: str
) -> None:
    _install_program(
        tmp_path,
        monkeypatch,
        f"""#!/usr/bin/env python3
import sys
# More than a pipe can hold. The child must be able to report this before sending samples.
sys.stderr.buffer.write(b"." * (128 * 1024) + b"\\n" + {stderr!r})
sys.stdout.buffer.write(b"\\x00" * 100_008)
sys.exit(7)
""",
    )
    monkeypatch.setattr(rtlsdr, "PATIENCE_S", 2.0)
    path = tmp_path / "iq"
    with pytest.raises(SourceError) as caught:
        RtlSdr().capture(433_000_000, RATE, 0.01, 28.0, path)
    assert path.stat().st_size == 8  # Four complete pairs arrived before the child failed.
    message = str(caught.value)
    assert "fixture-token" not in message, "RTL-SDR status included raw child text"
    assert message == f"rtl_sdr exited with code 7{hint}"


@pytest.mark.parametrize("graceful", [True, False], ids=["terminates", "needs-kill"])
def test_capture_driver_rtlsdr_tries_term_before_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graceful: bool
) -> None:
    stopped = tmp_path / "stopped"
    _install_program(
        tmp_path,
        monkeypatch,
        f"""#!/usr/bin/env python3
import signal, sys, time
from pathlib import Path

def stop(*_):
    Path({str(stopped)!r}).write_text("SIGTERM")
    if {graceful!r}:
        sys.exit(0)

signal.signal(signal.SIGTERM, stop)
sys.stdout.buffer.write(b"\\x00" * 100_008)
sys.stdout.buffer.flush()
while True:
    time.sleep(1)
""",
    )
    exit_codes: list[int] = []
    monkeypatch.setattr(rtlsdr.diagnostics, "log", lambda _, *, code: exit_codes.append(code))
    captured = RtlSdr().capture(433_000_000, RATE, 0.000004, 28.0, tmp_path / "iq")
    assert captured.samples == 4
    assert stopped.exists(), "rtl_sdr did not receive SIGTERM"
    assert stopped.read_text() == "SIGTERM"
    assert exit_codes == [0 if graceful else -signal.SIGKILL]


RADIO = """#!/usr/bin/env python3
# A radio that samples by the clock and holds QUEUE_S of samples. When it cannot hand them over it loses the rest.
# Each sample holds its own number, in steps of 50.
import array, sys, time
arguments = sys.argv[1:]
rate = int(arguments[arguments.index("-s") + 1])
count = int(arguments[arguments.index("-n") + 1])
sent = at = 0
began = time.monotonic()
pauses = PAUSES
while sent < count:
    if pauses and sent >= pauses[0][0] * rate:
        time.sleep(pauses.pop(0)[1])
    made = int((time.monotonic() - began) * rate)
    at = max(at, made - int(QUEUE_S * rate))
    size = min(rate // 50, count - sent)
    if made - at < size:
        time.sleep(0.005)
        continue
    numbers = array.array("H", ((n // 50) % 65536 for n in range(at, at + size)))
    sys.stdout.buffer.write(numbers.tobytes())
    sys.stdout.buffer.flush()
    at += size
    sent += size
"""
SLOW = 250_000


def _radio(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    queue_s: float,
    pauses: list[tuple[float, float]],
) -> None:
    _install_program(
        folder, monkeypatch, RADIO.replace("QUEUE_S", str(queue_s)).replace("PAUSES", str(pauses))
    )


def _jumps(data: bytes) -> list[tuple[int, int]]:
    """Where samples are missing from a file, and how many, both to within 50."""
    steps = np.diff(np.frombuffer(data, "<u2").astype(np.int32)) % 65_536
    return [(int(at) + 1, 50 * int(steps[at] - 1)) for at in np.flatnonzero(steps > 1)]


def test_rtlsdr_reports_samples_that_never_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _radio(tmp_path, monkeypatch, queue_s=0.1, pauses=[(1.0, 0.5)])
    captured = RtlSdr().capture(433_000_000, SLOW, 3.0, 28.0, tmp_path / "iq")
    lost = sum(count for _, count in _jumps((tmp_path / "iq").read_bytes()))
    assert captured.samples == 3 * SLOW  # the file looks whole
    assert lost > 0.3 * SLOW
    assert captured.dropped is not None
    assert abs(captured.dropped - lost) < 0.05 * SLOW
    ((place, _),) = _jumps((tmp_path / "iq").read_bytes())
    assert any(abs(at - place) < 0.15 * SLOW for at, _ in captured.gaps)


@pytest.mark.parametrize(
    "pauses", [[(1.0, 0.5)], [(2.7, 0.9)]], ids=["in the middle", "before the last samples"]
)
def test_rtlsdr_samples_that_come_late_are_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pauses: list[tuple[float, float]]
) -> None:
    _radio(tmp_path, monkeypatch, queue_s=60.0, pauses=pauses)
    captured = RtlSdr().capture(433_000_000, SLOW, 3.0, 28.0, tmp_path / "iq")
    assert not _jumps((tmp_path / "iq").read_bytes())
    assert captured.dropped == 0


def test_rtlsdr_loses_nothing_while_the_disk_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _radio(tmp_path, monkeypatch, queue_s=0.5, pauses=[])
    os.mkfifo(tmp_path / "iq")
    kept = bytearray()

    def disk() -> None:
        with (tmp_path / "iq").open("rb") as pipe:
            kept.extend(pipe.read(SLOW))
            time.sleep(1.5)
            kept.extend(pipe.read())

    reader = threading.Thread(target=disk)
    reader.start()
    captured = RtlSdr().capture(433_000_000, SLOW, 3.0, 28.0, tmp_path / "iq")
    reader.join()
    assert len(kept) == 2 * 3 * SLOW
    assert not _jumps(bytes(kept))
    assert captured.dropped == 0
