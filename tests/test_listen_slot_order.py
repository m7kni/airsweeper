"""DMR call order from invented decoder output and silent files."""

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
