"""Search invented recordings through the saved-tuning and harvest readers."""

import json

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.harvest.mobile import search
from airsweeper.harvest.stream import Tuning
from airsweeper.sigmf import Meta
from tests.mobile_broadcast import nr_recording, wide_lte


@pytest.mark.parametrize("tdd", [False, True], ids=["fdd", "tdd"])
def test_mobile_broadcast_lte(tdd):
    centre, rate = 1840000000, 10000000
    iq = wide_lte(tdd=tdd)
    meta = Meta("example", "cf32_le", rate, centre, len(iq), "", "example.cf32")
    hint = Tuning(centre + 600000, 1920000)
    cells = search(iq, meta, hint, "metadata-lte")
    assert cells and cells[0].get("plmns") == ["00101"], "expected checked wideband LTE SIB1"
    assert cells == [
        {
            "pci": 37,
            "ports": 1,
            "bandwidth_hz": 5000000,
            "frequency_hz": centre + 600000,
            "plmn": "00101",
            "plmns": ["00101"],
            "tac": 7,
            "cell_id": 22,
            "band": 3,
            "sfn": 144,
            "phich": 2,
        }
    ]
    assert not search(iq, meta, Tuning(centre - 1000000, 200000), "metadata-lte")
    assert search(iq, meta, Tuning(hint.centre, 200000), "metadata-lte") == cells


@pytest.mark.parametrize("entry", ["station", "harvest"])
@pytest.mark.parametrize(
    ("wide", "bad_crc", "interleaved"),
    [
        pytest.param(False, False, False, id="case_a"),
        pytest.param(True, False, False, id="upper_ssb"),
        pytest.param(True, True, False, id="upper_ssb_bad_crc"),
        pytest.param(False, False, True, id="interleaved_vrb"),
    ],
)
def test_mobile_broadcast_nr(tmp_path, capsys, entry, wide, bad_crc, interleaved):
    iq, rate, centre = nr_recording(wide, bad_crc=bad_crc, interleaved=interleaved)
    path = tmp_path / "invented.cf32"
    args = [
        "listen",
        "station",
        "nr-search",
        "--rate-hz",
        str(rate),
        "--centre-hz",
        str(centre),
        "--datatype",
        "cf32_le",
        str(path),
    ]
    meta = Meta("example", "cf32_le", rate, centre, len(iq), "", path.name)

    def read(samples, *, found):
        if entry == "harvest":
            return search(samples, meta, Tuning(centre, 200000), "metadata-nr")
        samples.astype("<c8").tofile(path)
        assert main(args) == (0 if found else 1), "expected checked NR PBCH only on the fixture"
        return [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    cells = read(iq, found=True)
    assert cells, "expected checked NR PBCH only on the fixture"
    (cell,) = cells
    assert cell["frequency_hz"] == centre
    assert cell["common_scs_hz"] == (30000 if wide else 15000)
    if bad_crc:
        assert "cell_id" not in cell and cell["sib1"] == "no checked SIB1"
    else:
        assert cell.get("plmns") == ["00102"], "expected checked NR SIB1 from a standard QPSK grant"
        assert (cell["tac"], cell["cell_id"]) == (9, 31)
    rng = np.random.default_rng(49)
    noise = (rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)).astype("<c8")
    assert not read(noise, found=False)


def test_nr_mixed_scs_table_13_2_decodes_sib1(monkeypatch):
    from airsweeper import nr_sib
    from tests.mobile_broadcast import nr_mixed_table_13_2

    iq, rate, centre = nr_mixed_table_13_2()
    mib = {
        "coreset_zero": 0,
        "search_space_zero": 0,
        "k_ssb": 0,
        "common_scs_hz": 30000,
        "dmrs_type_a_position": 2,
    }
    assert nr_sib.sib1(iq, rate, centre, 0, 613, 568, (mib, 0, 0), 0, 15000) == {
        "plmn": "00102",
        "plmns": ["00102"],
        "tac": 9,
        "cell_id": 31,
    }


@pytest.mark.parametrize(
    ("ssb_scs", "common_scs", "index", "blocks", "offset", "duration"),
    [
        (15000, 30000, 0, 24, 5, 2),  # Table 13-2 row 0
        (15000, 30000, 8, 48, 18, 1),  # Table 13-2 row 8
        (30000, 15000, 0, 48, 2, 1),  # Table 13-3 row 0
        (30000, 15000, 6, 96, 28, 1),  # Table 13-3 row 6
    ],
)
def test_nr_mixed_scs_tables_accept_layouts(
    monkeypatch, ssb_scs, common_scs, index, blocks, offset, duration
):
    from airsweeper import nr_sib

    calls = []

    def slot_grid(iq, rate, centre, pos, spacing, low, width):
        calls.append((spacing, low, width))
        return np.zeros((14, width), np.complex64)

    monkeypatch.setattr(nr_sib, "_slot_grid", slot_grid)
    rate = 512 * common_scs
    iq = np.zeros(rate // (1000 * (common_scs // 15000)), np.complex64)
    mib = {
        "coreset_zero": index,
        "search_space_zero": 0,
        "k_ssb": 0,
        "common_scs_hz": common_scs,
        "dmrs_type_a_position": 2,
    }
    ssb_ratio = ssb_scs // 15000
    ssb_ticks = (2 * 274 + 18 + 2 * ssb_ratio * (1 + 2 // (7 * ssb_ratio))) * common_scs / ssb_scs
    t = round(ssb_ticks * ssb_scs / common_scs)
    result = nr_sib.sib1(iq, rate, 0, 0, 613, t, (mib, 0, 0), 0, ssb_scs)
    assert result == {"sib1": "no checked SIB1"}
    assert calls
    spacing, low, width = calls[0]
    assert spacing == common_scs
    assert width == blocks * 12
    assert low == -120 * ssb_scs - offset * 12 * common_scs


def test_nr_mixed_scs_table_13_3_decodes_48_rb_sib1():
    from airsweeper import nr_sib
    from tests.mobile_broadcast import nr_mixed_table_13_3

    iq, rate, centre = nr_mixed_table_13_3()
    assert rate == 10_000_000
    mib = {
        "coreset_zero": 0,
        "search_space_zero": 0,
        "k_ssb": 0,
        "common_scs_hz": 15000,
        "dmrs_type_a_position": 2,
    }
    assert nr_sib.sib1(iq, rate, centre, 0, 613, 570, (mib, 0, 0), 0, 30000) == {
        "plmn": "00102",
        "plmns": ["00102"],
        "tac": 9,
        "cell_id": 31,
    }
