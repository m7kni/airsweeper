"""Drive the continuous recorder with invented streams and disposable storage."""

import json
import os
import signal

import pytest

from airsweeper import continuous, sigmf


@pytest.fixture
def command(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    (tmp_path / "config.toml").write_text("""
[storage]
reserve_gb = 0.0
[[radio]]
label = "first"
driver = "synthetic"
rate_hz = 8000
gain = 0
""")
    return [
        "--data",
        str(tmp_path),
        "--destination",
        str(tmp_path / "out"),
        "--watch",
        "100000000",
        "0.5",
        "--watch",
        "110000000",
        "1",
    ]


def _read(folder):
    found = []
    for sidecar in folder.glob("*.sigmf-meta"):
        meta = sigmf.read_meta(sidecar)
        assert meta.synthetic and meta.frames
        expected = json.loads(sidecar.read_text())["global"]["core:sha512"]
        assert sigmf.file_sha512(folder / meta.file) == expected
        with sigmf.Reader(folder, meta) as reader:
            assert reader.read(0, meta.samples).size == meta.samples
        found.append((meta.radio, meta.centre_hz, meta.samples))
    return sorted(found)


PAIR = [("first", 100000000, 4000), ("first", 110000000, 8000)]


def test_repeat_and_publish_description_last(command, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    out.mkdir()
    sensor = tmp_path / "sensor"
    sensor.write_text("32500\n")
    link = os.link
    seen = []

    def observe(source, target):
        link(source, target)
        if target.parent == out:
            seen.append(len(_read(out)))

    monkeypatch.setattr(os, "link", observe)
    assert continuous.main([*command, "--passes", "2", "--temperature-file", str(sensor)]) == 0
    assert seen == [0, 1, 1, 2, 2, 3, 3, 4]
    assert _read(out) == sorted(PAIR * 2)
    assert "temperature_c=32.5" in capsys.readouterr().out


def test_missing_then_full_share_and_restart(command, tmp_path):
    spool = tmp_path / "continuous" / "recordings"
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert _read(spool) == PAIR
    out = tmp_path / "out"
    out.mkdir()
    other = out / "unrelated"
    other.write_bytes(b"x" * 500000)
    settings = tmp_path / "config.toml"
    original = settings.read_text()
    settings.write_text(original.replace("[storage]", "[storage]\nlimit_gb = 0.0005"))
    assert continuous.main([*command, "--passes", "0"]) == 1
    assert _read(spool) == PAIR and not _read(out)
    settings.write_text(original)
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert _read(out) == PAIR and not list(spool.iterdir())
    assert other.read_bytes() == b"x" * 500000


def test_stop_and_resume_after_samples_were_linked(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    link = os.link

    def interrupt(source, target):
        if target.parent == out and target.suffix == ".sigmf-meta":
            signal.raise_signal(signal.SIGTERM)
            raise OSError("share disconnected")
        link(source, target)

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", interrupt)
        assert continuous.main([*command, "--passes", "2"]) == 1
    assert not _read(out)
    (data,) = out.glob("*.zst")
    before = data.stat().st_ino
    assert _read(tmp_path / "continuous" / "recordings") == PAIR[:1]
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert data.stat().st_ino == before and _read(out) == PAIR[:1]


def test_reserve_two_radios_before_start(command, tmp_path):
    settings = tmp_path / "config.toml"
    original = (
        settings.read_text()
        + """
[[radio]]
label = "second"
driver = "synthetic"
rate_hz = 8000
gain = 0
"""
    )
    out = tmp_path / "out"
    out.mkdir()
    # A single large dwell fits. The two simultaneous reservations do not.
    settings.write_text(original.replace("[storage]", "[storage]\nlimit_gb = 0.00025"))
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert not list(out.iterdir())
    assert not list((tmp_path / "continuous" / "recordings").iterdir())
    settings.write_text(original)
    assert continuous.main([*command, "--passes", "1"]) == 0
    assert _read(out) == [*PAIR, ("second", 100000000, 4000), ("second", 110000000, 8000)]


def test_restart_after_local_archive_link(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    link = os.link

    def interrupt(source, target):
        link(source, target)
        if target.suffix == ".zst":
            raise OSError("interrupted before local description changed")

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", interrupt)
        assert continuous.main([*command, "--passes", "1"]) == 1
    assert not _read(out)
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert _read(out) == PAIR[:1]


def test_conflicting_samples_never_overwritten(command, tmp_path):
    assert continuous.main([*command, "--passes", "1"]) == 1
    spool = tmp_path / "continuous" / "recordings"
    out = tmp_path / "out"
    out.mkdir()
    conflict = out / min(spool.glob("*.zst")).name
    conflict.write_bytes(b"other samples")
    assert continuous.main([*command, "--passes", "0"]) == 1
    assert conflict.read_bytes() == b"other samples"
    assert not _read(out) and _read(spool) == PAIR


def test_low_disk_floor_before_capture(command, tmp_path, monkeypatch):
    monkeypatch.setattr(continuous.Folder, "free", lambda _: 1000000)
    settings = tmp_path / "config.toml"
    settings.write_text(settings.read_text().replace("reserve_gb = 0.0", "reserve_gb = 0.001"))
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert not list((tmp_path / "continuous" / "recordings").iterdir())


def test_refuse_existing_recordings(command, tmp_path):
    spool = tmp_path / "continuous" / "recordings"
    spool.mkdir(parents=True)
    original = spool / "sample.sigmf-data"
    original.write_bytes(b"unrelated")
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert original.read_bytes() == b"unrelated"
