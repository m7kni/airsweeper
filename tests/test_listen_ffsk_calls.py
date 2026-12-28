"""Invented single-block MDC1200 and FleetSync calling bursts over narrow FM."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth import trunking as tx
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene


def _mdc(damage):
    info = np.unpackbits(np.array([1, 128, 0, 21], np.uint8), bitorder="little")
    check = tx.crc(info, 0x1021, 16) ^ 65535 ^ damage
    word = np.concatenate([info, tx.bits_of(check, 16), np.zeros(8, np.uint8)])
    parity = np.convolve(word, [1, 0, 1, 0, 0, 1, 1])[:56] % 2
    block = np.concatenate([word, parity]).reshape(16, 7).T.ravel()
    packet = np.concatenate([tx.bits_of(0x07092A446F, 40), block])
    return np.r_[1, packet[1:] == packet[:-1]]


def _fleet(damage):
    # ANI, fleet 102, sender 1020, receiver 1022.
    word = (0x0080 << 32) | (3 << 24) | (21 << 12) | 23
    check = tx.mpt_checks(word) ^ damage
    return np.concatenate([tx.bits_of(0xAAAA23EB, 32), tx.bits_of(word, 48), tx.bits_of(check, 16)])


@pytest.mark.parametrize("mode,make", [("mdc1200", _mdc), ("fleetsync", _fleet)])
def test_checked_calling_burst(tmp_path, mode, make):
    parts = []
    for damage in (0, 1):
        data = np.concatenate([np.tile([1, 0], 32), make(damage)])
        freq = np.repeat(np.where(data, 1200, 1800), 40)
        parts.append(np.pad(np.sin(2 * np.pi * np.cumsum(freq) / 48000), 9600))
    iq = fm(1500 * np.concatenate(parts), 48000)
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "nfm",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT protocol,passed,fields FROM messages").fetchall()
    assert [(protocol, passed) for protocol, passed, _ in rows] == [(mode, 1)]
    row = json.loads(rows[0][2])
    assert 9600 < row["sample_offset"] < 14000
    fields = row["decoded"]
    if mode == "mdc1200":
        assert (fields["opcode"], fields["argument"], fields["unit"]) == (1, 128, 21)
    else:
        assert (fields["fleet"], fields["source"], fields["destination"]) == (102, 1020, 1022)
