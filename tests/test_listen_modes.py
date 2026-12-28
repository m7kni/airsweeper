"""Invented 1090 MHz channels only, from pulses to private reader metadata."""

import numpy as np
import pytest

from airsweeper import listen_metadata, listen_modes
from airsweeper.synth import listen_modes as tx
from airsweeper.synth import modes

RATE = 4_000_000


@pytest.mark.parametrize("df", [17, 18])
def test_flight(df):
    rows = list(listen_modes.read(tx.flight(df), RATE, "ads-b"))
    assert [delay for delay, _, _ in rows] == pytest.approx(
        [0.0001 + i / 1000 for i in range(5)], abs=5e-7
    )
    assert all(check == "CRC-24" and data["df"] == df for _, check, data in rows)
    name, velocity, status, single, pair = [data for _, _, data in rows]
    assert name["callsign"] == modes.CALL_SIGN
    assert velocity["speed_kmh"] == pytest.approx(92.6)
    assert velocity["course_deg"] == pytest.approx(143.13, abs=0.01)
    assert velocity["vertical_rate_fpm"] == -128
    assert status["squawk"] == "0004"
    assert "latitude" not in single
    assert pair["latitude"] == pytest.approx(-360 / 8)
    assert pair["longitude"] == pytest.approx(-3 * 360 / 8)
    normal = listen_metadata.normalise({"decoded": pair}, "ads-b", "positions")
    assert normal["altitude_m"] == pytest.approx(3048)
    assert normal["parties"] == [
        {"role": "sender", "scheme": "icao24", "value": f"{modes.AIRCRAFT[0]:06X}"}
    ]


def test_no_fix_from_corruption_or_different_sources():
    iq = tx.traffic(
        tx.squitter(tx.position(0)),
        tx.squitter(tx.position(1), damaged=True),
        tx.squitter(tx.position(1), address=modes.AIRCRAFT[1]),
        tx.squitter(tx.position(1), df=18, control=1),
        tx.squitter(tx.position(1), df=18, control=2),
    )
    first, second, other = [row for _, _, row in listen_modes.read(iq, RATE, "mode-s")]
    assert first["icao"] != second["icao"]
    assert "icao" not in other and "parties" not in other
    assert all("latitude" not in row for row in (first, second, other))


def test_pair_across_chunk_edge():
    frames = tx.traffic(*(tx.squitter(tx.position(i, north=True)) for i in (1, 0)))
    iq = np.pad(frames, (RATE // 50 - 600, 0))
    first, second = list(listen_modes.read(iq, RATE, "mode-s"))
    assert "latitude" not in first[2]
    assert second[2]["latitude"] == pytest.approx(360 / 8)


def test_address_parity_needs_prior_proof():
    iq = tx.replies()
    assert not list(listen_modes.read(iq, RATE, "ads-b"))
    call, reply = list(listen_modes.read(iq, RATE, "mode-s"))
    assert call[2]["df"] == 11
    assert reply[1] == "CRC-24/AP"
    assert reply[2]["squawk"] == "1234"
    assert reply[2]["icao"] == call[2]["icao"] == f"{modes.AIRCRAFT[0]:06X}"
