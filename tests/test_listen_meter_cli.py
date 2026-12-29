"""Run the optional meter lookup against a local stand-in, never a live program."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from airsweeper.synth import srd

_TOOL = Path(__file__).parents[1] / "tools" / "listen_meter_cli.py"


def _reading(medium=7):
    head = [0x44, 0x74, 0x52, *bytes.fromhex(srd.METER_ID)[::-1], 1, medium]
    body = [0x78] + [1, 0x13, 3] * 6
    first = [len(head + body), *head]
    wire = first + srd._mbus_crc(first)
    for block in (body[:16], body[16:]):
        wire += block + srd._mbus_crc(block)
    return bytes(wire), bytes(first + body)


def _lookup(folder, wire, script=None):
    if script is not None:
        program = folder / "wmbusmeters"
        program.write_text(f"#!{sys.executable}\n" + script)
        program.chmod(0o700)
    return subprocess.run(
        [sys.executable, str(_TOOL)],
        env={**os.environ, "PATH": str(folder), "PARENT_MARKER": "present"},
        input=wire,
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_clear_medium_only(tmp_path):
    wire, telegram = _reading()
    result = _lookup(
        tmp_path,
        wire,
        f"""import json, os, sys
from pathlib import Path
root = Path.cwd()
assert sys.argv[1:] == [f'--useconfig={{root}}', '--silent']
assert 'PARENT_MARKER' not in os.environ
assert not root.stat().st_mode & 0o077
assert (root / 'wmbusmeters.conf').read_text().splitlines() == ['device=stdin:hex', 'format=json', 'logtelegrams=false']
profile, = (root / 'wmbusmeters.d').iterdir()
assert profile.read_text().splitlines() == ['name=reading', 'id={srd.METER_ID}', 'driver=auto']
assert sys.stdin.read() == '{telegram.hex()}\\n'
Path({str(tmp_path / "profile")!r}).write_text(str(root))
print('private diagnostic', file=sys.stderr)
print(json.dumps(dict(media='water', id='{srd.METER_ID}', name='private', total_m3=6)))
""",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"media": "water"}
    assert not result.stderr
    assert not Path((tmp_path / "profile").read_text()).exists()


@pytest.mark.parametrize(
    ("code", "label"),
    [
        (8, "heat cost allocation"),
        (0x0D, "heat/cooling load"),
        (0x25, "customer unit (display device)"),
    ],
)
def test_public_medium_names(tmp_path, code, label):
    wire, _ = _reading(code)
    reply = json.dumps({"id": srd.METER_ID, "media": label})
    result = _lookup(tmp_path, wire, f"print({reply!r})")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"media": label}
    assert not result.stderr


def test_refuse_before_start(tmp_path):
    marker = tmp_path / "started"
    wire, _ = _reading()
    for frame in (wire[:-1], wire + wire, b"", wire[:-1] + bytes([wire[-1] ^ 1])):
        result = _lookup(
            tmp_path, frame, f"from pathlib import Path\nPath({str(marker)!r}).touch()"
        )
        assert result.returncode == 1
        assert b"clear" in result.stderr and not result.stdout
    assert not marker.exists()


def test_missing_and_no_match(tmp_path):
    wire, _ = _reading()
    result = _lookup(tmp_path, wire)
    assert result.returncode == 1 and not result.stdout
    assert b"install wmbusmeters" in result.stderr
    result = _lookup(tmp_path, wire, "pass")
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {"media": None}


@pytest.mark.parametrize(
    "script",
    [
        "import sys; print('private', file=sys.stderr); sys.exit(2)",
        "print('private')",
        f'''print('{{"id":"{srd.METER_ID}","media":"private"}}')''',
        f'''print('{{"id":"{srd.METER_ID}","media":"heat cost allocation private"}}')''',
        f'''print('{{"id":"{srd.METER_ID}","media":["water"]}}')''',
        """print('{"id":"private","media":"water"}')""",
    ],
)
def test_errors_are_private(tmp_path, script):
    wire, _ = _reading()
    result = _lookup(tmp_path, wire, script)
    assert result.returncode == 1 and not result.stdout
    assert b"wmbusmeters" in result.stderr and b"private" not in result.stderr
