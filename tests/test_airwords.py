"""Count complete ACARS blocks and AVLC frames on invented channels only."""

import numpy as np
import pytest

from airsweeper import listen_acars, listen_vdlreader
from airsweeper.synth import acars, vdlreader

_LINK = bytes.fromhex("aaaaaaaa cccccccd 00")


def _check(reader, iq, rate, mode, expected):
    assert mode in reader.COUNTED_MODES
    rows, counts = reader.read_counted(iq, rate, mode)
    assert counts == expected
    assert rows == list(reader.read(iq, rate, mode))
    return rows


def test_airwords_acars():
    # The pre-key is in the overlap. Bad parity has an independently valid BCS.
    good = acars.burst(None)
    iq = np.concatenate(
        [
            np.zeros(4 * 48000 - 6000, np.complex64),
            good,
            acars.burst("TEST", bad_parity=True),
            acars.burst("TEST", bad_crc=True),
            acars.burst("TEST", bid="?"),  # passes both checks but not field validation
            good,
        ]
    )
    first, repeat = _check(listen_acars, iq, 48000, "acars", (3, 2))
    assert first[0] < 4 < repeat[0]
    assert first[2] == repeat[2] and first[2]["label"] == "H1"
    for cut in (good[:-3000], np.zeros_like(good)):
        assert _check(listen_acars, cut, 48000, "acars", (0, 0)) == []


def test_airwords_vdl2():
    rate = vdlreader.RATE
    # Two frames sharing a flag in a corrected burst. A malformed address
    # passes its FCS but cannot supply an event. Repeated frames count again.
    good = vdlreader.burst(_LINK, _LINK + b"\xff" * 20, errors=1)
    iq = np.concatenate(
        [
            np.zeros(2 * rate - 220, np.complex64),
            good,
            vdlreader.burst(bytes(9)),
            vdlreader.burst(_LINK, bad_fcs=True),
            good,
        ]
    )
    rows = _check(listen_vdlreader, iq, rate, "vdl2", (5, 1))
    assert [row[2]["information_octets"] for row in rows] == [0, 20, 0, 20]
    for cut in (good[:400], np.zeros_like(good), vdlreader.burst(_LINK, errors=4)):
        assert _check(listen_vdlreader, cut, rate, "vdl2", (0, 0)) == []


@pytest.mark.parametrize("mode", ["acars", "vdl2"])
def test_airwords_rejected_only(mode):
    if mode == "acars":
        reader, rate, damaged = listen_acars, 48000, acars.burst("TEST", bad_crc=True)
    else:
        reader, rate = listen_vdlreader, vdlreader.RATE
        damaged = vdlreader.burst(_LINK, bad_fcs=True)
    assert _check(reader, damaged, rate, mode, (0, 1)) == []
    with pytest.raises(ValueError, match="expected one"):
        reader.read_counted(damaged, 1000, mode)
