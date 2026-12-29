"""Offline NR search on invented signals only."""

import json

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.nr_search import checked_blocks
from airsweeper.nr_sib import decode, fields
from airsweeper.synth.nr_broadcast import nr_broadcast


@pytest.mark.parametrize(
    ("starts", "damaged"),
    [
        ((812,), False),
        ((812,), True),
        ((230400,), False),
        ((153000,), False),
        ((812, 230400), False),
    ],
)
def test_search_ssb(tmp_path, capsys, starts, damaged):
    data = tmp_path / "invented.cf32"
    iq = np.zeros(307200, np.complex64)
    block = nr_broadcast(613, bad_crc=damaged)
    for start in starts:
        iq[start : start + block.size] = block
    iq *= np.exp(2j * np.pi * 150000 * np.arange(iq.size) / 7680000)
    iq.astype("<c8").tofile(data)
    code = main(
        [
            "listen",
            "station",
            "nr-search",
            "--rate-hz",
            "7680000",
            "--centre-hz",
            "1800000000",
            "--datatype",
            "cf32_le",
            str(data),
        ]
    )
    out = capsys.readouterr()
    if damaged:
        assert code == 1 and not out.out
    else:
        assert code == 0
        assert json.loads(out.out) == {
            "pci": 613,
            "frequency_hz": 1800150000,
            "common_scs_hz": 15000,
            "k_ssb": 0,
            "dmrs_type_a_position": 2,
            "coreset_zero": 0,
            "search_space_zero": 0,
            "sib1": "unsupported control region",
        }


@pytest.mark.parametrize("bad_neighbour", [False, True])
def test_cells_sharing_primary_sequence(bad_neighbour):
    # Both cells transmit in the same window, on the same raster frequency.
    # The weaker cell shares the primary sequence but has its own timing.
    iq = np.zeros(307200, np.complex64)
    strong = nr_broadcast(613)
    weak = nr_broadcast(616, bad_crc=bad_neighbour)
    iq[812 : 812 + strong.size] = strong
    iq[38400 : 38400 + weak.size] = 0.25 * weak
    cells = checked_blocks(iq, 7680000, 1800150000)
    expected = [613] if bad_neighbour else [613, 616]
    assert sorted(pci for _, pci, *_ in cells) == expected


def test_late_block_time_includes_window_offset():
    # A damaged earlier copy must not hide the last complete block. The
    # final window starts between millisecond boundaries in this recording.
    iq = np.zeros(309600, np.complex64)
    iq[812:3004] = nr_broadcast(613, bad_crc=True)
    block = nr_broadcast(613)
    iq[-block.size :] = block
    (result,) = checked_blocks(iq, 7680000, 1800150000)
    # The first symbol has a 36-sample prefix before conversion to 3.84 MS/s.
    assert result[2] == (iq.size - block.size + 36) // 2


def test_sib1_identity_group():
    # TS 38.331 SIB1, optional serving cell, one identity group, no RANAC.
    prefix = "01" + "00010000000" + "000000" + "0100000"
    network = "1" + "000000000001" + "1" + "000000010010"
    access = f"{678:024b}{12345678900:036b}1"
    # One band, one 15 kHz carrier of 106 resource blocks.
    carrier = "000000" + "000" + "10" + f"{2:010b}" + "0" * 31 + f"{105:09b}"
    bits = np.array(list(prefix + network + access + carrier), int)
    assert fields(bits) == {
        "plmn": "001012",
        "plmns": ["001012"],
        "tac": 678,
        "cell_id": 12345678900,
        "band": 3,
        "bandwidth_hz": 20000000,
    }
    assert fields(bits[:50]) is None
    bits[1] = 0
    assert fields(bits) is None


def test_ldpc_corrects_errors_and_checks_crc():
    # Invented bytes 0 through 100 with CRC16. Solve the first four BG2
    # parity equations together then substitute down the diagonal. The vector
    # is the circular buffer after puncturing and skipping fillers, before RV0.
    buffer = bytes.fromhex(
        "161718191a1b1c1d1e1f202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d"
        "3e3f404142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f606162636492"
        "60e415a8bda2dea2bd4054e065d3945a9202abe4f63e02dbc6a68eeba053b315a36e54a77239a79d"
        "c1f7e1ff290b8e747a75f924a6653b22649ae12f6fe26529e8f08d157f97fa96fd797412594488c6"
        "620b02372c6bbae1f981b4be250497fd8541e00cc1adf83ba185f51267b09fa5245a99dc195596e2"
        "2d6ff85308552215f7d53d7451706020c85d43ab2a028d172ce2d9b29d160891e356e9eb3d95ae88"
        "cc1b946fdcd2dafb258b7b5cc7fde22092402c870be10f5c72362dd6bfa04477dacf2885c52d8c37"
        "37d0f010b0537413f0905249c0cb626e367ce3facd7f9823cb24978c9260cadc45c741b779de73b0"
        "b581cfcd388cf884809c88b4c4c06d63939eed7e5eee7d4d5d9d8f819f896585d817796b34343f41"
        "43343c3c3c3c346c845efbc651e290701a0c505d5a676c614a4f444e53cde60631f61436686181ad"
        "5a5418120c5e68727c46408e4f9cacfc8c5ce0d0515fbffdf0b70815a13b185dbe5c0756cbb4054f"
        "7bc0844a22c14acd3eaa3cbc623b9db4122c96a60b11ba029250dd193cf6541c5246701d5dcece28"
        "f0f4c8f6fefedec69702772c211b3a78822e4330c71d19d32a3afab8020a5eee83f43313ff72c822"
        "7ebf3c859ea40cb73129b1361c8b352d8cf41bb93ef2d9"
    )
    code = np.unpackbits(np.frombuffer(buffer, np.uint8))
    bits = np.resize(code, 6720).reshape(2, -1).T.ravel()
    llr = 1.0 - 2.0 * bits
    llr[::83] *= -1
    payload = decode(llr)
    assert payload is not None
    assert np.packbits(payload).tobytes() == bytes(range(101))
    assert decode(np.zeros_like(llr)) is None
