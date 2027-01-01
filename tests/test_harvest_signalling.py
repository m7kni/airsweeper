"""Exercise the public harvest entry point and its durable observation records."""

import json
import sqlite3
from contextlib import closing
from functools import partial

import numpy as np
import pytest
from scipy import fft
from scipy.signal import resample_poly

from airsweeper import dvbt
from airsweeper.channel import Channel
from airsweeper.cli import main
from airsweeper.harvest.signalling import measure
from airsweeper.model import Candidate, Span
from airsweeper.synth import ofdm
from airsweeper.synth.base import IQ, Bits, Generator, bits_of, crc
from airsweeper.synth.gen2 import query
from airsweeper.synth.keying import train
from airsweeper.synth.ofdm import ELEMENT_HZ, dvb_t
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 600_000_000


@pytest.mark.parametrize("reader", ["dvbt-tps", "gen2-query", "carrier-keying"])
def test_signalling_only(tmp_path, reader):
    if reader == "dvbt-tps":
        rate, width = 10_000_000, 8_000_000
        x = resample_poly(dvb_t(np.random.default_rng(2), 0.26, 32, True), 35, 32)
    elif reader == "gen2-query":
        rate, width = 2_000_000, 400_000
        x = np.tile(query(12.5, "DSB"), 100)
    else:
        rate, width = 100_000, 10_000
        x = np.pad(train(0.01, rate), rate // 10, mode="edge")
    write_scene(tmp_path, "example", np.asarray(x, dtype=np.complex64), CENTRE, rate)
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--retain",
        "--channel",
        f"{CENTRE}:{width}:{reader}",
    ]
    if reader == "dvbt-tps":
        args += ["--channel", f"{CENTRE}:{width}:observe"]
    assert main([*args, str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        fields = db.execute("select fields from observations").fetchall()
        assert len(fields) == 1
        result = json.loads(fields[0][0])
        assert result["decoder"] == reader
        if reader == "dvbt-tps":
            assert result["metadata_only"]
            assert result["facts"]["code_rate"] == "2/3"
        elif reader == "gen2-query":
            assert result["facts"]["queries"] > 0
        else:
            assert result["facts"]["slow"]["morse"] >= 1
        assert result["measurements"][0]["name"] == "sample_rate"
        # A signalling-only reader keeps no cut; the independently requested
        # observer on the same passband keeps its own interval.
        assert db.execute("select count(*) from intervals").fetchone() == (1,)
        for table in ("calls", "messages"):
            assert db.execute(f"select count(*) from {table}").fetchone() == (0,)


def test_dvbt_tps_reads_cell_id(tmp_path, monkeypatch):
    cell_id = 0x1234
    tps_block = ofdm._tps_block

    def block_with_cell(frame: int, guard: int, is_8k: bool) -> Bits:
        block = tps_block(frame, guard, is_8k)
        # ETSI EN 300 744 §4.6.2: length 31 includes one cell-ID byte per frame.
        block[17:23] = bits_of(31, 6)
        block[40:48] = bits_of((cell_id if frame % 2 else cell_id >> 8) & 0xFF, 8)
        block[54:] = bits_of(crc(block[1:54], 0x377, 14), 14)
        return block

    monkeypatch.setattr(ofdm, "_tps_block", block_with_cell)
    # Seed 11 starts partway through frame 0. At 250 ms frame 3 is incomplete;
    # at 320 ms frames 2 and 3 provide the two halves of the cell ID.
    iq = resample_poly(dvb_t(np.random.default_rng(11), 0.4, 4, True), 35, 32)
    write_scene(tmp_path, "long_guard", iq, CENTRE, 10_000_000)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{CENTRE}:8000000:dvbt-tps",
                str(tmp_path),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        (fields,) = db.execute("select fields from observations").fetchone()
    facts = json.loads(fields)["facts"]
    assert (facts["mode"], facts["guard"]) == ("8k", 4)
    assert facts["cell"] == cell_id


def _tps_channel(iq: IQ, rate: int) -> Channel:
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(-1, CENTRE - rate // 2, CENTRE + rate // 2, CENTRE, 0, 0, 0, spans)
    return Channel(candidate, rate, iq, spans, 0.01**2)


@pytest.mark.parametrize("rate", [8_000_000, 10_000_000])
def test_dvbt_tps_bounds_quiet_slice_work(monkeypatch, rate):
    iq = mix([], CENTRE, rate, 0.4, np.random.default_rng(375))
    search = dvbt.search
    transform = fft.fft
    samples_searched = 0
    symbol_passes = 0

    def track_search(samples, rate_hz):
        nonlocal samples_searched
        samples_searched += len(samples)
        return search(samples, rate_hz)

    def track_fft(x, *args, **kwargs):
        nonlocal symbol_passes
        if x.ndim == 2:
            symbol_passes += 1
        return transform(x, *args, **kwargs)

    monkeypatch.setattr(dvbt, "search", track_search)
    monkeypatch.setattr(fft, "fft", track_fft)
    assert measure("dvbt-tps", _tps_channel(iq, rate), None) == ({"blocks": 0}, 0)
    assert 0 < samples_searched <= rate * 320 // 1000
    # Count full symbol-transform passes, not wall time on a shared runner.
    assert symbol_passes <= 1, "quiet TPS slice should avoid repeated symbol transforms"


@pytest.mark.parametrize(
    ("mode", "guard", "offset_hz", "snr_db"),
    [("2k", 8, 0, -4), ("8k", 16, 5_600_000, 1)],
    ids=["weak", "partial"],
)
def test_dvbt_tps_preserves_weak_and_partial_signals(mode, guard, offset_hz, snr_db):
    generator = Generator(
        "dvb-t",
        ELEMENT_HZ,
        7_610_000,
        (CENTRE, CENTRE),
        partial(dvb_t, guard=guard, is_8k=mode == "8k"),
    )
    rate = 10_000_000
    # The shifted multiplex has only its lower edge inside the received slice.
    iq = mix(
        [Placement(generator, CENTRE + offset_hz, snr_db)],
        CENTRE,
        rate,
        0.25,
        np.random.default_rng(2),
    )
    facts, count = measure("dvbt-tps", _tps_channel(iq, rate), None)
    assert (facts["mode"], facts["guard"], facts["code_rate"]) == (mode, guard, "2/3")
    assert count == facts["blocks"] > 0


def test_uncertain_channel_has_measurements(tmp_path):
    write_scene(tmp_path, "noise", np.ones(10000, np.complex64), CENTRE, 100000)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{CENTRE}:10000:gen2-query",
                str(tmp_path),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        row = db.execute("select protocol,fields from observations").fetchone()
        assert row[0] == "unknown"
        assert json.loads(row[1])["facts"]["insufficient_rate"]


def test_two_unknown_observations_stay_separate(tmp_path):
    write_scene(tmp_path, "fixture", np.ones(10000, np.complex64), CENTRE, 100000)
    args = ["harvest", "--data", str(tmp_path), "--retain"]
    for mode in ("gen2-query", "carrier-keying"):
        args += ["--channel", f"{CENTRE}:10000:{mode}"]
    assert main([*args, str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert {
            json.loads(row[0])["decoder"]
            for row in db.execute("select fields from observations where protocol='unknown'")
        } == {"gen2-query", "carrier-keying"}


def test_slow_keys_across_minutes(tmp_path):
    rate = 25000
    x = np.pad(train(2, rate), rate // 10, mode="edge")
    write_scene(tmp_path, "slow", x.astype(np.complex64), CENTRE, rate)
    assert (
        main(
            [
                "harvest",
                "--retain",
                "--data",
                str(tmp_path),
                "--channel",
                f"{CENTRE}:10000:carrier-keying",
                str(tmp_path),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        rows = db.execute("select fields from observations order by sample_offset").fetchall()
        assert len(rows) == 3
        assert [json.loads(row[0])["facts"]["slow"]["morse"] for row in rows] == [0, 0, 1]


def test_cached_reader_build_survives_module_cleanup(monkeypatch):
    import sys

    from airsweeper.harvest.decode import build, registry

    detector = registry()["broadcast-fm"]
    build.cache_clear()
    monkeypatch.delitem(sys.modules, type(detector).__module__, raising=False)
    assert len(build("broadcast-fm")) == 64
