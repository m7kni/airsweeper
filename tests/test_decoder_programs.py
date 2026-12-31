"""Exercise the shipped CLI with an isolated search path and invented executables."""

import json
import os
import platform
import subprocess
import sys


def _tool(folder, name, script):
    path = folder / name
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o700)
    return path


def _command(tmp_path, *options, **settings):
    # Do not inherit a real decoder, configuration or metadata from the workstation.
    return subprocess.run(
        [sys.executable, "-m", "airsweeper", "decoder-programs", *options],
        env={
            "HOME": str(tmp_path),
            "PATH": str(tmp_path),
            "AUTORX_DIR": str(tmp_path / "sondes"),
            "IRIDIUM_PARSER": str(tmp_path / "invented-parser.py"),
            "OPENBLAS_NUM_THREADS": "1",
            **settings,
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout


def _inventory(output):
    report = json.loads(output)
    assert report["architecture"] == platform.machine()
    return {row["program"]: row for row in report["programs"]}


def test_reports_missing_programs_without_failing(tmp_path):
    (tmp_path / "ardopcf").write_text("not an executable\n")
    rows = _inventory(_command(tmp_path, "--json"))
    assert rows["rtl_433"]["availability"] == "missing"
    assert rows["rtl_433"]["version"] is None
    assert {"sensors", "packet-tyre-rtl433"} <= set(rows["rtl_433"]["readers"])
    assert rows["dsd-neo"]["readers"] == ["listen-ysf"]
    assert "listen-m17" not in rows["dsd-fme-neo"]["readers"]
    assert rows["ardopcf"]["availability"] == "missing"
    assert rows["js8py"]["availability"] == "missing"
    assert rows["iridium-extractor"]["availability"] == "missing"
    assert rows["iridium-extractor"]["readers"] == ["packet-iridium"]
    assert rows["satframe"] == {
        "program": "satframe",
        "availability": "missing",
        "version": None,
        "readers": ["packet-inmarsat-aero-1200"],
    }
    assert "packet-inmarsat-aero-1200" not in rows["satdump"]["readers"]


def test_reports_probed_and_provisioned_versions_without_showing_logs(tmp_path):
    _tool(
        tmp_path, "rtl_433", 'test "$1" = -V || exit 2\nprintf "rtl_433 version 99.2-test\\n" >&2\n'
    )
    _tool(tmp_path, "welle-cli", 'printf "invented diagnostic, not a version\\n" >&2\n')
    _tool(tmp_path, "dsd-neo", f"printf unexpected > {tmp_path / 'ran-decoder'}\n")
    (tmp_path / "dsd-neo.version").write_text("v90.8-rc1\n")
    _tool(tmp_path, "satframe", f"printf unexpected > {tmp_path / 'ran-decoder'}\n")
    (tmp_path / "satframe.version").write_text("1.2.3\n")
    _tool(tmp_path, "dsd-fme", "exit 2\n")
    (tmp_path / "dsd-fme.version").write_text("1.2.3" + " " * 128 + "not a version")
    (tmp_path / "invented-parser.py").write_text("raise RuntimeError('not a version probe')\n")
    _tool(tmp_path, "python3", 'test "$1" = -I && printf "present\\n9.2.1\\n"\n')
    sondes = tmp_path / "sondes"
    sondes.mkdir()
    _tool(sondes, "rs41mod", "exit 2\n")
    (sondes / "rs41mod.version").write_text("10.6\n")
    output = _command(tmp_path, "--json")
    rows = _inventory(output)
    assert "invented diagnostic" not in output and os.fspath(tmp_path) not in output
    assert rows["rtl_433"]["version"] == "99.2-test"
    assert rows["dsd-neo"]["version"] == "v90.8-rc1"
    assert rows["satframe"]["version"] == "1.2.3"
    assert rows["dsd-fme"]["version"] is None
    assert rows["rs41mod"]["version"] == "10.6"
    assert rows["rs41mod"]["readers"] == ["packet-rs41"]
    assert rows["js8py"]["version"] == "9.2.1"
    assert rows["iridium-parser.py"]["availability"] == "present"
    assert rows["welle-cli"]["availability"] == "present" and rows["welle-cli"]["version"] is None
    assert not (tmp_path / "ran-decoder").exists()
    assert "dsd-neo\tpresent\tv90.8-rc1\tlisten-ysf" in _command(tmp_path)


def test_sonde_inventory_uses_same_path_precedence_as_reader(tmp_path, monkeypatch):
    from airsweeper.listen_sonde_cli import iq_program

    sondes = tmp_path / "sondes"
    sondes.mkdir()
    _tool(sondes, "imet4iq", "exit 2\n")
    (sondes / "imet4iq.version").write_text("1.2.3\n")
    selected = _tool(tmp_path, "imet4iq", "exit 2\n")
    (tmp_path / "imet4iq.version").write_text("2.3.4\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AUTORX_DIR", str(sondes))
    assert iq_program("imet4") == str(selected)
    assert _inventory(_command(tmp_path, "--json"))["imet4iq"]["version"] == "2.3.4"
