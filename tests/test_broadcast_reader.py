"""Public broadcast metadata through a real harvest bank on invented IQ."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import cli
from airsweeper.detectors.base import Context
from airsweeper.detectors.broadcast import metadata
from airsweeper.harvest import broadcast as reader
from airsweeper.harvest.readers import selection
from airsweeper.harvest.stream import Tuning, windows
from airsweeper.synth import dab_metadata
from airsweeper.synth.gsm_broadcast import gsm_si3, gsm_si_block
from airsweeper.synth.scene import write_scene
from tests.test_dab_metadata import _samples
from tests.test_harvest_broadcast import _FM_CENTRE, _checked_rds, _rds_signal


def _input(tmp_path, iq, rate, centre):
    # Place the service away from the recording centre. The harvest bank must
    # tune the SigMF recording before passing the window to the reader.
    offset = 60_000 if rate < 1_000_000 else 260_000
    shifted = iq * np.exp(2j * np.pi * offset * np.arange(iq.size) / rate).astype(np.complex64)
    meta = write_scene(tmp_path, "fixture", shifted, centre - offset, rate)
    return tmp_path / "fixture.sigmf-meta", meta


def _read(tmp_path, iq, rate, centre, width, name):
    source, meta = _input(tmp_path, iq, rate, centre)
    ((_, _, channel, _),) = windows(source, meta, {Tuning(centre, width)})
    return reader.read(meta, channel, name, Context(meta.centre_hz, rate, iq.size / rate))


def test_rds_broadcast_reader(tmp_path, monkeypatch):
    iq, rate = _rds_signal(monkeypatch)
    received = _read(tmp_path, iq, rate, _FM_CENTRE, 180_000, "metadata-rds")
    ((kind, fields),) = received.observations
    assert kind == "observations" and fields["passed"] is True
    _checked_rds(fields)
    assert received.counts and received.counts[0] == fields["blocks"]


def test_rds_checked_extended_groups():
    # Checked-group input, independent of the FM acquisition test above.
    groups = [
        (0xFACE, 0x040C, 0, 0x5445),  # TA off, MS on, DI d3 set
        (0xFACE, 0x0409, 0, 0x5354),
        (0xFACE, 0x040A, 0, 0x2046),
        (0xFACE, 0x040F, 0, 0x4D31),  # DI d0 set
        (0xFACE, 0x1440, 0x00E1, 0x2B09),  # 1A ECC and PIN (day 5, 12:09)
        (0xFACE, 0xA440, 0x5445, 0x5354),  # PTYN, segments zero and one
        (0xFACE, 0xA441, 0x204D, 0x4F44),
        (0xFACE, 0xE45D, 0xB001, 0xFADE),  # EON other PI/TP/PTY/TA
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert fields["station"] == "TEST FM1"
    assert (fields["tp"], fields["ta"], fields["ms"], fields["di"]) == (True, False, True, 9)
    assert fields["ecc"] == 0xE1 and fields["pin"] == {"day": 5, "hour": 12, "minute": 9}
    assert fields["ptyn"] == "TEST MOD"
    assert fields["eon"] == [{"pi": "FADE", "tp": True, "pty": 22, "ta": True}]


def _dab_signal(monkeypatch, bad=False):
    # FIG 0/1: SubChId 17 starts at CU 10, EEP-A level 2, 24 CUs.
    # FIG 0/10: 23:59 UTC on MJD 60000; FIG 0/17: service 0x1234, PTY 19.
    # FIG 0/22: invented signed coordinates with nonzero fine offsets.
    extended = bytes.fromhex(
        "05 01 44 0a 84 18 05 0a 3a 98 05 fb 05 11 12 34 00 13 07 16 11 ff ff 00 01 21"
    )
    samples = _samples(monkeypatch, (*dab_metadata.FIGS, extended), (0,) if bad else ())
    iq = resample_poly(samples, 25, 16).astype(np.complex64)
    return iq, 3_200_000


def test_dab_broadcast_reader(tmp_path, monkeypatch):
    iq, rate = _dab_signal(monkeypatch)
    received = _read(tmp_path, iq, rate, 200_000_000, 1_650_000, "metadata-dab")
    ((kind, fields),) = received.observations
    assert kind == "observations" and fields["passed"] is True
    _checked_dab(fields)


def test_dab_arriving_late_in_a_window(tmp_path, monkeypatch):
    iq, rate = _dab_signal(monkeypatch)
    leading = 6 * rate // 5
    late = np.r_[np.zeros(leading, np.complex64), iq]
    received = _read(tmp_path, late, rate, 200_000_000, 1_650_000, "metadata-dab")
    ((kind, fields),) = received.observations
    assert kind == "observations" and fields["sample_offset"] >= leading
    _checked_dab(fields)


def _checked_dab(fields):
    assert fields["eid"] == 0xF0F1 and fields["ensemble_label"] == "TEST ENSEMBLE"
    assert fields["services"] == [
        {"id": 0x1234, "labels": ["TEST ONE"]},
        {"id": 0x10203040, "labels": ["TEST TWO"]},
    ]
    assert fields["subchannels"] == [
        {"id": 17, "start_cu": 10, "option": 0, "protection": 2, "size_cu": 24}
    ]
    assert fields["programme_types"] == [{"service_id": 0x1234, "pty": 19}]
    assert fields["ct_utc"] == "2023-02-25T23:59:00+00:00"
    (transmitter,) = fields["transmitters"]
    assert transmitter["main_id"] == 17
    assert transmitter["latitude"] == pytest.approx(-0.0024032593)
    assert transmitter["longitude"] == pytest.approx(0.0058364868)


def _gsm_signal(*, bad_bcch=False, bad_sch=False, tones=5):
    rng = np.random.default_rng(41)
    # Frame 102 is the FCCH immediately before SCH 103 and the SI3 block.
    # Other synthetic FCCH bursts exercise acquisition without using traffic data.
    first = 3763
    size = 5000 * 45 + first
    iq = ((rng.standard_normal(size) + 1j * rng.standard_normal(size)) * 0.018).astype(np.complex64)
    tone = np.exp(2j * np.pi * np.arange(592) / 16).astype(np.complex64)
    for frame in range(0, tones * 10, 10):
        start = first + frame * 5000
        iq[start : start + 592] += tone
    si3 = gsm_si3(bad_bcch=bad_bcch, bad_sch=bad_sch)
    iq[first + 5000 : first + 5000 + si3.size] += si3
    # Deliberate carrier error and a non-GSM input clock.
    iq *= np.exp(2j * np.pi * 17_000 * np.arange(size) / (13_000_000 / 12))
    return resample_poly(iq, 6, 13).astype(np.complex64), 500_000


@pytest.mark.parametrize(
    ("centre", "arfcn", "tones"),
    [(938_000_000, 15, 1), (923_200_000, 965, 5), (1_808_200_000, 527, 5)],
)
def test_gsm_broadcast_reader(tmp_path, centre, arfcn, tones):
    iq, rate = _gsm_signal(tones=tones)
    received = _read(tmp_path, iq, rate, centre, 220_000, "metadata-gsm")
    ((kind, fields),) = received.observations
    assert kind == "observations" and fields["passed"] is True
    _checked_gsm(fields, arfcn)


def _gsm_si_signal(blocks):
    rng = np.random.default_rng(41)
    first = 3763
    size = 5000 * 50 + first
    iq = ((rng.standard_normal(size) + 1j * rng.standard_normal(size)) * 0.018).astype(np.complex64)
    tone = np.exp(2j * np.pi * np.arange(592) / 16).astype(np.complex64)
    for frame in range(0, 50, 10):
        start = first + frame * 5000
        iq[start : start + 592] += tone
    for frame, block in zip((1, 11, 21), blocks, strict=True):
        start = first + frame * 5000
        iq[start : start + block.size] += block
    iq *= np.exp(2j * np.pi * 17_000 * np.arange(size) / (13_000_000 / 12))
    return resample_poly(iq, 6, 13).astype(np.complex64), 500_000


def _gsm_neighbour_block(kind, arfcns, frame):
    channel = bytearray(16)
    for arfcn in arfcns:
        channel[15 - ((arfcn - 1) >> 3)] |= 1 << ((arfcn - 1) & 7)
    block = bytes((0x49, 6, kind)) + bytes(channel) + bytes((0x2B,)) * 4
    return gsm_si_block(block, frame=frame)


def test_gsm_neighbour_arfcn_combines_si2_si2bis_and_si2ter(tmp_path):
    iq, rate = _gsm_si_signal(
        (
            _gsm_neighbour_block(0x1A, (5, 20), 52),
            _gsm_neighbour_block(0x02, (20, 33), 256),
            _gsm_neighbour_block(0x03, (5, 47), 664),
        )
    )
    ((kind, fields),) = _read(tmp_path, iq, rate, 938_000_000, 220_000, "metadata-gsm").observations
    assert kind == "observations"
    assert fields["neighbour_arfcn"] == [5, 20, 33, 47]


def _checked_gsm(fields, arfcn):
    assert fields["frame_number"] == 103 and fields["bsic"] == 37
    assert (fields["mcc"], fields["mnc"], fields["lac"], fields["cell_id"]) == (
        "001",
        "01",
        0x1234,
        17,
    )
    assert fields["arfcn"] == arfcn
    assert fields["parties"] == [
        {"scheme": "gsm-cell", "role": "sender", "value": "001/01/4660/17"}
    ]
    assert fields["sample_offset"] == pytest.approx(4044, abs=2)


@pytest.mark.parametrize("name", ["metadata-rds", "metadata-dab", "metadata-gsm"])
@pytest.mark.parametrize("noise", [True, False])
def test_broadcast_does_not_certify_noise_or_damage(tmp_path, monkeypatch, name, noise):
    rng = np.random.default_rng(87)
    if name == "metadata-rds":
        iq, rate = _rds_signal(monkeypatch)
        iq = rng.permutation(iq)
        centre, width = _FM_CENTRE, 180_000
    elif name == "metadata-dab":
        iq, rate = _dab_signal(monkeypatch, bad=True)
        centre, width = 200_000_000, 1_650_000
    else:
        iq, rate = _gsm_signal(bad_bcch=True)
        centre, width = 938_000_000, 220_000
    if noise:
        iq = (rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)).astype(np.complex64)
    observations = _read(tmp_path, iq, rate, centre, width, name).observations
    if name == "metadata-gsm" and not noise:
        ((_, fields),) = observations
        assert fields["passed"] is True and fields["check"] == "GSM SCH parity"
        assert "cell_id" not in fields
    else:
        assert not observations


def test_gsm_r_scan_selection_includes_the_public_reader():
    assert "metadata-gsm" in selection(detectors_only=False)["gsm-r"]
    assert "metadata-gsm" not in selection(detectors_only=True)["gsm-r"]


def test_gsm_without_checked_sch_cannot_report_si3(tmp_path):
    iq, rate = _gsm_signal(bad_sch=True)
    assert not _read(tmp_path, iq, rate, 938_000_000, 220_000, "metadata-gsm").observations


def _stored(tmp_path, iq, rate, centre, width, names):
    source, _ = _input(tmp_path, iq, rate, centre)
    args = ["harvest", "--data", str(tmp_path), "--retain"]
    for name in (*names, "observe"):
        args.extend(["--channel", f"{centre}:{width}:{name}"])
    assert cli.main([*args, str(source)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        rows = db.execute("SELECT protocol, fields FROM observations").fetchall()
        for table in ("messages", "calls"):
            assert not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        # A metadata-only broadcast keeps no cut of its own; the independently
        # requested observer keeps its own interval.
        assert db.execute("SELECT count(*) FROM intervals").fetchone() == (1,)
    assert not list(tmp_path.rglob("*.mp3"))
    return [(mode, json.loads(fields)) for mode, fields in rows]


@pytest.mark.parametrize("protocol", ["rds", "dab", "gsm"])
@pytest.mark.parametrize("quality", ["checked", "damage", "noise"])
def test_harvest_cli_public_broadcast(tmp_path, monkeypatch, protocol, quality):
    rng = np.random.default_rng(29)
    if protocol == "rds":
        iq, rate = _rds_signal(monkeypatch)
        if quality == "damage":
            iq = rng.permutation(iq)
        centre, width = _FM_CENTRE, 180_000
        # All aliases are selected, but metadata-rds owns the one checked row.
        names = ("broadcast-fm", "metadata-wfm", "metadata-rds")
    elif protocol == "dab":
        iq, rate = _dab_signal(monkeypatch, bad=quality == "damage")
        centre, width = 200_000_000, 1_650_000
        names = ("metadata-dab",)
    else:
        iq, rate = _gsm_signal(bad_bcch=quality == "damage")
        centre, width = 923_200_000, 220_000
        names = ("metadata-gsm",)
    if quality == "noise":
        iq = (rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)).astype(np.complex64)
    rows = _stored(tmp_path, iq, rate, centre, width, names)
    # The metadata readers' rows are metadata-only; the independently requested
    # observer keeps its own observation alongside them.
    broadcast = [row for _, row in rows if row.get("decoder", "").startswith("metadata-")]
    assert broadcast and all(row["metadata_only"] for row in broadcast)
    checked = [(mode, row) for mode, row in rows if row.get("passed") is True]
    if quality == "damage" and protocol == "gsm":
        assert len(checked) == 1 and checked[0][1]["check"] == "GSM SCH parity"
        assert "cell_id" not in checked[0][1]
        return
    if quality != "checked":
        assert not checked
        return
    assert [(mode, row["decoder"]) for mode, row in checked] == [
        (protocol, f"metadata-{protocol}")
    ], "harvest did not store one checked observation under the public metadata reader"
    _, fields = checked[0]
    if protocol == "rds":
        _checked_rds(fields)
    elif protocol == "dab":
        _checked_dab(fields)
    else:
        _checked_gsm(fields, 965)
