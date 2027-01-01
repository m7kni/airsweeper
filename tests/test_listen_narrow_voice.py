"""Status messages and dPMR addressing through the command and private store."""

import json
import sqlite3
from contextlib import closing
from functools import partial

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.listen import dpmr, nxdn
from airsweeper.listen.sync import receive
from airsweeper.synth import narrow_voice as tx
from airsweeper.synth.scene import write_scene


@pytest.mark.parametrize("carrier_hz", [0, 2800])
@pytest.mark.parametrize(
    ("mode", "gen", "reader", "count"),
    [
        ("nxdn-data", partial(tx.nxdn, 2400), nxdn.frames, 12),
        ("nxdn-data", partial(tx.nxdn, 4800, large=True), nxdn.frames, 6),
        ("dpmr-data", tx.dpmr, dpmr.frames, 12),
    ],
)
def test_narrow(tmp_path, mode, gen, reader, count, carrier_hz):
    iq = gen()
    iq = (iq * np.exp(2j * np.pi * carrier_hz * np.arange(len(iq)) / 48000)).astype("c8")
    assert not list(reader(receive(gen(damage=True))))
    assert not list(reader(receive(np.random.default_rng(9).permutation(iq))))
    assert not list(reader(receive((iq * np.exp(0.5j * np.pi * np.arange(len(iq)))).astype("c8"))))
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 1
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute(
                "select fields from messages where protocol=? and passed=1 order by utc", (mode,)
            ).fetchall()
            fields = [json.loads(row[0])["decoded"] for row in rows]
            assert len(fields) == count
            if mode == "dpmr-data":
                assert fields[0]["destination"] == 40971 and fields[2]["source"] == 49165
                assert all(f["slow_data"] == 7 for f in fields)
            else:
                assert all(
                    f["status"] == 42 and f["source"] == 21 and f["destination"] == 23
                    for f in fields
                )


@pytest.mark.parametrize("idas", [True, False])
def test_slow_signalling(idas):
    iq = tx.slow(idas=idas)
    rows = [f for _, f in nxdn.frames(receive(iq))]
    if idas:
        assert len(rows) == 4
        assert all(f["message"] == "site" and f["site_code"] == 5 for f in rows)
    else:
        (row,) = rows
        assert row["variant"] == "sacch" and row["ran"] == 7 and row["status"] == 42
    assert not list(nxdn.frames(receive(tx.slow(idas=idas, damage=True))))
    assert not list(nxdn.frames(receive(np.random.default_rng(9).permutation(iq))))


@pytest.mark.parametrize("short", [True, False])
def test_packet(short):
    def decode(**kwargs):
        return [f for _, f in nxdn.frames(receive(tx.packet(short=short, **kwargs)))]

    header, packet = decode()
    assert packet["type"] == "data-packet"
    assert bytes.fromhex(packet["data_hex"]) == b"123456789" * (1 if short else 3)
    assert packet["frame_hex"].startswith(header["frame_hex"])
    assert decode(damage=True) == [header]
    assert decode(reorder=True) == [header]
    header, packet = decode(cipher=1)
    assert header["protection"] == "scrambled" and header["encrypted"] is False
    assert "frame_hex" in header
    assert packet["type"] == "data-packet" and packet["protection"] == "scrambled"
    assert "data_hex" in packet
    (strong,) = decode(cipher=2)
    assert strong["encrypted"] is True and strong["protection"] == "encrypted"
    assert strong["header_only"] is True and strong["header_hex"]
    assert not {"frame_hex", "data_hex", "text"} & strong.keys()


@pytest.mark.parametrize(
    ("gen", "reader", "count"),
    [(partial(tx.nxdn, 2400), nxdn.frames, 12), (tx.dpmr, dpmr.frames, 12)],
)
@pytest.mark.parametrize("offset", [-2900, 2900])
def test_carrier_inside_narrow_channel(gen, reader, count, offset):
    iq = gen()
    phase = 2j * np.pi * np.arange(len(iq)) / 48000

    def messages(hz):
        shifted = (iq * np.exp(phase * hz)).astype("c8")
        return [fields for _, fields in reader(receive(shifted))]

    expected = messages(0)
    assert len(expected) == count
    assert messages(offset) == expected
    assert not messages(np.sign(offset) * 6250)


@pytest.mark.parametrize(("opcode", "kind"), [(0x10, "idle"), (0x08, "tx-release")])
def test_nxdn_signalling_without_parties(tmp_path, opcode, kind):
    iq = tx.nxdn(4800, opcode=opcode)
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "nxdn-data",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT fields FROM messages WHERE passed=1").fetchall()
    fields = [json.loads(row[0])["decoded"] for row in rows]
    assert [(f["type"], f["opcode"], f["variant"]) for f in fields] == [
        (kind, opcode, "facch1")
    ] * 12
    assert all(not {"source", "destination", "parties"} & f.keys() for f in fields)
    assert not list(nxdn.frames(receive(tx.nxdn(4800, opcode=opcode, damage=True))))
