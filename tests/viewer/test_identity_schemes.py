"""Check the viewer vocabulary against the schemes written by channel readers."""

import ast
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from airsweeper import listen_metadata, listen_sgb, listen_uat
from airsweeper.listen import calling
from airsweeper.synth import calling as calling_wave
from airsweeper.synth import uat

ROOT = Path(__file__).resolve().parents[2]


def _uat_schemes() -> set[str]:
    schemes = set()
    for qualifier in range(8):  # all three address qualifier bits, including reserved values
        iq = uat.aircraft(qualifier=qualifier, fix=False)
        ((_, _, fields),) = listen_uat.read(iq, uat.RATE, "uat")
        schemes.update(party["scheme"] for party in fields.get("parties", []))
    return schemes


def _calling_schemes() -> set[str]:
    cut = SimpleNamespace(start=datetime(2000, 1, 1, tzinfo=UTC), rate=calling_wave.RATE, first=0)
    schemes: set[str] = set()
    for encode, unit, expected in (
        (calling_wave.mdc, 21, {("mdc1200", "sender")}),
        (calling_wave.fleet, 1020, {("fleetsync", "sender"), ("fleetsync", "receiver")}),
    ):
        iq = np.pad(calling_wave.burst(encode(unit)), 4800)
        (row,) = calling.messages(iq, cut, 440_000_000)
        assert row["passed"] is True
        identities = {(p["scheme"], p["role"]) for p in row["decoded"]["parties"]}
        assert identities == expected
        schemes.update(scheme for scheme, _ in identities)
    return schemes


def _inferred_schemes() -> set[str]:
    fields = dict.fromkeys(("source", "talkgroup", "address", "mmsi", "icao"), "EX-1")
    schemes = set()
    for mode in (
        "dmr",
        "p25",
        "p25p1",
        "p25p2",
        "nxdn",
        "nxdn48",
        "nxdn96",
        "pocsag",
        "flex",
        "aprs",
        "ais",
        "ads-b",
    ):
        row = listen_metadata.normalise(fields, mode, "messages")
        schemes.update(party["scheme"] for party in row["parties"])
    return schemes


def test_checked_clear_identity_labels() -> None:
    from airsweeper.listen import m17, smartnet
    from airsweeper.listen.sync import receive
    from tests.test_listen_clear_signalling import _m17_address, _m17_iq, _smartnet_signalling_iq

    # Use the identities emitted by checked grants and a checked system broadcast.
    schemes = {
        party["scheme"]
        for _, fields in smartnet.frames(receive(_smartnet_signalling_iq()))
        for party in fields["parties"]
    }
    assert schemes == {"smartnet-group", "smartnet-radio", "smartnet-system"}

    # A repeater's extended call signs belong to the originator and reflector.
    extra = _m17_address("ORIG1") + _m17_address("DEMORELAY") + bytes(2)
    ((_, link),) = m17.frames(_m17_iq(0x45, extra))
    roles = {party["role"] for party in link["parties"] if party["scheme"] == "callsign"}
    assert {"originator", "reflector"} <= roles
    script = """
        import { roleName, schemeName } from './src/airsweeper/viewer/static/core/names.js';
        const [schemes, roles] = JSON.parse(process.argv[1]);
        console.log(JSON.stringify([schemes.map(schemeName), roles.map(role => roleName(role, 'callsign'))]));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, json.dumps([sorted(schemes), sorted(roles)])],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert not result.stderr, result.stderr
    assert json.loads(result.stdout) == [
        ["SmartNet talkgroup", "SmartNet radio", "SmartNet system"],
        ["destination", "originating station", "reflector", "source"],
    ]


def _reader_schemes() -> set[str]:
    # Readers also build schemes from addresses, protocol names or field tables.
    # Cover these explicitly and require a case for each new dynamic writer.
    dynamic = {
        "listen_uat.py": _uat_schemes(),
        "listen_metadata.py": _inferred_schemes(),
        "listen_sgb.py": set(listen_sgb.MODES),
        "calling.py": _calling_schemes(),
        "listen_dmr.py": {"dmr-radio", "dmr-group"},
        "listen_mpt.py": {"mpt-radio", "mpt-group"},
        "listen_sensors.py": {"rtl433/Example"},
        "edacs.py": {"edacs-radio", "edacs-group"},
        "fusion.py": {"callsign", "ysf-radio", "ysf-group"},
        "p25.py": {"p25-radio", "p25-group", "p25-system"},
    }
    schemes = set().union(*dynamic.values())
    package = ROOT / "src/airsweeper"
    for path in [
        *package.glob("*.py"),
        *package.joinpath("listen").rglob("*.py"),
        *package.joinpath("harvest").rglob("*.py"),
    ]:
        source = path.read_text()
        if "scheme" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant) or key.value != "scheme":
                    continue
                choices = (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
                for choice in choices:
                    if isinstance(choice, ast.Constant):
                        schemes.add(choice.value)
                    else:
                        assert path.name in dynamic, f"Exercise dynamic scheme in {path.name}"
    return schemes


def test_reader_identity_schemes_have_names() -> None:
    schemes = _reader_schemes()
    assert {
        "avlc",
        "registration",
        "flight",
        "wize",
        "uat-1",
        "uat-3",
        "uat-4",
        "uat-5",
        "rds-pi",
        "gsm-cell",
    } <= schemes
    _assert_scheme_names(schemes)


def test_ais_schemes_from_iq_have_names() -> None:
    from airsweeper import listen_ais
    from tests.test_listen_ais import _payload, _read_one

    part_b = _payload(24, (1, 2), (38, 8), (0, 42), ("TEST3", 7), (0, 30), (0, 6))
    fields = _read_one(listen_ais.read, part_b)
    schemes = {party["scheme"] for party in fields["parties"]}
    assert schemes == {"mmsi", "callsign"}
    _assert_scheme_names(schemes)


def _assert_scheme_names(schemes: set[str]) -> None:
    script = """
        import { schemeName } from './src/airsweeper/viewer/static/core/names.js';
        for (const scheme of JSON.parse(process.argv[1])) {
          let warned = false;
          console.warn = () => { warned = true; };
          const label = schemeName(scheme);
          if (warned || !label || label === scheme || label === 'Unknown identity kind') {
            console.error('Missing readable name:', scheme);
            process.exitCode = 1;
          }
        }
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, json.dumps(sorted(schemes))],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
