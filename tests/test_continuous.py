"""Drive the continuous recorder with invented streams and disposable storage."""

import json
import os
import shutil
import signal
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from airsweeper import continuous, sigmf
from airsweeper.sources import synthetic_session
from airsweeper.sources.base import SourceError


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


def test_slow_delivery_does_not_delay_next_dwell(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    second = Event()
    link = os.link
    open_source = continuous.sources.open_source
    starts = 0

    def receive(radio):
        nonlocal starts
        source = open_source(radio)
        starts += 1
        if starts == 2:
            second.set()
        return source

    def slow_share(source, target):
        if target.parent == out:
            assert second.wait(3), "delivery blocked the next dwell"
        link(source, target)

    monkeypatch.setattr(continuous.sources, "open_source", receive)
    monkeypatch.setattr(os, "link", slow_share)
    assert continuous.main([*command, "--passes", "1"]) == 0
    assert _read(out) == PAIR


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

    publishing = Event()
    stopped = Event()
    sensor = tmp_path / "sensor"
    read_text = Path.read_text

    def stop_at_publication(path, *args, **kwargs):
        if path == sensor:
            assert publishing.wait(3)
            signal.raise_signal(signal.SIGTERM)
            stopped.set()
            return "25000"
        return read_text(path, *args, **kwargs)

    def interrupt(source, target):
        if target.parent == out and target.suffix == ".sigmf-meta":
            publishing.set()
            assert stopped.wait(3)
            raise OSError("share disconnected")
        link(source, target)

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", interrupt)
        mp.setattr(Path, "read_text", stop_at_publication)
        assert continuous.main([*command, "--passes", "2", "--temperature-file", str(sensor)]) == 1
    assert not _read(out)
    (data,) = out.glob("*.zst")
    before = data.stat().st_ino
    assert _read(tmp_path / "continuous" / "recordings") == PAIR[:1]
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert data.stat().st_ino == before and _read(out) == PAIR[:1]


def test_local_pressure_waits_for_delivery_then_resumes(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    settings = tmp_path / "config.toml"
    # Enough for either watch in isolation, not the second while the first remains.
    settings.write_text(settings.read_text().replace("[storage]", "[storage]\nlimit_gb = 0.000235"))
    link = os.link
    paused = Event()
    update = continuous.telemetry.update

    def observe(**values):
        if values.get("paused"):
            paused.set()
        update(**values)

    def slow_share(source, target):
        if target.parent == out:
            assert paused.wait(3), "no backpressure from the local limit"
        link(source, target)

    monkeypatch.setattr(continuous.telemetry, "update", observe)
    monkeypatch.setattr(os, "link", slow_share)
    assert continuous.main([*command, "--passes", "1"]) == 0
    assert _read(out) == PAIR


@pytest.mark.parametrize("copy_first", [False, True])
def test_shared_disk_reserves_in_flight_writes(command, tmp_path, monkeypatch, copy_first):
    settings = tmp_path / "config.toml"
    settings.write_text(settings.read_text().replace("reserve_gb = 0.0", "reserve_gb = 0.001"))
    monkeypatch.setattr(continuous.Folder, "free", lambda _: 1300000)
    space = continuous._Space(continuous.Folder(tmp_path), continuous.load(settings))
    # Capture and a same-device copy each fit alone. Neither can spend the
    # other's reserved bytes, even before any draft has appeared on disk.
    with space.reserve(200000, copy=copy_first) as first:
        assert first is None
        with space.reserve(100001, copy=not copy_first) as blocked:
            assert blocked
        with space.reserve(100000, copy=not copy_first) as fits:
            assert fits is None
    with space.reserve(300000) as released:
        assert released is None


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


def test_restart_after_local_archive_link(command, tmp_path, monkeypatch, capsys):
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
    assert "interrupted before local description changed" in capsys.readouterr().err
    assert not _read(out)
    assert continuous.main([*command, "--passes", "0"]) == 0
    # The next dwell runs alongside the failing compressor. Both must survive.
    assert _read(out) == PAIR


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


def test_only_retire_owned_pairs(command, tmp_path):
    assert continuous.main([*command, "--passes", "1"]) == 1
    spool = tmp_path / "continuous" / "recordings"
    other = tmp_path / "other"
    other.mkdir()
    shutil.copyfile(tmp_path / "config.toml", other / "config.toml")
    assert continuous.main(["--data", str(other), *command[2:], "--passes", "0"]) == 0
    unrelated = other / "continuous" / "recordings"
    for path in spool.glob("*.sigmf-*"):
        shutil.copyfile(path, unrelated / path.name)
    out = tmp_path / "out"
    out.mkdir()
    result = continuous.main(["--data", str(other), *command[2:], "--passes", "0"])
    assert _read(unrelated) == PAIR, "unrelated pairs must stay in the spool"
    assert result == 1 and not _read(out)


def test_replaced_source_survives_handoff(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    spool = tmp_path / "continuous" / "recordings"
    link = os.link
    changed = []

    def replace_after_copy(source, target):
        link(source, target)
        if target.parent == out and target.suffix == ".sigmf-meta":
            data = spool / target.with_suffix(".sigmf-data.zst").name
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"replacement samples")
            replacement.replace(data)
            changed.append(data)

    monkeypatch.setattr(os, "link", replace_after_copy)
    result = continuous.main([*command, "--passes", "1"])
    assert changed and all(p.exists() for p in changed), "changed source must survive"
    assert all(p.read_bytes() == b"replacement samples" for p in changed)
    assert result == 1


def test_recheck_shared_samples_before_retiring_source(command, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    link = os.link

    def damage_at_publication(source, target):
        link(source, target)
        if target.parent == out and target.suffix == ".sigmf-meta":
            target.with_suffix(".sigmf-data.zst").write_bytes(b"damaged copy")

    monkeypatch.setattr(os, "link", damage_at_publication)
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert _read(tmp_path / "continuous" / "recordings") == PAIR


@pytest.fixture
def readings(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics.export import MetricExportResult

    readings = {}

    def export(self, metrics_data, **kwargs):
        readings.clear()  # inspect the latest export, not a previous exact total
        for resource in metrics_data.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        readings[metric.name] = (point.value, dict(point.attributes))
        return MetricExportResult.SUCCESS

    monkeypatch.setattr(OTLPMetricExporter, "export", export)
    for key in list(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://example.invalid/metrics")
    monkeypatch.setenv("AIRSWEEPER_RECORDER_NAME", "unused-alias")
    return readings


def test_export_numeric_recorder_health(command, tmp_path, readings):
    sensor = tmp_path / "sensor"
    sensor.write_text("-4500")
    settings = tmp_path / "config.toml"
    settings.write_text(settings.read_text().replace("gain = 0", "gain = 20"))
    args = [*command[:4], "--watch", "113600000", "0.5", "--temperature-file", str(sensor)]
    assert continuous.main([*args, "--passes", "2"]) == 1  # no share
    assert "radio.job.clipped.values" in readings, "export continuous recorder health"
    assert readings["radio.job.clipped.values"][0] == 8000
    assert readings["radio.job.lost.samples"][0] == 0
    assert readings["radio.job.temperature"][0] == -4.5
    assert readings["radio.job.files.waiting"][0] == 2
    assert readings["radio.job.disk.free"][0] > 0
    assert not any(key.startswith("radio.recorder.") for key in readings)
    for name in ("clipped.values", "lost.samples", "temperature"):
        assert readings["radio.job." + name][1] == {
            "radio.program": "radio-recorder",
            "radio.role": "main",
        }


def test_terminal_loss_spares_other_watches(command, tmp_path, monkeypatch, readings, capsys):
    out = tmp_path / "out"
    out.mkdir()
    settings = tmp_path / "config.toml"
    extra = settings.read_text().split("[[radio]]")[1].replace("first", "second")
    settings.write_text(settings.read_text() + "[[radio]]" + extra)
    command[6] = "3"  # more than one synthetic block
    read = synthetic_session._Session.__next__
    failed = False

    def disconnect(stream):
        nonlocal failed
        chunk = read(stream)
        if chunk.first and not failed:
            failed = True
            raise SourceError("invented receiver detail")
        return chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", disconnect)
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert _read(out) == [PAIR[1], ("second", 100000000, 24000), ("second", 110000000, 8000)], (
        "terminal loss stopped healthy watches"
    )
    assert not list((tmp_path / "continuous" / "recordings").iterdir())
    output = capsys.readouterr()
    assert "invented receiver detail" not in output.err + output.out
    assert "lost_samples=unknown" in output.out and "rejected_watches=1" in output.out
    assert readings["radio.job.watches.rejected"] == (
        1,
        {"radio.program": "radio-recorder", "radio.role": "main"},
    )
    assert readings["radio.job.loss.unknown"][0] == 1
    assert "radio.job.lost.samples" not in readings


def _terminate():
    handler = signal.getsignal(signal.SIGTERM)
    assert callable(handler)
    handler(signal.SIGTERM, None)


def test_unbounded_loss_advances_and_stops(command, tmp_path, monkeypatch):
    monkeypatch.delattr(os, "setxattr", raising=False)
    out = tmp_path / "out"
    out.mkdir()
    read = synthetic_session._Session.__next__
    attempts = []

    def disconnect(stream):
        chunk = read(stream)
        attempts.append(chunk.config.centre_hz)
        assert len(attempts) <= 3
        if len(attempts) == 3:
            _terminate()
        if len(attempts) != 2:
            raise SourceError("invented interruption")
        return chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", disconnect)
    assert continuous.main(command) == 0
    assert attempts == [100000000, 110000000, 100000000]
    assert _read(out) == PAIR[1:]
    assert not list((tmp_path / "continuous" / "recordings").iterdir())


def test_permanent_loss_waits_for_stop(command, tmp_path, monkeypatch):
    class StopDuringWait(Event):
        def wait(self, timeout=None):
            assert timeout is not None and 0 < timeout <= 60
            _terminate()
            return self.is_set()

    attempts = 0

    def disconnect(stream):
        nonlocal attempts
        attempts += 1
        assert attempts == 1, "immediate retry after receiver loss"
        raise SourceError("invented interruption")

    monkeypatch.setattr(continuous, "Event", StopDuringWait)
    monkeypatch.setattr(synthetic_session._Session, "__next__", disconnect)
    assert continuous.main(command) == 0
    assert attempts == 1
    assert not list((tmp_path / "continuous" / "recordings").iterdir())


def test_count_known_gap(command, tmp_path, monkeypatch, readings, capsys):
    out = tmp_path / "out"
    out.mkdir()
    read = synthetic_session._Session.__next__

    def gap(stream):
        chunk = read(stream)
        return replace(chunk, first=17) if chunk.config.centre_hz == 100000000 else chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", gap)
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert _read(out) == PAIR[1:]
    assert "lost_samples=17" in capsys.readouterr().out
    assert readings["radio.job.lost.samples"][0] == 17
    assert readings["radio.job.loss.unknown"][0] == 0
    assert readings["radio.job.watches.rejected"][0] == 1


def test_receiver_setup_failure_is_fatal(command, tmp_path, capsys):
    settings = tmp_path / "config.toml"
    settings.write_text(settings.read_text().replace("gain = 0", "gain = 30"))
    assert continuous.main([*command, "--passes", "1"]) == 1
    output = capsys.readouterr()
    assert "gain" in output.err and "rejected_watches" not in output.out


def test_refuse_existing_recordings(command, tmp_path):
    spool = tmp_path / "continuous" / "recordings"
    spool.mkdir(parents=True)
    original = spool / "sample.sigmf-data"
    original.write_bytes(b"unrelated")
    assert continuous.main([*command, "--passes", "1"]) == 1
    assert original.read_bytes() == b"unrelated"
