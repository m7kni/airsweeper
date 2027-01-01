"""Public fields from invented broadcast IQ through the harvest worker."""

import numpy as np
import pytest

from airsweeper.harvest import decode, parse
from airsweeper.synth import broadcast
from airsweeper.synth.base import bits_of, crc, fm
from airsweeper.synth.scene import write_scene

_FM_CENTRE = 100_000_000


def _rds_signal(monkeypatch):
    original = broadcast._rds_bits

    def groups(count):
        bits = original(count)
        # Invented AF and one 4A group. MJD 60000, 12:34 UTC, negative local offset.
        for start in range(52, count - 25, 208):
            row = bits_of(0xE101, 16)
            bits[start : start + 26] = np.r_[row, bits_of(crc(row, 0x1B9, 10) ^ 0x168, 10)]
        for i, (value, offset) in enumerate(
            zip((0xFACE, 0x4141, 0xD4C0, 0xC8A2), (0x0FC, 0x198, 0x168, 0x1B4), strict=True)
        ):
            row = bits_of(value, 16)
            start = 17 * 104 + i * 26
            bits[start : start + 26] = np.r_[row, bits_of(crc(row, 0x1B9, 10) ^ offset, 10)]
        return bits

    monkeypatch.setattr(broadcast, "_rds_bits", groups)
    rate = 480_000
    phase = 2 * np.pi * 19_000 * np.arange(2 * rate) / rate
    multiplex = 6800 * np.sin(phase) + 3000 * broadcast._rds(2)[: phase.size] * np.cos(3 * phase)
    return fm(multiplex, rate), rate


def _scan(folder, iq, rate, centre, width, decoder):
    name = "signal"
    meta = write_scene(folder, name, iq, centre, rate)
    requests = parse([f"{centre}:{width}:{decoder}"])
    work = decode.Work(folder / f"{name}.sigmf-meta", meta, requests, 0, False, folder, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    assert all(not row.cuts for row in rows.values())
    return [item for row in rows.values() for kind, item in row.output if kind == "observations"]


@pytest.mark.parametrize("decoder", ["metadata-wfm", "metadata-rds"])
def test_harvest_stores_checked_rds(tmp_path, monkeypatch, decoder):
    iq, rate = _rds_signal(monkeypatch)
    observations = _scan(tmp_path, iq, rate, _FM_CENTRE, 180_000, decoder)
    checked = [row for row in observations if row["mode"] == "rds" and row.get("passed")]
    assert checked, "the metadata reader did not emit a checked RDS observation"
    (fields,) = checked
    _checked_rds(fields)


def _checked_rds(fields):
    assert fields["pi"] == "FACE" and fields["pty"] == 10
    assert fields["station"] == "TEST FM1"
    assert fields["af_khz"] == [87_600]
    assert fields["radiotext"] == "TEST1 RADIOTEXT ON AIRSWEEPER"
    assert fields["ct_utc"] == "2023-02-25T12:34:00+00:00"
    assert fields["parties"] == [{"scheme": "rds-pi", "role": "sender", "value": "FACE"}]
    assert fields["metadata_only"] is True
