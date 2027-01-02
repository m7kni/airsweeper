"""Exercise the shipped CLI with an isolated search path and invented executables."""

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest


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
            "AIRSWEEPER_DECODER_DIR": str(tmp_path / "extras"),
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


def test_inventory_includes_bundled_helpers(tmp_path):
    helpers = {"ffmpeg-video", "tetrapol_dump"}
    for name in helpers:
        _tool(tmp_path, name, "exit 1")
    rows = _inventory(_command(tmp_path, "--json"))
    assert helpers <= rows.keys(), "missing bundled helpers"
    for name in helpers:
        assert rows[name]["availability"] == "present"
        assert rows[name]["readers"] == []


def test_meshcore_fallback_inventory_and_remote_versions(tmp_path):
    from airsweeper.harvest import readers
    from airsweeper.harvest.move import differences

    packet = "packet-meshcore"
    program = "meshcore-phy"
    row = _inventory(_command(tmp_path, "--json"))[program]
    assert packet in row["readers"], "MeshCore fallback missing from tool inventory"
    assert row["optional_readers"] == [packet]
    assert row["availability"] == "missing"
    assert readers.programs(packet) == (), "MeshCore must run without the fallback"

    _tool(tmp_path, program, "exit 1")
    (tmp_path / f"{program}.version").write_text("1.2.3\n")
    row = _inventory(_command(tmp_path, "--json"))[program]
    assert row["availability"] == "present" and row["version"] == "1.2.3"

    def remote(versions):
        return {"files": {}, "tools": {"runtime": {"python": "invented"}, "readers": versions}}

    native = remote({packet: {}})
    assisted = remote({packet: {program: row["version"]}})
    upgraded = remote({packet: {program: "1.2.4"}})
    assert differences(native, native, packet) == []
    assert differences(assisted, assisted, packet) == []
    assert differences(native, assisted, packet) == [f"tool:{program}"]
    assert differences(assisted, native, packet) == [f"tool:{program}"]
    assert differences(assisted, upgraded, packet) == [f"tool:{program}"]
    assert differences(remote({}), assisted, packet) == [
        f"tool:{program}",
        "unknown runtime or reader tools",
    ]


def test_inventory_attributes_only_selected_image_payload(tmp_path, monkeypatch):
    from airsweeper import decoder_programs

    bundle = tmp_path / "bundle"
    launchers = bundle / "bin"
    launchers.mkdir(parents=True)
    payload = bundle / "root/tools/bin/atest"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"invented")
    launcher = _tool(launchers, "atest", 'exec /opt/decoders/run tools/bin/atest "$@"\n')
    digest = hashlib.sha256(payload.read_bytes()).hexdigest()
    record = {
        "result": "candidate",
        "path": "tools/bin/atest",
        "version": "Example 1.0",
        "sha256_arm64": digest,
        "sha256_amd64": digest,
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"format": 1, "layout": str(bundle), "programs": {"atest": record}})
    )
    monkeypatch.setattr(decoder_programs, "_MANIFEST", manifest, raising=False)
    monkeypatch.setattr(decoder_programs, "_BUNDLE", bundle, raising=False)
    extras = tmp_path / "extras"
    extras.mkdir()
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("PATH", str(launchers))

    def row():
        return next(r for r in decoder_programs.inventory()["programs"] if r["program"] == "atest")

    assert row()["version"] == "Example 1.0"
    payload.write_bytes(b"other")
    assert row()["version"] is None
    payload.write_bytes(b"invented")
    external = _tool(tmp_path, "atest", "exit 1")
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), str(launchers))))
    assert row()["version"] is None
    monkeypatch.setenv("PATH", str(launchers))
    launcher.unlink()
    launcher.symlink_to(external)
    assert row()["version"] is None
    _tool(extras, "atest", "exit 1")
    monkeypatch.setenv("AIRSWEEPER_PREFER_ATEST", "1")
    assert row()["source"] == "extra" and row()["version"] is None


def test_mounted_programs_on_path_stay_passive(tmp_path):
    extras = tmp_path / "extras"
    extras.mkdir()
    marker = tmp_path / "ran"
    for name in ("python3", "ffmpeg", "rtl_433"):
        _tool(extras, name, f"echo unexpected > '{marker}'")
    rows = _inventory(_command(tmp_path, "--json", PATH=str(extras)))
    assert rows["js8py"]["availability"] == "missing"
    assert not marker.exists()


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
        "readers": [
            "packet-inmarsat-aero-10500",
            "packet-inmarsat-aero-1200",
            "packet-inmarsat-aero-600",
            "packet-inmarsat-aero-8400",
        ],
        "source": "missing",
        "extra_state": "missing",
        "extra_version": None,
        "expected_version": None,
        "licence": None,
        "reason": None,
        "terms": None,
        "download_available": False,
        "override": "AIRSWEEPER_PREFER_SATFRAME",
        "local_kit": False,
        "action": "Copy a trusted program into the decoder folder.",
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


def test_passive_inventory_keeps_receipts_and_omits_unchecked_modules(tmp_path, monkeypatch):
    from airsweeper.decoder_programs import inventory

    extras = tmp_path / "extras"
    extras.mkdir()
    _tool(tmp_path, "ffmpeg", "exit 1\n")
    (tmp_path / "ffmpeg.version").write_text("2.3.4\n")
    _tool(extras, "rtl_433", "exit 1\n")
    (extras / "rtl_433.version").write_text("3.4.5\n")
    _tool(tmp_path, "python3", 'printf "present\\n9.2.1\\n"\n')
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("AUTORX_DIR", str(tmp_path / "sondes"))
    monkeypatch.setenv("IRIDIUM_PARSER", str(tmp_path / "invented-parser.py"))
    monkeypatch.delenv("AIRSWEEPER_HARVEST_DECODER_POOL", raising=False)
    rows = {row["program"]: row for row in inventory(probe=False)["programs"]}
    assert (rows["ffmpeg"]["source"], rows["ffmpeg"]["version"]) == ("installed", "2.3.4")
    assert (rows["rtl_433"]["source"], rows["rtl_433"]["version"]) == ("extra", "3.4.5")
    assert rows["python3"]["source"] == "installed" and rows["python3"]["version"] is None
    assert "js8py" not in rows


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


def test_list_never_starts_an_extra_and_names_the_remedy(tmp_path):
    rows = _inventory(_command(tmp_path, "list", "--json"))
    for name in ("ardopcf", "dsd-neo"):
        assert rows[name]["extra_state"] == "missing"
        assert rows[name]["licence"] and rows[name]["reason"] and rows[name]["action"]
    extras = tmp_path / "extras"
    extras.mkdir()
    marker = tmp_path / "ran"
    _tool(extras, "rtl_433", f"echo unexpected > '{marker}'")
    _tool(extras, "ardopcf", "exit 1")
    (extras / "ardopcf.version").write_text("99.0.2\n")
    (extras / "dsd-neo").write_text("not executable")
    wrong = _tool(extras, "ffmpeg", "")
    wrong.write_bytes(b"\x7fELF\x02\x01" + bytes(58))
    (extras / "rs41mod").symlink_to(extras / "rtl_433")
    output = _command(tmp_path, "list", "--json")
    assert str(tmp_path) not in output and not marker.exists()
    rows = _inventory(output)
    assert rows["rtl_433"]["source"] == "extra" and rows["rtl_433"]["version"] is None
    for name, state in {
        "ardopcf": "wrong_version",
        "dsd-neo": "not_executable",
        "ffmpeg": "wrong_processor",
        "rs41mod": "not_executable",
    }.items():
        assert rows[name]["extra_state"] == state and rows[name]["action"]
        assert rows[name]["availability"] == "missing"
    assert "wrong_version" in _command(tmp_path, "list")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux image executable format")
def test_elf_library_check_without_running_the_binary(tmp_path):
    extras = tmp_path / "extras"
    extras.mkdir()
    exe = extras / "ardopcf"
    image = Path("/bin/true").read_bytes()
    assert b"libc.so.6" in image
    exe.write_bytes(image)
    exe.chmod(0o700)
    assert _inventory(_command(tmp_path, "list", "--json"))["ardopcf"]["extra_state"] == "ready"
    exe.write_bytes(image.replace(b"libc.so.6", b"none.so.6"))
    row = _inventory(_command(tmp_path, "list", "--json"))["ardopcf"]
    assert row["extra_state"] == "missing_library" and row["source"] == "missing"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux ELF run paths")
def test_private_library_runpath(tmp_path, monkeypatch):
    import numpy as np

    from airsweeper import decoder_programs, listen_sensors

    prefix = tmp_path / "extras" / "rtl_433"
    lib = prefix / "lib"
    lib.mkdir(parents=True)
    (prefix / "bin").mkdir()
    exe = prefix / "bin" / "rtl_433"
    audio = lib / "libinvented_audio.so"
    codec = lib / "libinvented_codec.so"

    def build(target, source, *args):
        subprocess.run(
            ["cc", "-x", "c", "-", "-o", target, f"-L{lib}", *args],
            input=source,
            text=True,
            check=True,
            timeout=15,
        )

    build(codec, 'char *model(void) { return "BMW-GEN5"; }', "-shared", "-fPIC")
    wrapper = r"""
        #include <stdio.h>
        extern char *model(void);
        __attribute__((constructor)) static void loaded(void) {
            FILE *file = fopen(MARKER, "w");
            if (file) fclose(file);
        }
        char *read_model(void) { return model(); }
    """
    marker = tmp_path / "loaded"
    shared = ("-shared", "-fPIC", "-linvented_codec", f"-DMARKER={json.dumps(str(marker))}")
    build(audio, wrapper, *shared)
    main = r"""
        #include <stdio.h>
        extern char *read_model(void);
        int main(void) {
            printf("{\"model\":\"%s\",\"mic\":\"CRC\"}\n", read_model());
            return 0;
        }
    """
    link = ("-linvented_audio", f"-Wl,-rpath-link,{lib}", "-Wl,-rpath,$ORIGIN/../lib")
    build(exe, main, *link, "-Wl,--enable-new-dtags")
    _tool(tmp_path, "rtl_433", 'echo \'{"model":"Toyota","mic":"CRC"}\'')
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(prefix.parent))

    def check(state, source, model):
        marker.unlink(missing_ok=True)
        output = _command(tmp_path, "list", "--json")
        row = _inventory(output)["rtl_433"]
        assert row["extra_state"] == state, "private codec lookup must respect RUNPATH"
        assert row["source"] == source
        with monkeypatch.context() as env:
            env.setenv("PATH", str(tmp_path))
            rows = decoder_programs.inventory(probe=False)["programs"]
            assert next(r for r in rows if r["program"] == "rtl_433")["source"] == source
            assert not marker.exists()
            [(_, _, fields)] = listen_sensors.read(np.ones(10000, complex), 250000, "sensor-rtl433")
            assert fields["model"] == model
            assert marker.exists() == (source == "extra")

    # A program's RUNPATH stops at audio. Its legacy RPATH reaches the codec too.
    check("missing_library", "installed", "Toyota")
    build(exe, main, *link, "-Wl,--disable-new-dtags")
    check("ready", "extra", "BMW-GEN5")
    build(exe, main, *link, "-Wl,--enable-new-dtags")
    build(audio, wrapper, *shared, "-Wl,-rpath,$ORIGIN")
    check("ready", "extra", "BMW-GEN5")
    # An already loaded library can satisfy a circular dependency. A SONAME
    # link can point at a versioned file, but not outside the distribution.
    versioned = lib / "libinvented_codec.so.1"
    build(
        versioned,
        'char *model(void) { return "BMW-GEN5"; }',
        "-shared",
        "-fPIC",
        "-Wl,--no-as-needed",
        "-linvented_audio",
    )
    codec.unlink()
    check("missing_library", "installed", "Toyota")
    codec.symlink_to(versioned.name)
    check("ready", "extra", "BMW-GEN5")
    versioned.rename(tmp_path / versioned.name)
    codec.unlink()
    codec.symlink_to(tmp_path / versioned.name)
    check("missing_library", "installed", "Toyota")


def test_list_does_not_attribute_installed_version_to_unlabelled_extra(tmp_path):
    _tool(tmp_path, "rtl_433", 'echo "rtl_433 version 91.2 inputs file" >&2')
    row = _inventory(_command(tmp_path, "list", "--json"))["rtl_433"]
    assert (row["source"], row["version"]) == ("installed", "91.2")
    extras = tmp_path / "extras"
    extras.mkdir()
    _tool(extras, "rtl_433", 'echo "rtl_433 version 92.3" >&2')
    row = _inventory(_command(tmp_path, "list", "--json"))["rtl_433"]
    assert row["source"] == "extra" and row["version"] is None
    assert row["override"] is None


def test_sensor_reader_prefers_ready_extra_rtl_433(tmp_path, monkeypatch):
    import numpy as np

    from airsweeper import decoder_programs, listen_sensors

    extras = tmp_path / "extras"
    extras.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.delenv("AIRSWEEPER_PREFER_RTL_433", raising=False)
    installed = _tool(
        tmp_path,
        "rtl_433",
        'if test "$1" = -V; then echo "rtl_433 version 91.2 inputs file" >&2; exit; fi\n'
        'echo \'{"model":"Toyota","mic":"CRC"}\'',
    )

    def read_model():
        [(_, _, fields)] = listen_sensors.read(np.ones(10000, complex), 250000, "sensor-rtl433")
        return fields["model"]

    assert read_model() == "Toyota"
    marker = tmp_path / "ran"
    extra = _tool(
        extras,
        "rtl_433",
        f"echo ran > '{marker}'\n" + 'echo \'{"model":"BMW-GEN5","mic":"CRC"}\'',
    )
    receipt = extras / "rtl_433.version"
    receipt.write_text("92.3\n")
    row = _inventory(_command(tmp_path, "list", "--json"))["rtl_433"]
    assert row["source"] == "extra", "ready rtl_433 must override the installed copy"
    assert row["version"] == "92.3" and not marker.exists()
    assert decoder_programs.find("rtl_433") == str(extra)
    assert read_model() == "BMW-GEN5"
    assert marker.exists()

    receipt.write_text("invalid\n")
    row = _inventory(_command(tmp_path, "--json"))["rtl_433"]
    assert row["extra_state"] == "wrong_version"
    assert (row["source"], row["version"]) == ("installed", "91.2")
    assert decoder_programs.find("rtl_433") == str(installed)
    assert read_model() == "Toyota"


def test_bounded_decoder_uses_a_private_distribution_only_when_selected(tmp_path, monkeypatch):
    from airsweeper.listen.decoder import capture

    extra = tmp_path / "extras" / "ardopcf"
    folder = extra / "bin"
    folder.mkdir(parents=True)
    (extra / "data").write_text("extra")
    _tool(folder, "ardopcf", '/bin/cat "${0%/*}/../data"')
    _tool(tmp_path, "ardopcf", "printf installed")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extra.parent))
    assert capture(["ardopcf"], timeout=5).stdout == b"installed"
    row = _inventory(_command(tmp_path, "list", "--json"))["ardopcf"]
    assert row["source"] == "installed" and "AIRSWEEPER_PREFER_ARDOPCF" in row["action"]
    monkeypatch.setenv("AIRSWEEPER_PREFER_ARDOPCF", "1")
    assert capture(["ardopcf"], timeout=5).stdout == b"extra"
    (folder / "ardopcf.version").write_text("2.0.0")
    assert capture(["ardopcf"], timeout=5).stdout == b"installed"
    assert os.environ["PATH"] == str(tmp_path)
