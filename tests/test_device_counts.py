"""Standalone RAMSES II check totals and invented device reports."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import numpy as np
import pytest

from airsweeper import cli, diagnostics, listen, listen_home, telemetry
from airsweeper.listen.recordings import Cut
from airsweeper.synth.scene import write_scene
from airsweeper.synth.srd import ramses

RATE = 460_800
CENTRE = 440_000_000


def _channel(*bad):
    # The first frame crosses a second boundary. The next lies in both windows.
    rng = np.random.default_rng(43)
    frames = [ramses(rng, bad=value) for value in bad]
    silence = np.zeros(RATE // 100, np.complex64)
    return np.concatenate([np.zeros(RATE - len(silence), np.complex64), *frames, silence])


def _decode(folder, iq):
    cut = Cut(
        folder / "test",
        datetime(2026, 1, 1, tzinfo=UTC),
        RATE,
        CENTRE,
        len(iq),
        "ci8",
        0,
        0,
        None,
        (),
    )
    return listen.decode_channel(cut, CENTRE, iq, "ramses2", work=folder, channel_rate=RATE)


@pytest.mark.parametrize(
    ("bad", "expected"),
    [((), (0, 0)), ((False,), (1, 0)), ((True,), (0, 1)), ((True, False, True), (1, 2))],
)
def test_device_counts(tmp_path, bad, expected):
    batch = _decode(tmp_path, _channel(*bad))
    assert batch.checks == expected
    assert [(m["passed"], m["check"]) for m in batch.messages] == [
        (True, "sum8 sum-zero")
    ] * expected[0]
    assert not batch.observations


@pytest.mark.parametrize("reports", [False, True])
def test_device_counts_command(tmp_path, monkeypatch, reports):
    expected = [(1, "sum8 sum-zero", None)]
    if reports:
        # Separate partials and a checked result at the same sample must survive storage.
        rows = [(0.1, "sum8 sum-zero", {"type": "example"})]
        for passed, reason in [(False, "check_failed"), (None, "truncated")]:
            rows.append(
                (
                    0.1,
                    None,
                    {
                        "passed": passed,
                        "partial_decode": {"reason": reason},
                        "decoded": {"type": "example"},
                    },
                )
            )
            expected.append((passed, None, reason))

        def read(*args, owned=None):
            return ([], (0, 0)) if owned and owned[0] else (rows, (1, 1))

        monkeypatch.setattr(listen_home, "read_counted", read)
    _command(tmp_path, monkeypatch, _channel(False, True), expected, (1, 1))


def _command(tmp_path, monkeypatch, iq, expected, checks):
    write_scene(tmp_path, "test", iq, CENTRE, RATE)
    sink = Mock(pid=os.getpid(), allowed={"ramses2"})
    monkeypatch.setattr(diagnostics, "init", lambda role: True)
    monkeypatch.setattr(
        telemetry, "start", lambda *a, **kw: telemetry.Job(sink, {"spanId": "test"})
    )
    db = tmp_path / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "ramses2",
        "--data",
        str(tmp_path),
        "--in",
        str(tmp_path / "test.sigmf-meta"),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1
    assert not db.exists()
    assert cli.main([*args, "--save-data"]) == (1 if checks is None else 0)
    with closing(sqlite3.connect(db)) as conn:
        assert (
            conn.execute("""SELECT passed,check_kind,json_extract(fields,'$.partial_decode.reason')
                            FROM messages WHERE protocol='ramses2' ORDER BY passed DESC""").fetchall()
            == expected
        )
        assert not conn.execute("SELECT 1 FROM observations").fetchall()
    stages = []
    for call in sink.put.call_args_list:
        if call.args[0] == "stage":
            _, _, phase, _, decoder, good, bad, _, _, rows = call.args
            if phase == "decode" and decoder == "ramses2":
                stages.append((good, bad, rows))
    assert stages == ([] if checks is None else [(*checks, len(expected))])


def test_device_counts_mixed_levels(tmp_path, monkeypatch):
    # A single threshold over the cut misses the quieter pair. Each pair has
    # a frame spanning a boundary and one fully inside the overlap.
    loud = _channel(False, True)
    gap = np.zeros(9 * RATE - len(loud), np.complex64)
    iq = np.concatenate([loud, gap, 0.1 * _channel(True, False)])
    batch = _decode(tmp_path, iq)
    assert batch.checks == (2, 2)
    assert [m["sample_offset"] // RATE for m in batch.messages] == [0, 10]
    _command(tmp_path, monkeypatch, iq, [(1, "sum8 sum-zero", None)] * 2, (2, 2))


def test_device_counts_window_error(tmp_path, monkeypatch):
    original = listen_home.read_counted

    def reader(*args, owned=None):
        if owned and owned[0]:
            raise ValueError("invalid report")
        return original(*args)

    monkeypatch.setattr(listen_home, "read_counted", reader)
    _command(tmp_path, monkeypatch, _channel(False, True), [], None)


def test_device_counts_onset():
    # A single burst straddles the seam. The middle result must belong to
    # exactly one half-open interval even at the first owned sample.
    iq = _channel(True, False, True)
    rows, totals = listen_home.read_counted(iq, RATE, "ramses2")
    assert totals == (1, 2)
    seam = round(rows[0][0] * RATE)
    for interval, expected, counts in [
        ((0, seam), [], (0, 1)),
        ((seam, seam + 1), rows, (1, 0)),
        ((seam + 1, len(iq)), [], (0, 1)),
    ]:
        assert listen_home.read_counted(iq, RATE, "ramses2", owned=interval) == (expected, counts)


def test_device_counts_partial_contract(tmp_path, monkeypatch):
    # Reports only, not an enabled partial reader. A failed check without a
    # report counts too. An unchecked report does not add a trial.
    failed = {
        "partial_decode": {"reason": "check_failed"},
        "passed": False,
        "decoded": {"type": "example"},
    }
    short = {**failed, "partial_decode": {"reason": "truncated"}, "passed": None}
    rows = [(0.1, None, failed), (0.1, "sum8 sum-zero", {"type": "example"}), (0.2, None, short)]
    monkeypatch.setattr(listen_home, "read_counted", lambda *a, **kw: (rows, (1, 2)))
    batch = _decode(tmp_path, _channel())
    assert not batch.observations
    assert [(m["passed"], m.get("partial_decode")) for m in batch.messages] == [
        (False, failed["partial_decode"]),
        (True, None),
        (None, short["partial_decode"]),
    ]
    assert batch.checks == (1, 2)
    for invalid in [
        (0.1, "sum8 sum-zero", failed),
        (0.1, None, {**failed, "sample_offset": 1}),
        (0.1, None, {**short, "passed": True}),
    ]:
        rows[:] = [invalid]
        with pytest.raises(ValueError):
            _decode(tmp_path, _channel())
