"""Check private WSPR observations after overlapping windows and a repeat read."""

import sqlite3
from contextlib import closing

import numpy as np

from airsweeper.harvest import decode, parse, store, stream
from airsweeper.synth.scene import write_scene
from tests.test_amateur_control import _wspr
from tests.test_listen import _tool


def test_wspr_overlap(tmp_path, monkeypatch):
    # Exercise the busy bank's four-second windows and half-second history
    # without allocating another forty unrelated channels to fill the bank.
    monkeypatch.setattr(stream, "busy_bank", lambda group: True)
    rate = 25000
    slot = 15 * rate // 4
    x = np.pad(_wspr(rate, 1500), (slot, rate // 4))
    write_scene(tmp_path, "sample", x, 28124600, rate, start="2026-01-01T00:01:56.250Z")
    path = tmp_path / "sample.sigmf-meta"
    requests = parse(["28124600:12000:listen-wspr"])
    monkeypatch.setenv("PATH", str(tmp_path))

    # Two reports share one frequency, and one payload occurs at two
    # frequencies. The second window misses the first report. A repeat
    # changes the order, measured levels and which window saw all nine.
    reports = [(28126100 + 10 * (i // 2), f"0A{i % 8}XX AA00 7") for i in range(9)]
    orders = [list(range(9)), list(range(1, 9)), list(range(7, -1, -1)), list(range(8, -1, -1))]
    _tool(
        tmp_path,
        "wsprd",
        f"""import sys, wave
from pathlib import Path
import numpy as np
with wave.open(sys.argv[-1]) as wav:
    wav.setpos(12000)
    audio = np.frombuffer(wav.readframes(162 * 8192), '<i2').reshape(162, 8192)
power = abs(np.fft.rfft(audio)[:, 1024:1028])
expected = np.random.default_rng(831).integers(4, size=162)
if (power.argmax(axis=1) == expected).sum() > 145:
    marker = Path({str(tmp_path / "windows")!r})
    with marker.open('a') as counter:
        window = counter.tell()
        counter.write('1')
    for i in {orders!r}[window]:
        hz, text = {reports!r}[i]
        print('0002 %d 0.0 %.6f 0 %s' % (10 - window, hz / 1e6, text))
""",
    )

    def scan(repeat):
        with store.connect(tmp_path, {}) as (db, run):
            work = store.claim(db, path, requests, 0, False, repeat, tmp_path, True, False)
            assert work
            result = decode.scan(work, None)
            assert not result[1], result[1]
            store.finish(db, run, work, *result)
        with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
            saved = db.execute(
                """select sample_offset, event_key, json_extract(fields,'$.decoded.frequency_hz'),
                json_extract(fields,'$.decoded.text') from observations where protocol='wspr'"""
            ).fetchall()
        assert len(saved) == 9
        assert {offset for offset, *_ in saved} == {slot}
        keys = {(round(hz), text): key for _, key, hz, text in saved}
        assert set(keys) == set(reports)
        return keys

    first = scan(False)
    assert scan(True) == first
    assert (tmp_path / "windows").read_text() == "1111"
