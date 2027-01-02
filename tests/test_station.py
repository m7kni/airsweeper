"""The offline station command must never print unchecked measurements."""

import json
from pathlib import Path

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.listen_gsm_broadcast import read_gsm_broadcast
from airsweeper.synth import ofdm
from airsweeper.synth.base import IQ
from airsweeper.synth.gsm_broadcast import gsm_broadcast, gsm_si3, gsm_si_block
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
            {"frame_number": 103, "bsic": 37, "frame_hex": "9400649804"},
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


def _gsm_fields(iq: IQ):
    fields = read_gsm_broadcast(iq)
    if fields is None:
        return None
    assert fields.get("frame_hex") and fields["frame_hex"] == fields["frame_hex"].lower()
    return {k: v for k, v in fields.items() if k != "frame_hex"}


def test_gsm_public_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "public.cf32"
    argv = ["listen", "station", "gsm", "--public-fields", "--rate-hz", "13000000/12", str(path)]

    def read(iq: IQ, expected: int = 0):
        path.write_bytes(iq.astype("<c8").tobytes())
        assert main(argv) == expected
        out = capsys.readouterr().out
        if not out:
            return None
        fields = json.loads(out)
        assert fields.get("frame_hex") and fields["frame_hex"] == fields["frame_hex"].lower()
        fields.pop("frame_hex")
        return fields

    base = {
        "frame_number": 103,
        "bsic": 37,
        "mcc": "001",
        "mnc": "01",
        "lac": 0x1234,
        "cell_id": 17,
        "control_channel": {
            "mscr": False,
            "att": False,
            "bs_ag_blks_res": 0,
            "ccch_conf": 0,
            "cbq3": 0,
            "bs_pa_mfrms": 0,
            "t3212": 0,
        },
        "cell_options": {
            "dn_ind": False,
            "pwrc": False,
            "dtx": 0,
            "radio_link_timeout": 0,
        },
        "cell_selection": {
            "cell_resel_hyst": 0,
            "ms_txpwr_max_ccch": 0,
            "acs": False,
            "neci": False,
            "rxlev_acc_min": 0,
        },
        "rach_control": {
            "max_trans": 0,
            "tx_integer": 0,
            "cell_bar": False,
            "re": False,
            "acc_barred": 0,
        },
    }
    assert read(gsm_si3()) == base
    assert read(gsm_si3(frame=1531, bsic=14, lai=bytes.fromhex("00 31 20 43 21"))) == {
        **base,
        "frame_number": 1531,
        "bsic": 14,
        "mcc": "001",
        "mnc": "023",
        "lac": 0x4321,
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
    fields = json.loads(capsys.readouterr().out)
    assert fields.pop("frame_hex")
    assert fields == {
        "eid": ofdm.ENSEMBLE,
        "ensemble_label": ofdm.LABEL,
        "fic_blocks": 12,
    }
    for invalid in (block[:-8], block + b"!", bytes(len(block))):
        path.write_bytes(invalid)
        assert main(args) == 1
        assert not capsys.readouterr().out


@pytest.mark.parametrize("frame", [1, 11, 21, 31, 2048 * 1326 - 10])
def test_sch_timing_across_hyperframe(frame: int) -> None:
    iq = gsm_broadcast(frame)
    assert _gsm_fields(iq) == {"frame_number": frame, "bsic": 37}
    assert _gsm_fields(iq[:-1]) is None
    iq[170] *= -1
    assert _gsm_fields(iq) is None


def test_gsm_si1_si2_si4_and_full_si3_fields() -> None:
    # SI1 TC=0, bit map 0 cell channel description and RACH control.
    channel = bytearray(16)
    for arfcn in (1, 124):
        channel[15 - ((arfcn - 1) >> 3)] |= 1 << ((arfcn - 1) & 7)
    si1 = bytes((0x49, 6, 0x19)) + bytes(channel) + bytes((0x40, 0x12, 0x34, 0x2B))
    assert _gsm_fields(gsm_si_block(si1, frame=1)) == {
        "frame_number": 1,
        "bsic": 37,
        "cell_channel_arfcn": [1, 124],
        "rach_control": {
            "max_trans": 1,
            "tx_integer": 0,
            "cell_bar": False,
            "re": False,
            "acc_barred": 0x1234,
        },
    }
    # SI2 TC=1, neighbour bit map, NCC permitted and RACH control.
    neighbour = bytearray(16)
    for arfcn in (5, 20):
        neighbour[15 - ((arfcn - 1) >> 3)] |= 1 << ((arfcn - 1) & 7)
    si2 = bytes((0x49, 6, 0x1A)) + bytes(neighbour) + bytes((0x03, 0x44, 0x00, 0x01))
    assert _gsm_fields(gsm_si_block(si2, frame=52)) == {
        "frame_number": 52,
        "bsic": 37,
        "neighbour_arfcn": [5, 20],
        "ncc_permitted": 3,
        "rach_control": {
            "max_trans": 1,
            "tx_integer": 1,
            "cell_bar": False,
            "re": False,
            "acc_barred": 1,
        },
    }
    # SI4 TC=3, LAI, cell selection and RACH control.
    si4 = bytes((0x49, 6, 0x1C)) + b"\x00\xf1\x10\x12\x34" + bytes((0x22, 0xC5, 0, 0, 0))
    si4 += bytes((0x2B,)) * 10
    assert _gsm_fields(gsm_si_block(si4, frame=154)) == {
        "frame_number": 154,
        "bsic": 37,
        "mcc": "001",
        "mnc": "01",
        "lac": 0x1234,
        "cell_selection": {
            "cell_resel_hyst": 1,
            "ms_txpwr_max_ccch": 2,
            "acs": True,
            "neci": True,
            "rxlev_acc_min": 5,
        },
        "rach_control": {
            "max_trans": 0,
            "tx_integer": 0,
            "cell_bar": False,
            "re": False,
            "acc_barred": 0,
        },
    }
    # Remaining SI3 fields: control channel, cell options, selection and RACH.
    block = (
        bytes((0x49, 6, 0x1B))
        + (0x4321).to_bytes(2, "big")
        + b"\x00\xf1\x10\x12\x34"
        + bytes((0xD5, 0x6B, 0x18, 0x73, 0xB6, 0x8A, 0x8E, 0x5F, 0x6E))
        + bytes((0x2B,)) * 4
    )
    fields = _gsm_fields(gsm_si_block(block, frame=103))
    assert fields is not None
    assert fields["cell_id"] == 0x4321
    assert fields["control_channel"] == {
        "mscr": True,
        "att": True,
        "bs_ag_blks_res": 2,
        "ccch_conf": 5,
        "cbq3": 3,
        "bs_pa_mfrms": 3,
        "t3212": 24,
    }
    assert fields["cell_options"] == {
        "dn_ind": False,
        "pwrc": True,
        "dtx": 3,
        "radio_link_timeout": 3,
    }
    assert fields["cell_selection"] == {
        "cell_resel_hyst": 5,
        "ms_txpwr_max_ccch": 22,
        "acs": True,
        "neci": False,
        "rxlev_acc_min": 10,
    }
    assert fields["rach_control"] == {
        "max_trans": 2,
        "tx_integer": 3,
        "cell_bar": True,
        "re": False,
        "acc_barred": 0x5F6E,
    }
