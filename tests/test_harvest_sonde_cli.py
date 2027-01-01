"""Plan and harvest invented sondes without radios, real decoders or network access."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, listen_devices, listen_readers
from airsweeper.harvest import decode, readers
from airsweeper.packet_protocols import registration
from airsweeper.synth import sondes
from airsweeper.synth.base import Generator
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 403_000_000
HZ = CENTRE + 32_000
CASES = (
    ("imet4", "imet", "imet4iq", "IMET", "GPS and PTU CRC"),
    ("imet54", "imet", "imet54mod", "IMET5", "CRC or ECC"),
    ("lms6", "lms6", "lms6Xmod", "LMS", "frame CRC"),
    ("meisei", "meisei", "meisei100mod", "MEISEI", "BCH"),
)


@pytest.fixture
def tools(tmp_path, monkeypatch):
    folder = tmp_path / "tools"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("AUTORX_DIR", str(folder))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "empty"))
    return folder


def launcher(tools, program, *lines):
    path = tools / program
    path.write_text(
        f"#!{sys.executable}\n"
        "import sys, wave\n"
        "with wave.open(sys.stdin.buffer, 'rb') as wav:\n"
        "    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (2, 2, 48000)\n"
        "    assert any(wav.readframes(wav.getnframes()))\n"
        "print('sample_rate: 48000', file=sys.stderr)\n"
        "print('invented diagnostic')\n" + "".join(f"print({line!r})\n" for line in lines)
    )
    path.chmod(0o700)
    return path


def capture(folder, mode, kind, rate):
    folder.mkdir()
    sonde = Generator(kind, 48_000, 9_300, (0, 0), getattr(sondes, mode))
    iq = mix([Placement(sonde, HZ, 26.0)], CENTRE, rate, 2.5, np.random.default_rng(1))
    write_scene(folder, "invented", iq, CENTRE, rate)
    return folder / "invented.sigmf-meta"


@pytest.mark.parametrize(("mode", "kind", "program", "_reported", "_check"), CASES)
def test_sonde_plan_and_help(tmp_path, tools, capsys, mode, kind, program, _reported, _check):
    source = capture(tmp_path / "input", mode, kind, 1_000_000)
    assert cli.main(["listen", "modes"]) == 0
    listing = capsys.readouterr().out
    offline = ""
    for line in listing.split("offline decoders:\n", 1)[1].splitlines():
        if not line.startswith("  "):
            break
        offline += f" {line}"
    assert mode in offline.split() and listing.split().count(mode) == 1
    args = ["cluster-plan", str(source.parent)]
    assert cli.main(args) == 0
    missing = capsys.readouterr()
    selected = {r.split(":")[2] for r in json.loads(missing.out)["channels"]}
    assert "sondes" in selected, "the invented sonde was not recognised"
    assert {name for name in selected if name.startswith("packet-")} == {
        f"packet-{name}" for name, scan, *_ in CASES if scan == kind
    }, "plan omitted the radiosonde packet readers"
    assert f"packet-{mode} needs {program} (missing" in missing.err

    launcher(tools, program)
    assert cli.main(args) == 0
    present = capsys.readouterr()
    assert present.out == missing.out
    assert f"packet-{mode} needs {program} (installed" in present.err
    assert cli.main([*args, "--detectors-only"]) == 0
    detectors = json.loads(capsys.readouterr().out)["channels"]
    assert any(r.endswith(":sondes") for r in detectors)
    assert not any(":packet-" in r for r in detectors)


def test_sonde_registry_and_scoped_fingerprints(monkeypatch):
    projected = registration()
    expected = {f"packet-{mode}" for mode, *_ in CASES}
    for mode, kind, program, *_ in CASES:
        name = f"packet-{mode}"
        assert name in projected.harvest_packets, "radiosonde packet registration is missing"
        assert name in readers.BY_TYPE[kind] and readers.programs(name) == (program,)
        assert mode not in listen_devices.DEVICES and mode not in listen_readers.NARROW_MODES
        assert mode not in projected.packet_types and mode not in projected.named_fields
    assert not {"imet4", "imet54"} & readers.BY_TYPE.keys()

    names = {*expected, "observe", "sondes", "packet-rs41", "packet-ais"}
    read = Path.read_bytes
    for helper in ("listen_sonde_cli.py", "listen_bundled.py"):
        before = {name: decode.build(name) for name in names}
        decode.build.cache_clear()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(
                    Path,
                    "read_bytes",
                    lambda path, helper=helper: (
                        read(path) + (b"# edit" if path.name == helper else b"")
                    ),
                )
                assert {name for name in names if decode.build(name) != before[name]} == expected
        finally:
            decode.build.cache_clear()


def harvest(source, output, mode, *flags, neighbour=False):
    channels = ["--channel", f"{HZ}:16000:packet-{mode}"]
    if neighbour:
        channels.extend(["--channel", f"{HZ}:16000:sondes"])
    return cli.main(["harvest", "--data", str(output), *channels, *flags, str(source)])


def stored(output):
    with closing(sqlite3.connect(output / "harvest.db")) as db:
        return db.execute(
            """SELECT protocol,check_kind,passed,text,raw,json_extract(fields,'$.decoded.telemetry.frame'),
                      format,latitude,longitude,altitude,speed,course
               FROM messages LEFT JOIN positions ON positions.message=messages.id
               WHERE decoder LIKE 'packet-%' ORDER BY messages.id"""
        ).fetchall()


@pytest.mark.parametrize(("mode", "kind", "program", "reported", "check"), CASES)
def test_sonde_harvest_keeps_checked_rows_only(
    tmp_path, tools, mode, kind, program, reported, check
):
    source = capture(tmp_path / "input", mode, kind, 100_000)
    report = {
        "type": reported,
        "id": "EX-Sonde",
        "frame": 8,
        "lat": 0.125,
        "lon": -0.125,
        "alt": 12,
        "vel_h": 5,
        "heading": 40,
        "sats": 8,
    }
    launcher(
        tools,
        program,
        *(
            json.dumps(row)
            for row in (
                report,
                dict(report, frame=9, sats=0),
                dict(report, frame=10, encrypted=True),
            )
        ),
    )
    kept = tmp_path / "kept"
    assert harvest(source, kept, mode, "--retain") == 0, (
        "harvest rejected the radiosonde packet reader"
    )
    assert stored(kept) == [
        (mode, check, 1, None, None, 8, mode, 0.125, -0.125, 12, 18, 40),
        (mode, check, 1, None, None, 9, None, None, None, None, None, None),
    ]
    assert not list(kept.glob("audio/*")) and not list(kept.glob("intervals/*.sigmf-*"))

    summary = tmp_path / "summary"
    assert harvest(source, summary, mode, "--checkpoint") == 0
    assert stored(summary) == []
    with closing(sqlite3.connect(summary / "harvest.db")) as db:
        assert db.execute("SELECT certainty,protocol,frames FROM harvest").fetchall() == [
            ("decoded", mode, 2),
        ]
    assert not any(
        b"EX-Sonde" in file.read_bytes() for file in summary.rglob("*") if file.is_file()
    )

    launcher(tools, program)
    assert harvest(source, kept, mode, "--retain", "--repeat") == 0
    assert stored(kept) == [], "a checked empty repeat must remove stale results"


def test_sonde_harvest_missing_and_bad_output_are_retryable(tmp_path, tools, capsys):
    source = capture(tmp_path / "input", "imet4", "imet", 100_000)
    output = tmp_path / "kept"

    def work():
        with closing(sqlite3.connect(output / "harvest.db")) as db:
            return db.execute(
                "SELECT decoder,state,attempts,reason FROM work ORDER BY decoder"
            ).fetchall()

    assert harvest(source, output, "imet4", "--retain", neighbour=True) == 1
    assert work() == [("packet-imet4", "error", 1, "MissingTool"), ("sondes", "done", 1, None)]
    good = json.dumps({"type": "IMET", "id": "EX-Sonde", "frame": 8})
    launcher(tools, "imet4iq", good, "{invented malformed output")
    assert harvest(source, output, "imet4", "--retain", neighbour=True) == 1
    assert work() == [("packet-imet4", "error", 2, "ReaderError"), ("sondes", "done", 1, None)]
    assert stored(output) == []
    assert "invented malformed output" not in capsys.readouterr().err

    launcher(tools, "imet4iq", good)
    assert harvest(source, output, "imet4", "--retain", neighbour=True) == 0
    assert work() == [("packet-imet4", "done", 3, None), ("sondes", "done", 1, None)]
    assert stored(output) == [
        ("imet4", "GPS and PTU CRC", 1, None, None, 8, None, None, None, None, None, None),
    ]
