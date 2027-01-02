"""Public transmitter metadata on invented wide tunings, never traffic."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper.harvest import recording
from airsweeper.synth.nr_broadcast import nr_broadcast
from airsweeper.synth.scene import write_scene
from tests.test_lte_search import tuning

RATE = 10_000_000
CENTRE = 1_800_000_000


def capture(tmp_path, mode, start, *, damaged=False, shift=-2_000_000, later=()):
    raster = 0
    if mode == "lte":
        block = resample_poly(tuning(2, bad_crc=damaged), 125, 24)
    else:
        block = resample_poly(nr_broadcast(613, bad_crc=damaged), 125, 96)
        raster = 150_000 - 400_000  # 1.2 MHz raster plus 150 kHz
    samples = np.zeros(round(1.2 * RATE), np.complex64)
    for at, offset in ((start, shift), *later):
        first = round(at * RATE)
        samples[first : first + block.size] = block * np.exp(
            2j * np.pi * (offset + raster) * np.arange(block.size) / RATE
        )
    write_scene(tmp_path, "wide", samples, CENTRE, RATE, usable_hz=RATE)
    return tmp_path / "wide.sigmf-meta"


def run(path, mode, *, width=6_000_000, offset=-2_000_000):
    folder = path.parent / "results"
    recording.record(
        {"release": "synthetic"},
        {"metadata": str(path), "channels": [f"{CENTRE + offset}:{width}:metadata-{mode}"]},
        folder,
        folder,
    )
    with closing(sqlite3.connect(folder / "harvest.db")) as db:
        for table in ("calls", "messages", "positions", "intervals"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
        [(fields,)] = db.execute("SELECT fields FROM observations")
    assert not (folder / "audio").exists()
    return json.loads(fields)


@pytest.mark.parametrize(("mode", "start"), [("lte", 0), ("nr", 0.4), ("lte", 0.8)])
def test_mobile_tuning(tmp_path, mode, start):
    row = run(capture(tmp_path, mode, start), mode)
    assert row["metadata_only"]
    assert row["facts"]["search_start_s"] == start
    [cell] = row["facts"]["transmitters"]
    assert cell["pci"] == (37 if mode == "lte" else 613)
    assert cell["frequency_hz"] == CENTRE - (1_800_000 if mode == "lte" else 2_250_000)
    assert "cell_id" not in cell and "plmn" not in cell and "tac" not in cell


@pytest.mark.parametrize(("damaged", "shift"), [(True, -2_000_000), (False, 2_000_000)])
def test_mobile_declaration_without_a_checked_cell(tmp_path, damaged, shift):
    row = run(capture(tmp_path, "lte", 0, damaged=damaged, shift=shift), "lte")
    assert row["metadata_only"] and row["classification"] == "declared"
    assert not row.get("facts", {}).get("transmitters")


def test_mobile_stops_after_first_checked_window(tmp_path, monkeypatch):
    from airsweeper import station_search

    sizes = []
    first_cell = {
        "pci": 1,
        "frequency_hz": CENTRE - 1_800_000,
        "plmn": "00101",
        "cell_id": 7,
        "tac": 3,
    }

    def checked(iq, rate, centre):
        sizes.append((iq.size, rate, centre))
        return [first_cell]

    monkeypatch.setattr(station_search, "lte_cells", checked)
    path = capture(tmp_path, "lte", 0)
    row = run(path, "lte")
    assert sizes == [(4_000_000, RATE, CENTRE)]
    assert row["facts"]["search_start_s"] == 0
    assert row["facts"]["transmitters"] == [first_cell]


@pytest.mark.parametrize(
    ("hint", "start", "carrier"),
    [(2_000_000, 0, 2_200_000), (-2_000_000, 0.4, -1_800_000)],
    ids=["first-cell-in-hint", "skip-out-of-hint-cell"],
)
def test_mobile_stops_at_first_matching_cell(tmp_path, hint, start, carrier):
    # With the positive hint, window zero proves the first signal is checked.
    # With the negative hint, the same signal must not end the search.
    path = capture(tmp_path, "lte", 0, shift=2_000_000, later=((0.4, -2_000_000),))
    row = run(path, "lte", offset=hint)
    assert row["classification"] == "broadcast"
    assert row["facts"]["search_start_s"] == start
    [cell] = row["facts"]["transmitters"]
    assert cell["pci"] == 37
    assert cell["frequency_hz"] == CENTRE + carrier


@pytest.mark.parametrize(("seconds", "count"), [(0.08, 1), (0.55, 3), (4, 3)])
def test_one_declaration_across_overlapping_windows(tmp_path, monkeypatch, seconds, count):
    from airsweeper import station_search

    sizes = []

    def quiet(iq, rate, centre):
        sizes.append(iq.size)
        return []

    monkeypatch.setattr(station_search, "lte_cells", quiet)
    rate = 1_920_000
    samples = round(seconds * rate)
    write_scene(tmp_path, "quiet", np.zeros(samples, "c8"), CENTRE, rate, usable_hz=rate)
    row = run(tmp_path / "quiet.sigmf-meta", "lte", width=rate, offset=0)
    assert sizes == [min(samples, 768_000)] * count
    assert row["classification"] == "declared"


def test_mobile_continues_probing_until_sib1_and_emits_party(tmp_path, monkeypatch):
    from airsweeper import station_search

    sizes = []
    mib_only = {"pci": 1, "frequency_hz": CENTRE - 1_800_000}
    checked = {
        "pci": 1,
        "frequency_hz": CENTRE - 1_800_000,
        "plmn": "00101",
        "cell_id": 7,
        "tac": 3,
    }

    def cells(iq, rate, centre):
        sizes.append((iq.size, rate, centre))
        return [mib_only] if len(sizes) == 1 else [checked]

    monkeypatch.setattr(station_search, "lte_cells", cells)
    row = run(capture(tmp_path, "lte", 0), "lte")
    assert len(sizes) == 2 and sizes[0] == (4_000_000, RATE, CENTRE)
    assert row["classification"] == "broadcast"
    assert row["facts"]["search_start_s"] == 0.4
    assert row["facts"]["transmitters"] == [checked]
    assert row["parties"] == [{"scheme": "lte-cell", "role": "sender", "value": "00101/3/7"}]


def test_mobile_runs_all_three_probes_before_mib_only_fallback(tmp_path, monkeypatch):
    from airsweeper import station_search

    sizes = []
    mib_only = {"pci": 1, "frequency_hz": CENTRE - 1_800_000}

    def cells(iq, rate, centre):
        sizes.append((iq.size, rate, centre))
        return [mib_only]

    monkeypatch.setattr(station_search, "lte_cells", cells)
    row = run(capture(tmp_path, "lte", 0), "lte")
    assert len(sizes) == 3
    assert row["classification"] == "broadcast"
    assert row["facts"]["transmitters"] == [mib_only]
    assert "parties" not in row
