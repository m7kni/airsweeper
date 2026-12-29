"""Synthetic digital selective calls only, including the private store boundary."""

import json
from functools import reduce
from operator import xor

import numpy as np
import pytest

from airsweeper import listen_store
from airsweeper.synth import dsc
from airsweeper.synth.dsc_calls import RATE, alert, alert_minutes, burst, routine


@pytest.mark.parametrize("mode", ["dsc-vhf", "dsc-mf"])
def test_private_fix(tmp_path, mode):
    from airsweeper import listen_dsc

    message = alert()
    iq = burst(message, mf=mode == "dsc-mf")
    ((delay, check, fields),) = listen_dsc.read(iq, RATE, mode)
    assert delay == pytest.approx(2.1 if mode == "dsc-mf" else 0.1 + 20 / 1200, abs=0.012)
    assert check and fields["position_format"] == mode
    assert fields["distress_nature"] == 101 and fields["position_utc"] == "1234"
    assert bytes.fromhex(fields["frame_hex"]) == bytes([*message, reduce(xor, message)])
    row = {
        "mode": mode,
        "format": mode,
        "frequency_hz": 2_187_500 if mode == "dsc-mf" else 156_525_000,
        "utc": "2000-01-01T00:00:00+00:00",
        "sample_offset": round(delay * RATE),
        "passed": True,
        "check": check,
        "decoded": fields,
        "latitude": fields["latitude"],
        "longitude": fields["longitude"],
    }
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        for _ in range(2):
            listen_store.write(db, run, tmp_path, [("positions", row)], {"path": "invented"})
        ((passed, stored),) = db.execute("SELECT passed,fields FROM messages")
        assert passed and json.loads(stored)["parties"] == [
            {"role": "sender", "scheme": "mmsi", "value": str(dsc.STATIONS[0])}
        ]
        ((fmt, lat, lon),) = db.execute("SELECT format,latitude,longitude FROM positions")
        south, west = alert_minutes()
        assert (fmt, lat, lon) == (mode, -south / 60, -west / 60)


@pytest.mark.parametrize("mf", [False, True])
def test_distinct_decisions(mf):
    from airsweeper import listen_dsc

    mode = "dsc-mf" if mf else "dsc-vhf"
    data = routine(mf=mf)
    good = burst(data, mf=mf, damaged_copies=1)
    bad = burst(data, mf=mf, bad_check=True)
    lost = burst(data, mf=mf, damaged_copies=2)
    assert listen_dsc.read_counted(bad, RATE, mode) == ([], (0, 1))
    assert listen_dsc.read_counted(lost, RATE, mode) == ([], (0, 1))
    iq = np.concatenate([good, bad, good, lost])
    rows, counts = listen_dsc.read_counted(iq, RATE, mode)
    assert counts == (2, 2)
    (t, _, fields), (u, _, again) = rows
    assert u - t == pytest.approx((len(good) + len(bad)) / RATE, abs=0.012)
    assert fields == again and fields["telecommands"] == [100, 126]
    assert fields["parties"] == [
        {"role": role, "scheme": "mmsi", "value": str(station)}
        for role, station in zip(("sender", "receiver"), dsc.STATIONS[:2], strict=True)
    ]
    expected = {"frequency_hz": 2_500_000} if mf else {"channel": 12}
    assert fields["working_rx"] == expected and "working_tx" not in fields
    assert listen_dsc.read_counted(iq, RATE, mode, owned=(len(good), len(good) + len(bad))) == (
        [],
        (0, 1),
    )


def test_uncounted_fallback(monkeypatch):
    from airsweeper import listen_dsc, listen_fields

    # Older readers can return checked calls but cannot report rejected calls.
    monkeypatch.delattr(listen_dsc, "COUNTED_MODES")
    iq = np.concatenate([burst(routine()), burst(routine(), bad_check=True)])
    events, counts = listen_fields.packets_with_checks(iq, RATE, "dsc-vhf")
    ((_, check, fields),) = events
    assert check and fields["variant"] == "individual"
    assert counts is None


def test_overlap_and_broadcast():
    from airsweeper import listen_dsc

    broadcast = [116, 108, *dsc.identity(dsc.STATIONS[0]), 100, 126, 90, 0, 12, 126, 126, 126, 127]
    # One call straddles a window edge, another is complete in both windows.
    iq = np.pad(
        np.concatenate([burst(broadcast), burst(broadcast, bad_check=True)]),
        (round(15.7 * RATE), 0),
    )
    rows, counts = listen_dsc.read_counted(iq, RATE, "dsc-vhf")
    assert counts == (1, 1)
    ((_, _, fields),) = rows
    assert fields["variant"] == "all ships" and fields["category"] == "safety"
    assert [p["role"] for p in fields["parties"]] == ["sender"]


def test_no_fabricated_fix_or_party():
    from airsweeper import listen_dsc

    unknown = alert()
    unknown[7:12] = [99] * 5
    bad_sender = routine()
    bad_sender[11] += 1
    iq = np.concatenate([burst(unknown), burst(alert(minutes=60)), burst(bad_sender)])
    rows, counts = listen_dsc.read_counted(iq, RATE, "dsc-vhf")
    assert counts == (3, 0)  # valid checks, even for a discarded malformed identity
    assert len(rows) == 2
    for _, _, item in rows:
        assert not {"position_format", "latitude", "longitude"}.intersection(item)


@pytest.mark.parametrize("mode", ["dsc-vhf", "dsc-mf"])
def test_incomplete_and_noise(mode):
    from airsweeper import listen_dsc

    iq = burst(routine(), mf=mode == "dsc-mf")
    for cut in (
        iq[:0],
        iq[: len(iq) // 2],
        np.zeros_like(iq),
        np.random.default_rng(32).permutation(iq),
    ):
        assert listen_dsc.read_counted(cut, RATE, mode) == ([], (0, 0))
    with pytest.raises(ValueError):
        listen_dsc.read_counted(iq, RATE, "other")


@pytest.mark.parametrize(
    "make,rate,mode,seconds",
    [(dsc.dsc_vhf, 48000, "dsc-vhf", 1.5), (dsc.dsc_mf, 12000, "dsc-mf", 10)],
)
def test_existing_sweep_fixture(make, rate, mode, seconds):
    from airsweeper import listen_dsc

    rows = list(listen_dsc.read(make(np.random.default_rng(21), seconds), rate, mode))
    assert rows and all(item["category"] in ("routine", "safety") for _, _, item in rows)
