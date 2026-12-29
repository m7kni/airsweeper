"""Exercise the image's offline decoders through listen and the private SQLite writer."""

import json
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import numpy as np
from scipy import signal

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


def main():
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
