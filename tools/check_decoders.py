"""Exercise the image's offline decoders through listen and the private SQLite writer."""

import json
import platform
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from hashlib import file_digest
from pathlib import Path

import numpy as np
from scipy import signal

from airsweeper import decoder_programs, listen_amateur, listen_space
from airsweeper.synth import acars
from airsweeper.synth import offline_decoders as synth
from airsweeper.synth.scene import write_scene


def listen(mode, mhz, iq, rate):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        samples = (iq / (2 * np.abs(iq).max())).astype("c8")
        write_scene(root / "recordings", "test", samples, mhz * 1_000_000, rate)
        database = root / "private.db"
        subprocess.run(
            [
                "airsweeper",
                "listen",
                str(mhz),
                "--mode",
                mode,
                "--data",
                folder,
                "--out",
                str(root / "out"),
                "--database",
                str(database),
                "--save-data",
            ],
            stdout=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
        with closing(sqlite3.connect(database)) as conn:
            rows = conn.execute(
                "SELECT fields FROM messages WHERE passed=1 AND protocol=? ORDER BY utc", (mode,)
            )
            return [json.loads(raw)["decoded"] for (raw,) in rows]


def check_release():
    """Check the installed readers, not just the presence of their launchers."""
    launcher = decoder_programs.find("rtl_433")
    assert launcher == "/opt/decoders/bin/rtl_433"
    assert not Path("/usr/bin/rtl_433").exists()
    # The c7b4bc9a build's banner only reports 25.12. Check the binary too.
    manifest = Path("/usr/share/doc/airsweeper/decoder-manifest.json")
    sensor = json.loads(manifest.read_bytes())["programs"]["rtl_433"]
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    assert sensor["version"] == "25.12-515-gc7b4bc9a"
    with (Path("/opt/decoders/root") / sensor["path"]).open("rb") as payload:
        assert file_digest(payload, "sha256").hexdigest() == sensor[f"sha256_{arch}"]
    banner = subprocess.check_output([launcher, "-V"], stderr=subprocess.STDOUT, timeout=10)
    assert banner.startswith(b"rtl_433 version 25.12 ")
    frame = listen_amateur._js8("000000 -10  0.0 1500 A  aabbccddeeff         2\n")
    assert frame["thread"] == 2 and len(bytes.fromhex(frame["frame_hex"])) == 9
    parser = decoder_programs.find("iridium-parser.py", readable_script=True)
    assert parser
    with tempfile.TemporaryDirectory() as folder:
        assert b"usage:" in listen_space._parse([parser, "--help"], Path(folder), b"")
    # A centred tone passes the reader's power gate and exercises the headless
    # benchmark. No text is expected from a tone.
    tone = np.exp(2j * np.pi * 100 * np.arange(48000 * 4) / 48000)
    assert not list(listen_amateur.read(tone, 48000, "psk63"))
    print("Bundled rtl_433 c7b4bc9a, JS8Py, Iridium parser and headless fldigi passed")


def main():
    check_release()
    iq = signal.resample_poly(synth.meshcore(), 2, 1)
    [packet] = listen("meshcore-soft", 869, iq, 500000)
    assert packet["decisions"] == "MeshCoreSniffer soft" and packet["payload_checked"]
    assert packet["payload_bytes"] == 20

    report = synth.arinc622()
    bad = report[:-1] + ("1" if report[-1] == "0" else "0")
    bursts = [acars.burst(text, label="B6") for text in (report, synth.arinc622(cpdlc=True), bad)]
    assert listen("acars-apps", 131, np.concatenate(bursts), 48000) == [
        {"application": "adsc"},
        {"application": "cpdlc"},
    ]
    print("listen: MeshCore PHY, ADS-C, CPDLC and a damaged application check passed")


if __name__ == "__main__":
    main()
