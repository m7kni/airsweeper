"""RDS block counts belong to the decode stage, not the results table."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import numpy as np
import pytest

from airsweeper import cli, diagnostics, listen, telemetry
from airsweeper.listen.recordings import Cut
from airsweeper.synth.scene import write_scene
from tests.test_rds_checks import RATE, _service
from tests.test_rds_command import export


@pytest.mark.parametrize(
    ("signal", "passed", "failed", "results"),
    [("clean", 90, 0, 1), ("damaged", 88, 2, 1), ("quiet", 0, 0, 0)],
)
def test_rds_stage(tmp_path, monkeypatch, signal, passed, failed, results):
    iq = _service(monkeypatch, damaged=signal == "damaged")
    if signal == "quiet":
        iq = np.ones_like(iq)
    write_scene(tmp_path, "service", iq, 100_000_000, RATE)

    # Keep the command and its worker jobs, replacing only the telemetry sink.
    sink = Mock(pid=os.getpid(), allowed={"rds"})
    monkeypatch.setattr(diagnostics, "init", lambda role: True)
    monkeypatch.setattr(
        telemetry, "start", lambda *a, **kw: telemetry.Job(sink, {"spanId": "test"})
    )
    assert cli.main(export(tmp_path, str(tmp_path / "service.sigmf-meta"))) == 0
    stages = []
    for call in sink.put.call_args_list:
        if call.args[0] == "stage":
            _, _, phase, _, decoder, good, bad, _, _, rows = call.args
            if phase == "decode" and decoder == "rds":
                stages.append((good, bad, rows))
    assert stages == [(passed, failed, results)]
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        assert db.execute("SELECT passed FROM messages").fetchall() == [(1,)] * results
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (0,)


def test_rds_stage_unavailable_is_not_zero(tmp_path, monkeypatch):
    cut = Cut(
        tmp_path / "service",
        datetime(2026, 1, 1, tzinfo=UTC),
        RATE,
        100_000_000,
        RATE,
        "ci8",
        0,
        0,
        None,
        (),
    )
    quiet = np.zeros_like(_service(monkeypatch))
    for rate, expected in ((RATE, (0, 0)), (48_000, None)):
        batch = listen.decode_channel(
            cut, cut.centre, quiet, "rds", work=tmp_path, channel_rate=rate
        )
        assert batch.checks == expected
        assert not batch.messages and not batch.observations
