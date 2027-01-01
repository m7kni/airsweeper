"""Drive the private raster reader with invented USB weather fax captures."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import numpy as np
import pytest
from PIL import Image

from airsweeper import cli, listen_wefax
from airsweeper.harvest import decode, parse
from airsweeper.listen_wefax import read
from airsweeper.synth.scene import write_scene
from airsweeper.synth.wefax import capture, geometry


@pytest.mark.parametrize(("ioc", "width"), [(576, 1809), (288, 904)])
def test_reads_greyscale_picture_between_phasing_and_stop(ioc, width):
    expected = geometry(ioc)
    # An arbitrary capture offset, a receiver clock mismatch and a dial error.
    tx_rate = 12012
    iq = np.pad(capture(expected, tx_rate), (1733, 0))
    iq *= np.exp(2j * np.pi * 110 / 12000 * np.arange(len(iq))).astype(np.complex64)

    result = read(iq, 12000, ioc=ioc)

    assert result is not None
    assert result.complete
    assert result.start_s == pytest.approx((35 * tx_rate + 1733) / 12000, abs=0.001)
    assert result.duration_s == pytest.approx(7 * tx_rate / 12000, abs=0.001)
    assert result.pixels.shape == (14, width)
    assert result.pixels.dtype == np.uint8
    error = np.abs(result.pixels.astype(int) - expected)
    assert error.mean() < 2
    assert np.quantile(error, 0.99) <= 4
    # A fractional-sample line boundary can mix the first or last pixel
    # with the adjacent row. The flat interiors must retain their full range.
    np.testing.assert_array_equal(result.pixels[6, 1:-1], 255)
    np.testing.assert_array_equal(result.pixels[-1, 1:-1], 0)


def test_keeps_whole_rows_when_the_recording_ends_mid_line():
    expected = geometry()
    rate = 12000
    iq = capture(expected, rate)
    # Drop the APT start and stop, and leave a quarter of the tenth scan line.
    iq = iq[8 * rate + 100 : 35 * rate + 9 * (rate // 2) + rate // 8]

    result = read(iq, rate)

    assert result is not None
    assert not result.complete
    assert result.pixels.shape == (9, 1809)
    assert np.abs(result.pixels.astype(int) - expected[:9]).mean() < 2


def test_wefax_byte_limit_keeps_a_partial_picture(monkeypatch):
    expected = geometry()
    # Set a small transport budget. Nine rows fit but ten do not.
    monkeypatch.setattr(listen_wefax, "MOST_BYTES", 9 * 1809 * 3 + 64, raising=False)
    result = read(capture(expected), 12000)
    assert result is not None and not result.complete
    assert result.pixels.shape == (9, 1809)
    assert np.abs(result.pixels.astype(int) - expected[:9]).mean() < 2


def test_needs_phasing_and_pixels():
    expected = geometry()
    rate = 12000
    assert read(capture(expected, rate)[35 * rate :], rate) is None
    assert read(capture(expected[:0], rate), rate) is None


def test_harvest_does_not_join_fax_across_gap(tmp_path):
    rate, hz = 12_000, 10_212_900
    iq = capture(geometry(), rate)
    meta = write_scene(tmp_path, "gap", iq, hz, rate)
    # The stored bytes appear contiguous, but the recorder reports loss four
    # seconds into the picture. Only the part before the loss is available.
    meta = replace(meta, gaps=((39 * rate + 3000, 24_000),))
    channels = parse([f"{hz}:4000:listen-wefax"])
    work = decode.Work(tmp_path / "gap.sigmf-meta", meta, channels, 0, False, tmp_path, True)
    rows, errors, *_ = decode.scan(work, None)
    assert not errors
    [(kind, row)] = [
        (kind, event)
        for result in rows.values()
        for kind, event in result.output
        if event["mode"] == "wefax"
    ]
    assert kind == "observations"
    assert row["decoded"]["height_px"] == 8 and not row["decoded"]["complete"]


def test_wefax_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert cli.main(["listen", "modes"]) == 0
    assert "wefax" in capsys.readouterr().out.split(), "listen modes does not list wefax"

    out = tmp_path / "private"
    db = out / "listen.db"
    args = ["listen", "10.1119", "--mode", "wefax", "--data", str(tmp_path), "--out", str(out)]
    assert cli.main([*args, "--database", str(db)]) == 1
    assert "needs --save-data and --database" in capsys.readouterr().err
    assert cli.main([*args, "--save-data"]) == 1
    assert "--save-data needs --database" in capsys.readouterr().err
    assert not out.exists()

    rate = 48000
    expected = geometry()
    iq = capture(expected, rate)
    # The wanted channel is 4 kHz away from the centre of the recording.
    iq *= np.exp(2j * np.pi * (np.arange(iq.size) % 12) / 12).astype(np.complex64)
    write_scene(tmp_path / "recordings", "invented-fax", iq, 10_107_900, rate)
    for _ in range(2):
        assert cli.main([*args, "--database", str(db), "--save-data"]) == 0

    with closing(sqlite3.connect(db)) as connection:
        [(protocol, hz, sample, fields)] = connection.execute(
            "SELECT protocol,frequency_hz,sample_offset,fields FROM observations"
        )
        assert not connection.execute("SELECT 1 FROM messages").fetchall()
    assert (protocol, hz) == ("wefax", 10_111_900)
    assert sample / rate == pytest.approx(35, abs=0.001)
    row = json.loads(fields)
    assert not row["passed"] and row["check"] is None
    picture = row["decoded"]
    assert picture["certainty"] == "measured" and picture["ioc"] == 576 and picture["complete"]
    [path] = out.glob("*.ppm")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.name == picture["file"] == hashlib.sha256(path.read_bytes()).hexdigest() + ".ppm"
    with Image.open(path) as image:
        assert image.size == (1809, 14)
        assert np.abs(np.asarray(image, dtype=int) - expected[:, :, None]).mean() < 2


def test_wefax_cli_multiple_charts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    rate = 12000
    pixels = geometry()
    # A short stop, then phasing without a new start tone. There is no gap in the capture.
    first = capture(pixels, rate)[: 44 * rate]
    second = capture(pixels[::-1], rate)[5 * rate :]
    partial = capture(pixels[:, ::-1], rate)[: 39 * rate + rate // 4]
    iq = np.concatenate((first, second, partial))
    write_scene(tmp_path / "recordings", "invented-charts", iq, 10_111_900, rate)
    out = tmp_path / "private"
    db = out / "listen.db"
    args = [
        "listen",
        "10.1119",
        "--mode",
        "wefax",
        "--save-data",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
    ]

    def observations():
        with closing(sqlite3.connect(db)) as connection:
            return connection.execute(
                "SELECT event_key,sample_offset,fields FROM observations ORDER BY sample_offset"
            ).fetchall()

    assert cli.main(args) == 0
    rows = observations()
    assert len(rows) == 3, "expected two complete weather fax charts and one terminal partial chart"
    for (_, sample, fields), (start, expected, complete) in zip(
        rows,
        [
            (35, pixels, True),
            (first.size / rate + 30, pixels[::-1], True),
            ((first.size + second.size) / rate + 35, pixels[:8, ::-1], False),
        ],
        strict=True,
    ):
        assert sample / rate == pytest.approx(start, abs=0.001)
        picture = json.loads(fields)["decoded"]
        assert picture["complete"] is complete
        with Image.open(out / picture["file"]) as image:
            assert image.size == (1809, len(expected))
            assert np.abs(np.asarray(image, dtype=int) - expected[:, :, None]).mean() < 2

    files = set(out.glob("*.ppm"))
    assert len(files) == 3
    assert cli.main(args) == 0
    assert observations() == rows and set(out.glob("*.ppm")) == files
