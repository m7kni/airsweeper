"""The offline station command must never print unchecked measurements."""

import json
from pathlib import Path

import pytest

from airsweeper.cli import main
from airsweeper.listen_gsm_broadcast import read_gsm_broadcast
from airsweeper.synth.base import IQ
from airsweeper.synth.gsm_broadcast import gsm_broadcast
from airsweeper.synth.lte_broadcast import lte_broadcast
from airsweeper.synth.nr_broadcast import nr_broadcast


@pytest.mark.parametrize(
    ("mode", "rate"), [("gsm", "13000000/12"), ("lte", "1920000"), ("nr", "7680000")]
)
def test_empty_station_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str, rate: str
) -> None:
    path = tmp_path / "empty.cf32"
    path.touch()
    assert main(["listen", "station", mode, "--rate-hz", rate, str(path)]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "samples" in output.err


@pytest.mark.parametrize(
    ("mode", "rate", "good", "bad", "expected"),
    [
        (
            "gsm",
            "13000000/12",
            gsm_broadcast(103),
            gsm_broadcast(103, bad_check=True),
            {"frame_number": 103},
        ),
        (
            "lte",
            "1920000",
            lte_broadcast(503, 2),
            lte_broadcast(503, 2, bad_crc=True),
            {"pci": 503},
        ),
        ("nr", "7680000", nr_broadcast(719), nr_broadcast(719, bad_crc=True), {"pci": 719}),
    ],
)
def test_checked_station_block(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    rate: str,
    good: IQ,
    bad: IQ,
    expected: dict[str, int],
) -> None:
    path = tmp_path / "block.cf32"
    argv = ["listen", "station", mode, "--rate-hz", rate, str(path)]
    assert main(argv) == 1  # missing file
    assert not capsys.readouterr().out
    block = good.astype("<c8").tobytes()
    path.write_bytes(block)
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == expected
    with pytest.raises(SystemExit) as error:
        main(["listen", "station", mode, "--rate-hz", "1000000", str(path)])
    assert error.value.code == 2
    assert not capsys.readouterr().out
    for invalid in (block[:-8], block + b"\x00", bad.astype("<c8").tobytes(), bytes(len(block))):
        path.write_bytes(invalid)
        assert main(argv) == 1
        assert not capsys.readouterr().out


@pytest.mark.parametrize("frame", [1, 11, 21, 31, 2048 * 1326 - 10])
def test_sch_timing_across_hyperframe(frame: int) -> None:
    iq = gsm_broadcast(frame)
    assert read_gsm_broadcast(iq) == {"frame_number": frame}
    assert read_gsm_broadcast(iq[:-1]) is None
    iq[170] *= -1
    assert read_gsm_broadcast(iq) is None
