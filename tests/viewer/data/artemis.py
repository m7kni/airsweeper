"""Invented signals in the installed Artemis database layout."""

import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import numpy as np

from airsweeper import synth
from airsweeper.web import plates


def snapshot(root: Path) -> Path:
    folder = Path(tempfile.mkdtemp(dir=root))
    media = folder / "media"
    media.mkdir()
    wave = synth.generators()["dmr"].make(np.random.default_rng(35), 2)
    (media / "2.png").write_bytes(plates.plot(wave, 128, 350))
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ac",
            "2",
            "-c:a",
            "vorbis",
            "-strict",
            "experimental",
            media / "3.ogg",
        ],
        input=plates.wav(wave.real, 48000),
        timeout=15,
        check=True,
    )
    with closing(sqlite3.connect(folder / "data.sqlite")) as db:
        db.executescript("""
            CREATE TABLE signals(SIG_ID INTEGER PRIMARY KEY, NAME TEXT, DESCRIPTION TEXT);
            CREATE TABLE frequency(SIG_ID INTEGER, VALUE INTEGER);
            CREATE TABLE bandwidth(SIG_ID INTEGER, VALUE INTEGER);
            CREATE TABLE acf(SIG_ID INTEGER, VALUE REAL);
            CREATE TABLE modulation(SIG_ID INTEGER, VALUE TEXT);
            CREATE TABLE documents(DOC_ID INTEGER PRIMARY KEY, SIG_ID INTEGER, TYPE TEXT,
                                   PREVIEW INTEGER, EXTENSION TEXT, NAME TEXT);
            INSERT INTO signals VALUES(7,'Test pulses','not for the index'),(8,'Test chirps','');
            INSERT INTO frequency VALUES(7,150000000),(7,151000000),(8,160000000);
            INSERT INTO bandwidth VALUES(7,12000),(8,9000);
            INSERT INTO acf VALUES(7,2.5),(8,8);
            INSERT INTO modulation VALUES(7,'FSK'),(7,'PSK'),(8,'FM');
            INSERT INTO documents VALUES(1,7,'Audio',0,'wav','not a preview'),
                (2,7,'Image',1,'png','not the file name'),(3,7,'Audio',1,'ogg','sound');
        """)
    return folder
