"""DMR call order from invented decoder output and silent files."""

import os
import wave

from airsweeper.listen.decoder import Dsd
from airsweeper.listen.sync import Transmission


def test_dsd_alternating_slots_for_one_pair(tmp_path):
    slots = [1, 2, 1]
    (tmp_path / "calls").mkdir()
    for n in range(len(slots)):
        with wave.open(str(tmp_path / f"calls/{n}_TGT_1_SRC_2.wav"), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(16000))
    (tmp_path / "diagnostics").write_text("".join(f"SLOT {s} TGT=1 SRC=2\n" for s in slots))
    (tmp_path / "events").write_text("".join(f"TGT: 1; SRC: 2; Slot {s};\n" for s in slots))
    calls, _ = Dsd().read(tmp_path, Transmission(0, 8 * 48000, 0, "dmr"))
    assert [call.slot for call in calls] == slots


def test_dsd_repeated_headers_are_not_new_calls(tmp_path):
    (tmp_path / "calls").mkdir()
    for n, source in enumerate((2, 3, 2, 2)):
        path = tmp_path / f"calls/{n}_TGT_1_SRC_{source}.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(16000))
        os.utime(path, (n, n))
    # Another pair on slot 1 does not interrupt the repeated slot 2 header.
    (tmp_path / "diagnostics").write_text(
        "SLOT 2 TGT=1 SRC=2\nSLOT 1 TGT=1 SRC=3\nSLOT 2 TGT=1 SRC=2\n"
        "SLOT 1 TGT=1 SRC=2\nSLOT 1 TGT=1 SRC=2\nSLOT 2 TGT=1 SRC=2\n"
    )
    (tmp_path / "events").write_text("")
    calls, _ = Dsd().read(tmp_path, Transmission(0, 8 * 48000, 0, "dmr"))
    assert [(call.source, call.slot, call.headers, call.sample) for call in calls] == [
        ("2", 2, 5, 0),
        ("3", 1, 1, 0),
        ("2", 1, 5, 48000),
        ("2", 2, 5, 48000),
    ]
