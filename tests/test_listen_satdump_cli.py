"""SatDump command compatibility through the offline channel entry point."""

import sys
from datetime import UTC, datetime
from subprocess import CalledProcessError

import numpy as np
import pytest
from PIL import Image

from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut
from airsweeper.listen_readers import ReaderError
from airsweeper.synth.satellite import lrpt


@pytest.fixture
def satdump_job(tmp_path, monkeypatch):
    iq = lrpt(np.random.default_rng(7), 0.001).astype("<c8")
    rate, hz = 288000, 137250000
    cut = Cut(
        tmp_path / "absent.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        rate,
        hz,
        0,
        "ci8",
        128,
        len(iq),
        None,
        (),
    )
    fixture = tmp_path / "expected.c64"
    iq.tofile(fixture)
    work = tmp_path / "channel"
    work.mkdir(mode=0o700)
    pictures = tmp_path / "pictures"
    pictures.mkdir(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SATDUMP_PICTURES", str(pictures))
    monkeypatch.delenv("SATDUMP_WEATHER", raising=False)
    monkeypatch.delenv("SATDUMP_PIPELINE_STYLE", raising=False)

    def install(prefix, pipeline, body):
        tool = tmp_path / "satdump"
        tool.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\nfrom pathlib import Path\n"
            f"prefix = {[*prefix, pipeline, 'baseband']!r}\n"
            "args = sys.argv[1:]\n"
            "if args[:len(prefix)] != prefix or len(args) != len(prefix) + 6:\n"
            "    sys.exit(2)\n"
            "source, work, *options = args[len(prefix):]\n"
            f"assert options == {['--samplerate', str(rate), '--baseband_format', 'cf32']!r}\n"
            f"assert Path(source).read_bytes() == Path({str(fixture)!r}).read_bytes()\n"
            "assert Path(work).samefile('.') and Path(work).samefile(os.environ['HOME'])\n"
            "assert 'SATDUMP_PIPELINE_STYLE' not in os.environ\n" + body,
            encoding="utf-8",
        )
        tool.chmod(0o700)

    def decode(mode):
        return decode_channel(cut, hz, iq, mode, work=work, channel_rate=rate)

    return install, decode, pictures


@pytest.mark.parametrize(("style", "prefix"), [(None, ("pipeline",)), ("direct", ())])
@pytest.mark.parametrize("mode", ["orbcomm", "lrpt"])
def test_satdump_pipeline_preserves_outputs(
    satdump_job, tmp_path, monkeypatch, style, prefix, mode
):
    install, decode, pictures = satdump_job
    if style:
        monkeypatch.setenv("SATDUMP_PIPELINE_STYLE", style)
    if mode == "orbcomm":
        # Invented STX sync packet with the checked channel list slot set to 100.
        packet = bytes.fromhex("650000000064") + bytes(16) + bytes.fromhex("e552")
        install(
            prefix,
            "orbcomm_stx",
            f"Path('result.frm').write_bytes({packet!r}.ljust(600, b'\\0'))\n",
        )
        (row,) = decode(mode).messages
        assert row["check"] == "Fletcher-16"
        assert row["decoded"]["variant"] == "sync"
        assert row["decoded"]["channel_hz"] == 137250000
    else:
        png = tmp_path / "invented.png"
        Image.new("L", (1, 1)).save(png)
        install(
            prefix,
            "meteor_m2-x_lrpt",
            f"Path('scene.png').write_bytes(Path({str(png)!r}).read_bytes())\n",
        )
        batch = decode(mode)
        (row,) = batch.observations
        assert row["decoded"]["certainty"] == "measured"
        assert row["decoded"]["frames_in_run"] == 0
        assert row["decoded"]["image"].endswith(".png")
        assert [path.name for path in pictures.iterdir()] == [row["decoded"]["image"]]
        assert not batch.messages


def test_satdump_pipeline_nonzero_with_output_is_an_error(satdump_job):
    install, decode, _ = satdump_job
    install(("pipeline",), "orbcomm_stx", "Path('partial.frm').touch()\nsys.exit(7)\n")
    with pytest.raises(ReaderError, match="satellite decoder failed") as error:
        decode("orbcomm")
    cause = error.value.__cause__
    assert isinstance(cause, CalledProcessError)
    assert cause.returncode == 7


def test_satdump_pipeline_legacy_missing_pipeline_is_an_error(satdump_job, monkeypatch):
    install, decode, _ = satdump_job
    monkeypatch.setenv("SATDUMP_PIPELINE_STYLE", "direct")
    install(
        (), "meteor_m2-x_lrpt", "sys.stderr.write('Pipeline meteor_m2-x_lrpt does not exist!\\n')\n"
    )
    with pytest.raises(ReaderError, match="satellite decoder rejected input"):
        decode("lrpt")


def test_satdump_pipeline_rejects_an_unknown_style(satdump_job, monkeypatch):
    _, decode, _ = satdump_job
    monkeypatch.setenv("SATDUMP_PIPELINE_STYLE", "unknown")
    with pytest.raises(ReaderError, match="SATDUMP_PIPELINE_STYLE"):
        decode("orbcomm")
