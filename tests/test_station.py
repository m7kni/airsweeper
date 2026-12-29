"""The offline station command must never print unchecked measurements."""

import json
from pathlib import Path

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.listen_gsm_broadcast import read_gsm_broadcast
from airsweeper.synth import ofdm
from airsweeper.synth.base import IQ
from airsweeper.synth.gsm_broadcast import gsm_broadcast, gsm_si3
from airsweeper.synth.lte_broadcast import lte_broadcast, lte_sib1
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


def test_gsm_public_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "public.cf32"
    argv = ["listen", "station", "gsm", "--public-fields", "--rate-hz", "13000000/12", str(path)]

    def read(iq: IQ, expected: int = 0):
        path.write_bytes(iq.astype("<c8").tobytes())
        assert main(argv) == expected
        out = capsys.readouterr().out
        return json.loads(out) if out else None

    assert read(gsm_si3()) == {
        "frame_number": 103,
        "bsic": 37,
        "mcc": "001",
        "mnc": "01",
        "lac": 0x1234,
        "cell_id": 17,
    }
    assert read(gsm_si3(frame=1531, bsic=14, lai=bytes.fromhex("00 31 20 43 21"))) == {
        "frame_number": 1531,
        "bsic": 14,
        "mcc": "001",
        "mnc": "023",
        "lac": 0x4321,
        "cell_id": 17,
    }
    for iq in (gsm_si3(bad_bcch=True), gsm_si3(message_type=0x1C), gsm_si3(lai=bytes(5))):
        assert read(iq) == {"frame_number": 103, "bsic": 37}
    assert read(gsm_si3(frame=1)) == {"frame_number": 1, "bsic": 37}
    assert read(gsm_si3(bad_sch=True), 1) is None
    assert read(gsm_si3()[:-1], 1) is None


def test_lte_public_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "public.cf32"
    argv = ["listen", "station", "lte", "--public-fields", "--rate-hz", "1920000", str(path)]
    for index, width in enumerate((1400000, 3000000, 5000000, 10000000, 15000000, 20000000)):
        path.write_bytes(lte_broadcast(131, index).astype("<c8").tobytes())
        assert main(argv) == 0
        assert json.loads(capsys.readouterr().out) == {"pci": 131, "bandwidth_hz": width}
    path.write_bytes(lte_broadcast(131, 2, bad_crc=True).astype("<c8").tobytes())
    assert main(argv) == 1
    assert not capsys.readouterr().out


def test_lte_station_sib1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "lte.cf32"
    args = ["listen", "station", "lte", "--rate-hz", "1920000", str(path)]
    iq = lte_sib1(277, "00102", 42, 17)
    path.write_bytes(iq.astype("<c8").tobytes())
    assert main(args) == 1  # The default still takes exactly one millisecond.
    assert not capsys.readouterr().out
    args.append("--public-fields")
    assert main(args) == 0
    basic = {"pci": 277, "bandwidth_hz": 1_400_000}
    assert json.loads(capsys.readouterr().out) == {
        **basic,
        "plmn": "00102",
        "tac": 42,
        "cell_id": 17,
    }
    for samples in (iq[:1921], iq[:-1], lte_sib1(277, "00102", 42, 17, bad_crc=True)):
        path.write_bytes(samples.astype("<c8").tobytes())
        assert main(args) == 0
        assert json.loads(capsys.readouterr().out) == basic
    iq[:1920] = lte_broadcast(277, 1, sfn=144)  # Unsupported width for this schedule.
    path.write_bytes(iq.astype("<c8").tobytes())
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"pci": 277, "bandwidth_hz": 3_000_000}
    iq[:1920] = lte_broadcast(277, 0, sfn=144, bad_crc=True)
    path.write_bytes(iq.astype("<c8").tobytes())
    assert main(args) == 1
    assert not capsys.readouterr().out


def test_lte_station_public_sample_bounds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lte.cf32"
    args = ["listen", "station", "lte", "--public-fields", "--rate-hz", "1920000", str(path)]
    block = lte_sib1(277, "00102", 42, 17).astype("<c8").tobytes()
    for invalid in (block[: 1919 * 8], block[:-1], block + b"!", block + bytes(8)):
        path.write_bytes(invalid)
        assert main(args) == 1
        result = capsys.readouterr()
        assert not result.out
        assert "samples" in result.err


def test_checked_dab_block(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "mode-i.cf32"
    args = ["listen", "station", "dab", "--rate-hz", "2048000", str(path)]
    samples = ofdm.dab(np.random.default_rng(7), 0.2)
    block = samples[:209471].astype("<c8").tobytes()
    path.write_bytes(block)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "eid": ofdm.ENSEMBLE,
        "ensemble_label": ofdm.LABEL,
    }
    for invalid in (block[:-8], block + b"!", bytes(len(block))):
        path.write_bytes(invalid)
        assert main(args) == 1
        assert not capsys.readouterr().out


@pytest.mark.parametrize("frame", [1, 11, 21, 31, 2048 * 1326 - 10])
def test_sch_timing_across_hyperframe(frame: int) -> None:
    iq = gsm_broadcast(frame)
    assert read_gsm_broadcast(iq) == {"frame_number": frame}
    assert read_gsm_broadcast(iq[:-1]) is None
    iq[170] *= -1
    assert read_gsm_broadcast(iq) is None
