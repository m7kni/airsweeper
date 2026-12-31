"""Invented orbits, stations and captures through the satellite pass commands."""

import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from math import acos, cos, hypot, pi, radians, sin
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest

from airsweeper import listen_space, satellite_passes, sigmf, sources
from airsweeper.cli import main as harvest_cli
from airsweeper.config import ConfigError, Radio, load
from airsweeper.satellite_passes_cli import main
from airsweeper.sources import lock
from airsweeper.sources.base import Capture, RadioInfo
from airsweeper.synth.scene import write_scene

EPOCH = 946728000  # 2000-01-01 noon UTC
NORAD = 99991  # invented orbit, not a downloaded element set
CENTRE = 411111000
MODE = "sat-telemetry"
# At J2000, an equatorial receiver under TEME longitude zero sees this invented orbit overhead.
STATION = {"latitude": 0, "longitude": 360 - 280.46061837, "height_m": 123.456789}


def _elements():
    rows = [
        f"1 {NORAD:05d}U 00000A   00001.50000000  .00000000  00000-0  00000-0 0  999",
        f"2 {NORAD:05d}   0.0000   0.0000 0000010   0.0000   0.0000 15.00000000    0",
    ]
    return (
        "Invented orbit\n"
        + "\n".join(
            row + str(sum(int(c) if c.isdigit() else int(c == "-") for c in row) % 10)
            for row in rows
        )
        + "\n"
    )


def _inputs(tmp_path, position=None):
    tle, cache, station = (tmp_path / name for name in ("input.tle", "orbits.json", "station.json"))
    tle.write_text(_elements())
    station.write_text(json.dumps(STATION if position is None else position))
    assert main(["cache", "--tle", str(tle), "--output", str(cache)]) == 0
    return cache, station


def _plan_args(tmp_path, cache, station, start, end):
    return [
        "plan",
        "--cache",
        str(cache),
        "--station",
        str(station),
        "--downlink",
        f"{NORAD}:{CENTRE}:28000:{MODE}",
        "--start",
        start,
        "--end",
        end,
        "--output",
        str(tmp_path / "plan.json"),
    ]


def test_predict_pass_with_known_times_and_doppler(tmp_path, capsys):
    cache, station = _inputs(tmp_path)
    args = _plan_args(tmp_path, cache, station, "2000-01-01T11:50:00Z", "2000-01-01T12:10:00Z")
    assert main(args) == 0
    [event] = json.loads((tmp_path / "plan.json").read_text())["passes"]
    # Independent two-body circular orbit estimate. Allow 2 s in the elevation crossing and
    # 1% in Doppler (10 Hz floor) for the oblate Earth perturbations absent from this estimate.
    radians_per_second = 2 * pi * 15 / 86400
    relative = radians_per_second - 7.292115e-5
    radius = (398600.4418 / radians_per_second**2) ** (1 / 3)
    earth = 6378.137 + STATION["height_m"] / 1000
    minimum = radians(10)
    crossing = (acos(earth / radius * cos(minimum)) - minimum) / relative
    assert event["start"] == pytest.approx(EPOCH - crossing, abs=2)
    assert event["end"] == pytest.approx(EPOCH + crossing, abs=2)
    curve = event["doppler_hz"]
    assert len(curve) == event["end"] - event["start"] + 1
    for t in (-60, 0, 60):
        angle = relative * t
        distance = hypot(radius * cos(angle) - earth, radius * sin(angle))
        expected = -CENTRE / 299792.458 * earth * radius * relative * sin(angle) / distance
        assert curve[EPOCH + t - event["start"]] == pytest.approx(
            expected, abs=max(10, abs(expected) * 0.01)
        )
    assert "1 planned passes" in capsys.readouterr().out


def test_stale_epoch_and_bad_station_are_refused_without_leaking(tmp_path, capsys):
    cache, station = _inputs(tmp_path)
    args = _plan_args(tmp_path, cache, station, "2000-01-08T11:00:00Z", "2000-01-08T13:00:00Z")
    assert main(args) == 1
    assert (
        "more than 7 days" in capsys.readouterr().err
    )  # end, not just start, is outside the limit
    station.write_text('{"latitude": "station-value-must-not-leak"}')
    assert main(args) == 1
    err = capsys.readouterr().err
    assert "invalid station file" in err
    assert "station-value-must-not-leak" not in err
    assert not (tmp_path / "plan.json").exists()


def test_fetch_is_explicit_dated_and_does_not_publish_invalid_data(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"

    def request(url, *, timeout):
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        assert parse_qs(parsed.query) == {"CATNR": [str(NORAD)], "FORMAT": ["TLE"]}
        assert timeout > 0
        return io.BytesIO(payload.encode())

    monkeypatch.setattr(satellite_passes, "urlopen", request)
    payload = _elements()
    args = ["cache", "--fetch", str(NORAD), "--output", str(cache)]
    assert main(args) == 0
    before = cache.read_bytes()
    saved = json.loads(before)
    assert saved["cached_at"].endswith("Z")
    assert abs(satellite_passes.utc_seconds(saved["cached_at"]) - time.time()) < 30
    assert saved["elements"] == {str(NORAD): _elements().splitlines()[1:]}
    # Damage the checksum of the second line. The existing dated cache must survive.
    payload = payload[:-2] + str((int(payload[-2]) + 1) % 10) + "\n"
    assert main(args) == 1
    assert cache.read_bytes() == before


def test_plan_record_and_harvest_without_a_manifest(tmp_path, monkeypatch, capsys):
    position = STATION | {"latitude": 0.012345678}
    cache, station = _inputs(tmp_path, position)
    args = _plan_args(tmp_path, cache, station, "2000-01-01T11:59:59Z", "2000-01-01T12:00:01Z")
    assert main([*args, "--downlink", f"{NORAD}:{CENTRE + 100000}:28000:{MODE}"]) == 0
    preview = capsys.readouterr()
    plan = tmp_path / "plan.json"
    config = tmp_path / "radios.toml"
    config.write_text(
        '[[radio]]\nlabel="invented-busy"\ndriver="synthetic"\nserial="one"\n'
        '[[radio]]\nlabel="invented-narrow"\ndriver="synthetic"\nserial="two"\nrate_hz=1000\n'
        '[[radio]]\nlabel="invented-free"\ndriver="synthetic"\nserial="three"\n'
    )
    monkeypatch.setenv(lock.FOLDER, str(tmp_path / "locks"))
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    records = tmp_path / "records"
    command = [
        "record",
        "--plan",
        str(plan),
        "--radios",
        str(config),
        "--output",
        str(records),
        "--simulate",
    ]
    with ExitStack() as stack:
        for name, serial in (("invented-busy", "one"), ("invented-free", "three")):
            stack.enter_context(closing(lock.Live(Radio(name, "synthetic", serial))))
        assert main([*command, "--select", "1"]) == 1
        busy = capsys.readouterr()
        assert "2 busy or reserved" in busy.err
        assert not list(records.iterdir())
    with closing(lock.Live(Radio("invented-busy", "synthetic", "one"))):
        assert main([*command, "--select", "1", "--select", "2"]) == 1
    captured = capsys.readouterr()
    assert "overlaps a selected pass" in captured.err
    [sidecar] = list(records.glob("*.sigmf-meta"))
    assert sidecar.name.endswith("_invented-free.sigmf-meta")
    channel = captured.out.split("harvest channel ")[1].splitlines()[0]
    document = json.loads(sidecar.read_text())
    assert document["global"]["airsweeper:synthetic"] is True
    [link] = document["global"]["airsweeper:passes"]
    assert (link["start"], link["end"], link["norad"]) == (0, 2, NORAD)
    with sigmf.Reader(records, sigmf.read_meta(sidecar)) as reader:
        public = tmp_path / "export"
        sigmf.export_pair(reader, public, "invented")

    seen = []

    def reader(iq, rate, mode, *, centre, norad):
        seen.append((len(iq), rate, mode, centre, norad))
        return iter(())

    monkeypatch.setattr(listen_space, "read", reader)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **_: ThreadPoolExecutor(workers),
    )
    assert (
        harvest_cli(
            ["harvest", "--data", str(tmp_path / "harvest"), "--channel", channel, str(sidecar)]
        )
        == 0
    )
    assert seen == [(128000, 64000, MODE, CENTRE, NORAD)]
    harvest_output = capsys.readouterr()
    for output in (
        sidecar.read_text(),
        (public / "invented.sigmf-meta").read_text(),
        plan.read_text(),
        cache.read_text(),
        preview.out + preview.err,
        busy.out + busy.err,
        captured.out + captured.err,
        harvest_output.out + harvest_output.err,
    ):
        for private in (*position, *map(str, position.values())):
            assert private not in output


@pytest.mark.parametrize("short", [False, True], ids=["complete", "truncated"])
def test_receive_avoids_existing_plan_and_forces_airspy_power_off(
    tmp_path, monkeypatch, capsys, short
):
    monkeypatch.setenv(lock.FOLDER, str(tmp_path / "locks"))
    at = int(time.time())
    plan = _test_plan(tmp_path, at, [0] * 61)
    config = tmp_path / "radios.toml"
    config.write_text(
        '[[radio]]\nlabel="reserved"\ndriver="airspy"\nserial="a1"\n'
        '[[radio]]\nlabel="unsupported"\ndriver="sdrplay"\nsoapy_driver="sdrplay"\n'
        'allowed_drivers=["sdrplay"]\n'
        '[[radio]]\nlabel="free"\ndriver="airspy"\nserial="b2"\n'
    )
    # Power requests are refused before a pass can select a receiver. With no
    # setting, reception must still explicitly turn power off at the driver.
    powered = tmp_path / "powered.toml"
    powered.write_text(config.read_text() + "bias_t=true\n")
    with pytest.raises(ConfigError, match="antenna power off"):
        load(powered)
    rate = 1_000_000

    class StandIn:
        def describe(self):
            return RadioInfo("airspy", 200000000, 800000000, (rate,), 0.8, (0,), "ci16_le")

        def capture(self, centre_hz, rate_hz, seconds, gain, path):
            samples = round(rate_hz * seconds)
            if short:
                samples //= 2  # The source times out without marking any dropped samples.
            with path.open("wb") as handle:
                handle.truncate(samples * 4)
            return Capture(samples, 0, datetime.fromtimestamp(at + 0.125, UTC), seconds)

        def close(self):
            pass

    def open_driver(radio):
        assert radio.label == "free"
        assert radio.bias_t is False
        return StandIn()

    monkeypatch.setattr(sources, "_driver", open_driver)
    records = tmp_path / "records"
    with closing(lock.Planned(Radio("reserved", "airspy", "a1"), at + 30)):
        code = main(
            [
                "record",
                "--plan",
                str(plan),
                "--select",
                "1",
                "--radios",
                str(config),
                "--output",
                str(records),
                "--receive",
            ]
        )
    if short:
        assert code == 1, "short capture was reported as recorded"
        output = capsys.readouterr()
        assert "capture did not return the requested sample count" in output.err
        assert "recorded" not in output.out
        assert not list(records.iterdir())
        return
    assert code == 0
    [sidecar] = list(records.glob("*.sigmf-meta"))
    meta = sigmf.read_meta(sidecar)
    assert (meta.radio, meta.driver, meta.synthetic) == ("free", "airspy", False)


def _test_plan(tmp_path, start, points):
    plans = tmp_path / "plan.json"
    plans.write_text(
        json.dumps(
            {
                "version": 1,
                "passes": [
                    {
                        "start": start,
                        "end": start + len(points) - 1,
                        "doppler_hz": points,
                        "downlink": {"norad": NORAD, "hz": CENTRE, "width": 28000, "mode": MODE},
                    }
                ],
            }
        )
    )
    return plans


def test_attach_rebases_and_clips_on_the_recording_clock(tmp_path):
    plans = _test_plan(tmp_path, EPOCH, [1000, 800, 600, 400, 200])
    rate = 100000
    write_scene(
        tmp_path,
        "invented",
        np.zeros(6 * rate, dtype="c8"),
        CENTRE,
        rate,
        start="2000-01-01T11:59:59.750Z",
    )
    sidecar = tmp_path / "invented.sigmf-meta"
    original = json.loads(sidecar.read_text())
    command = ["attach", "--plan", str(plans), "--select", "1", str(sidecar)]
    assert main(command) == 0
    initial_edit = sidecar.stat().st_mtime_ns
    assert main(command) == 0
    assert (
        sidecar.stat().st_mtime_ns == initial_edit
    )  # a repeat leaves the harvest input stamp alone
    saved = json.loads(sidecar.read_text())
    [link] = saved["global"].pop("airsweeper:passes")
    assert link == {
        "norad": NORAD,
        "hz": CENTRE,
        "mode": MODE,
        "start": 1,
        "end": 4,
        "doppler_hz": [850.0, 650.0, 450.0, 250.0],
    }
    assert saved == original

    # A known gap invalidates the recording clock for this reader. Refuse without changing the file.
    saved["global"]["airsweeper:gaps"] = [[rate, 20]]
    sidecar.write_text(json.dumps(saved))
    before = sidecar.read_bytes()
    assert main(command) == 1
    assert sidecar.read_bytes() == before
