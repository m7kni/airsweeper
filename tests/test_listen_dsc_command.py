"""Only explicit private saving may persist an invented selective call."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, listen_fields
from airsweeper.harvest import decode, move, parse, store
from airsweeper.synth.dsc import STATIONS
from airsweeper.synth.dsc_calls import RATE, alert, alert_minutes, burst
from airsweeper.synth.scene import write_scene


@pytest.mark.parametrize("mode,mhz", [("dsc-vhf", 156), ("dsc-mf", 2)])
def test_dsc_command(tmp_path, capsys, mode, mhz):
    assert cli.main(["listen", "modes"]) == 0
    assert mode in capsys.readouterr().out.split(), "DSC mode missing from listen"
    source = tmp_path / "recordings"
    mf = mode == "dsc-mf"
    iq = np.concatenate([burst(alert(), mf=mf), burst(alert(), mf=mf, bad_check=True)])
    write_scene(source, "test", (iq / 2).astype(np.complex64), mhz * 1_000_000, RATE)
    db = tmp_path / "private.db"
    args = [
        "listen",
        str(mhz),
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1 and not db.exists()
    assert cli.main([*args, "--save-data"]) == 0
    out, err = capsys.readouterr()
    assert str(STATIONS[0]) not in out + err
    with closing(sqlite3.connect(db)) as conn:
        ((protocol, passed, check, fields),) = conn.execute(
            "SELECT protocol,passed,check_kind,fields FROM messages"
        )
        assert passed and protocol == mode and check == "ITU-R M.493 symbol checks and ECC"
        assert json.loads(fields)["parties"][0]["value"] == str(STATIONS[0])
        ((fmt, lat, lon),) = conn.execute("SELECT format,latitude,longitude FROM positions")
        south, west = alert_minutes()
        assert (fmt, lat, lon) == (mode, -south / 60, -west / 60)


@pytest.mark.parametrize("mode", ["dsc-vhf", "dsc-mf"])
def test_dsc_harvest(tmp_path, mode):
    mf = mode == "dsc-mf"
    decoder = f"packet-{mode}"
    assert decoder in decode.PACKETS, "DSC reader missing from harvest"
    assert decode.reader_version(decoder) == 2
    hz, width = (2_187_500, 600) if mf else (156_525_000, 15000)
    good = burst(alert(), mf=mf)
    bad = burst(alert(), mf=mf, bad_check=True)
    assert listen_fields.packets_with_checks(bad, RATE, mode)[1] == (0, 1)
    # Phasing starts just before the minute. The call ends in the next cut.
    # A bad call there must not count against the earlier cut or produce a fix.
    lead = round((57.7 if mf else 59.7) * RATE)
    iq = np.pad(np.concatenate([good, bad]) / 2, (lead, RATE // 2))
    write_scene(tmp_path, "test", iq.astype(np.complex64), hz, RATE)
    path = tmp_path / "test.sigmf-meta"
    requests = parse([f"{hz}:{width}:{decoder}"])
    with store.connect(tmp_path, {}) as (db, run):
        for retain, cached in ((False, False), (True, False), (True, True)):
            work = store.claim(
                db,
                path,
                requests,
                0,
                False,
                False,
                tmp_path,
                retain,
                cached,
                (decoder,) if retain else (),
                20_000_000 if retain else 0,
            )
            assert work
            result = decode.scan(work, None)
            assert not result[1]
            store.finish(db, run, work, *result)
            checks = db.execute(
                "SELECT minute,passed,failed FROM packet_checks WHERE from_cache=? ORDER BY minute",
                (cached,),
            )
            assert [tuple(row) for row in checks] == [(0, 1, 0), (1, 0, 1)]
            messages = db.execute("SELECT passed,fields FROM messages")
            fixes = db.execute("SELECT format,latitude,longitude FROM positions")
            if retain:
                ((passed, fields),) = messages
                assert passed and json.loads(fields)["parties"][0]["value"] == str(STATIONS[0])
                south, west = alert_minutes()
                assert [tuple(row) for row in fixes] == [(mode, -south / 60, -west / 60)]
            else:
                # store.finish persists no events when retention is off.
                assert not list(messages) and not list(fixes)
                for row in result[0].values():
                    for _, item in row.output:
                        assert str(STATIONS[0]) not in json.dumps(item)
                        assert not item.get("decoded")
                        assert not {"parties", "latitude", "longitude", "frame_hex"}.intersection(
                            item
                        )


@pytest.mark.parametrize("source", ["listen_dsc.py", "detectors/dsc.py", "detectors/hdlc.py"])
def test_dsc_fingerprint(monkeypatch, source):
    readers = ("packet-dsc-mf", "packet-dsc-vhf")
    assert set(readers) <= decode.PACKETS, "DSC reader missing from harvest"
    before = [decode.build(reader) for reader in readers]
    shared = decode.build(None)
    path = Path(__file__).resolve().parents[1] / "src" / "airsweeper" / source
    original = Path.read_bytes

    def edited(file):
        return original(file) + (b"\n# synthetic change\n" if file == path else b"")

    monkeypatch.setattr(Path, "read_bytes", edited)
    decode.build.cache_clear()
    try:
        for reader, digest in zip(readers, before, strict=True):
            assert decode.build(reader) != digest, f"missing {source} from {reader}"
        assert decode.build(None) == shared, f"{source} invalidated unrelated readers"
    finally:
        decode.build.cache_clear()


def test_dsc_release_fallback():
    readers = ("packet-dsc-mf", "packet-dsc-vhf")
    assert set(readers) <= decode.PACKETS, "DSC reader missing from harvest"
    tools = {"runtime": {"python": "synthetic"}, "readers": {name: {} for name in readers}}
    first = {"tools": tools, "files": {"listen_dsc.py": "before"}}
    # Unknown release inputs still affect every reader, while removing the
    # DSC reader invalidates both modes, not unrelated observations.
    future = "future/new_input.py"
    second = {"tools": tools, "files": {future: "added"}}
    for reader in readers:
        assert move.differences(first, second, reader) == [future, "listen_dsc.py"]
    assert decode.reader_inputs("observe", {future, "listen_dsc.py"}) & {
        future,
        "listen_dsc.py",
    } == {future}
