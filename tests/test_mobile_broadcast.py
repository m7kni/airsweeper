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
