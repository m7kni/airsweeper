"""The live service and planned recordings, as real processes with simulated radios. Every value is invented."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import signal
import time
from contextlib import closing
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from airsweeper.catalogue import Catalogue
from airsweeper.config import Radio, load
from airsweeper.live.app import create_app
from airsweeper.live.waterfall import decode_frame
from airsweeper.sigmf import read_meta
from airsweeper.sources import lock
from airsweeper.storage import Folder
from airsweeper.viewer.openapi import SCHEMAS
from tests.live.programs import Bench, Events
from tests.live.simulated import AIR_HZ, RADIO_COMMAND, RATE, VOICE_HZ
from tests.live.waiting import until


def child_of(bench: Bench) -> int:
    """The process that holds radio a, as its lock says."""
    path = bench.root / "locks" / f"{lock.keys(Radio('a', 'synthetic', 'made-up-1'))[0]}.live"
    return json.loads(path.read_text())["pid"]


def started(meta: dict) -> float:
    return datetime.fromisoformat(meta["captures"][0]["core:datetime"]).timestamp()


def test_an_announced_plan_warns_then_takes_the_radio_on_time(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 30)
    at = time.time() + 8
    with Events(bench.port, "/v1/radios/a/events") as events:
        plan = bench.record("--at", datetime.fromtimestamp(at, UTC).isoformat())
        until(lambda: bench.radio("a")["next_planned"], what="the announcement")
        assert bench.radio("a")["warning"] is None  # it is more than three seconds away
        assert plan.wait(40) == 0, plan.stdout and plan.stdout.read()
        [(warned, warning)] = events.of("warning")
        [(released, why)] = events.of("released")
    assert at - 3.5 < warned < at - 2
    assert 0 < warning["seconds"] <= 3
    assert warned < released < at
    assert why["planned"] is True
    [meta] = bench.planned()
    assert 0 <= started(meta) - at < 2
    one = bench.ended(name)
    assert (one["state"], one["reason"]) == ("partial", "a planned recording needs the radio")


def test_a_plan_without_notice_still_wins(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 30)
    bench.recorded(name, 0.5)
    plan = bench.record()
    until(lambda: bench.radio("a")["owner"] == "plan", what="the plan")
    code, found = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
    assert (code, found["error"]["code"]) == (409, "planned")
    assert plan.wait(30) == 0, plan.stdout and plan.stdout.read()
    assert len(bench.planned()) == 1
    assert bench.ended(name)["state"] == "partial"
    until(lambda: bench.radio("a")["owner"] is None, what="the end of the plan")
    bench.tune("a", VOICE_HZ)


def test_a_live_process_that_is_stuck_cannot_hold_up_a_plan(bench: Bench) -> None:
    service = bench.start()
    bench.tune("a", VOICE_HZ)
    guard = child_of(bench)
    # The guard leads its own group. Its radio can still see the plan and release
    # normally if we stop only the guard.
    service.send_signal(signal.SIGSTOP)
    os.killpg(guard, signal.SIGSTOP)
    plan = bench.record()
    began = bench.claimed()
    assert plan.wait(40) == 0, plan.stdout and plan.stdout.read()
    [meta] = bench.planned()
    assert started(meta) - began < lock.GRACE_S + 5
    service.send_signal(signal.SIGCONT)
    until(lambda: bench.radio("a")["state"] == "fault", what="the service noticing")


def test_a_driver_that_hangs_is_stopped_for_a_plan(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    bench.fault("made-up-1", "hang")
    until((bench.root / "usb" / "made-up-1.hung").exists, what="the live driver hanging")
    bench.fault("made-up-1")  # the plan's driver must work
    plan = bench.record()
    assert plan.wait(30) == 0, plan.stdout and plan.stdout.read()
    assert len(bench.planned()) == 1


def test_without_a_lock_a_plan_starts_and_live_does_not(bench: Bench) -> None:
    broken = bench.root / "not-a-folder"
    broken.write_text("")
    bench.env["AIRSWEEPER_LOCKS"] = str(broken)
    plan = bench.record()
    assert plan.wait(30) == 0
    assert plan.stdout and "going on without the radio lock" in plan.stdout.read()
    assert len(bench.planned()) == 1
    bench.start()
    code, found = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
    assert code == 409
    assert "lock" in found["error"]["message"]


def test_live_radio_schema(bench: Bench) -> None:
    bench.start()
    schema = Draft202012Validator(SCHEMAS["LiveRadio"])
    tuned = bench.tune("a", VOICE_HZ)
    schema.validate(tuned)
    schema.validate(bench.radio("b"))
    # A viewer can still point at a service that predates the gain picker.
    legacy = {k: v for k, v in tuned.items() if k not in {"gains", "rates", "usable_hz"}}
    schema.validate(legacy)
    assert not schema.is_valid(tuned | {"rates": ["fast"]})


def test_live_gain_choices(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    radio = bench.radio("a")
    assert radio["gains"] == [0, 10]
    assert radio["rates"] == [RATE]
    assert radio["usable_hz"] == 204_800
    code, tuned = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm", "gain": 10})
    assert (code, tuned["gain"]) == (200, 10)
    assert bench.radio("a")["gain"] == 10


def test_live_airspy_bias_is_specific_to_each_radio(bench: Bench) -> None:
    path = bench.folder.config
    settings = path.read_text().replace('driver = "synthetic"', 'driver = "airspy"')
    path.write_text(settings.replace('label = "a"', 'label = "a"\nbias_t = false'))
    bench.start()
    chains = {}
    for label in ("a", "b"):
        bench.tune(label, VOICE_HZ)
        name = bench.begin(label, 1)
        assert bench.ended(name)["state"] == "complete"
        meta = read_meta(bench.folder.recordings / f"{name}.sigmf-meta")
        assert meta.gain == 0.0
        chains[label] = meta.rf_chain
    assert chains == {"a": {"bias_t": False}, "b": None}, "missing or misplaced Airspy bias setting"


def test_tuning_that_would_spoil_a_recording_is_refused(bench: Bench) -> None:
    bench.start()
    before = bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 4)
    code, found = bench.post("/radios/a/tune", {"hz": VOICE_HZ + 5_000_000, "mode": "nfm"})
    assert code == 409
    assert name in found["error"]["message"]
    assert "spoil" in found["error"]["message"]
    code, found = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm", "gain": 10})
    assert code == 409, "another gain changes the recording"
    code, found = bench.post("/radios/a/release")
    assert (code, found["error"]["code"]) == (409, "recording")
    # Another channel in what is received already does no harm.
    after = bench.tune("a", AIR_HZ, "am")
    assert (after["hz"], after["mode"]) == (AIR_HZ, "am")
    assert after["centre_hz"] == before["centre_hz"]
    one = bench.ended(name)
    assert (one["state"], one["recorded_s"], one["dropped"]) == ("complete", 4.0, 0)


def test_each_radio_has_its_own_state(bench: Bench) -> None:
    bench.start()
    assert [r["state"] for r in bench.get("/status")[1]["radios"]] == ["free", "free"]
    bench.tune("a", VOICE_HZ)
    on_a = bench.begin("a", 30)
    bench.tune("b", AIR_HZ, "am")
    on_b = bench.begin("b", 30)
    a, b = bench.radio("a"), bench.radio("b")
    assert (a["state"], a["hz"], a["mode"], a["owner"]) == ("recording", VOICE_HZ, "nfm", "live")
    assert (b["state"], b["hz"], b["mode"], b["owner"]) == ("recording", AIR_HZ, "am", "live")
    bench.recorded(on_b, 0.3)
    code, found = bench.post(f"/recordings/{on_b}/stop")
    assert code == 200
    assert (found["recording"]["id"], found["recording"]["radio"]) == (on_b, "b")
    assert (found["recording"]["state"], found["recording"]["reason"]) == (
        "partial",
        "stopped on request",
    )
    # B goes on listening while A goes on recording
    with Events(bench.port, "/v1/radios/b/events") as events:
        until(lambda: events.of("spectrum"), what="a spectrum of b")
    assert bench.recording(on_a)["state"] == "running"
    code, again = bench.post(f"/recordings/{on_b}/stop")
    assert (code, again["recording"]["id"]) == (200, on_b)
    assert bench.recording(on_a)["state"] == "running"
    assert bench.get("/recordings/no-such-recording")[0] == 404


def test_two_live_receivers(bench: Bench) -> None:
    bench.start()
    path = "/radios/a/tune"
    code, first = bench.post(path, {"slot": 0, "hz": VOICE_HZ, "mode": "nfm"})
    assert code == 200
    second = {"slot": 1, "hz": AIR_HZ, "mode": "cw", "squelch_dbfs": -120}
    code, both = bench.post(path, second)
    assert code == 200 and both["hz"] == VOICE_HZ and both["second"]["hz"] == AIR_HZ
    assert both["centre_hz"] == first["centre_hz"]
    assert bench.post(path, second | {"hz": AIR_HZ + RATE})[0] == 409

    def packets(*, wide: bool = False, stereo: bool = False) -> dict[int, bytes]:
        with closing(http.client.HTTPConnection("127.0.0.1", bench.port, timeout=10)) as link:
            suffix = "?stereo=1" if stereo else ""
            link.request("GET", "/v1/radios/a/audio" + suffix, headers={"X-Airsweeper-Viewer": "1"})
            reply = link.getresponse()
            assert reply.status == 200
            samples = {0: b"", 1: b""}
            for _ in range(24):
                data = reply.read(int.from_bytes(reply.read(4), "little"))
                tag = data[0]
                slot = tag & 0x7F
                assert tag == (0x81 if stereo and slot == 1 else slot)
                assert int.from_bytes(data[1:5], "little") == (48000 if wide and slot else 16000)
                assert (len(data) - 5) % (4 if tag == 0x81 else 2) == 0
                samples[slot] += data[5:]
            return samples

    heard = packets()
    for slot, pitch in enumerate((1000, 700)):
        pcm = np.frombuffer(heard[slot], "<i2")[640:]
        peak = np.argmax(np.abs(np.fft.rfft(pcm * np.hanning(len(pcm)))))
        assert abs(peak * 16000 / len(pcm) - pitch) < 8
    assert bench.post(path, second | {"squelch_dbfs": 0})[0] == 200
    quiet = packets()
    assert any(quiet[0]) and quiet[1] and not any(quiet[1])
    levels = until(lambda: bench.radio("a")["levels"], what="both S-meters")
    assert levels[1]["squelched"] and -80 < levels[1]["dbfs"] < 0
    assert not levels[0]["squelched"]
    code, wide = bench.post(path, second | {"mode": "wfm", "hz": first["centre_hz"]})
    assert code == 200 and wide["second"]["mode"] == "wfm"
    mono = packets(wide=True)
    assert any(mono[0]) and any(mono[1])
    stereo = packets(wide=True, stereo=True)
    pcm = np.frombuffer(stereo[1], "<i2").reshape(-1, 2)
    assert any(stereo[0]) and np.ptp(pcm[:, 0].astype(np.int32)) > 500
    # The invented radio has no stereo pilot, so left and right carry the same programme.
    assert np.array_equal(pcm[:, 0], pcm[:, 1])
    assert bench.post(path, {"slot": 1, "remove": True})[1]["second"] is None

    assert bench.post(path, {"slot": 0, "hz": VOICE_HZ, "mode": "wfm"})[0] == 200
    with closing(http.client.HTTPConnection("127.0.0.1", bench.port, timeout=10)) as link:
        link.request("GET", "/v1/radios/a/sound", headers={"X-Airsweeper-Viewer": "1"})
        reply = link.getresponse()
        assert reply.status == 200
        header = reply.read(44)
        assert header[:4] == b"RIFF"
        assert int.from_bytes(header[22:24], "little") == 1
        assert int.from_bytes(header[24:28], "little") == 48_000
        audio = np.frombuffer(reply.read(13_440), "<i2")[1920:].astype(np.int32)
        assert np.ptp(audio) > 500
        peak = np.argmax(np.abs(np.fft.rfft(audio * np.hanning(len(audio)))))
        assert abs(peak * 48000 / len(audio) - 1000) <= 10


def test_binary_waterfall(bench: Bench) -> None:
    bench.start()
    code, tuned = bench.post("/radios/a/tune", {"slot": 0, "hz": VOICE_HZ, "mode": "nfm"})
    assert code == 200
    with closing(http.client.HTTPConnection("127.0.0.1", bench.port, timeout=10)) as link:
        link.request("GET", "/v1/radios/a/waterfall", headers={"X-Airsweeper-Viewer": "1"})
        reply = link.getresponse()
        assert reply.status == 200
        rows = []
        for _ in range(17):
            size = int.from_bytes(reply.read(4), "little")
            rows.append((time.monotonic(), decode_frame(reply.read(size))))
        assert rows[-1][0] - rows[0][0] <= 1.6
        assert all(b[1].sequence > a[1].sequence for a, b in pairwise(rows))
        last = rows[-1][1]
        assert last.centre_hz == tuned["centre_hz"]
        assert all(p >= m for p, m in zip(last.peak, last.mean, strict=True))
        assert last.peak != last.mean
    code, result = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "am", "width_hz": 8000})
    assert code == 200 and result["width_hz"] == 8000


def test_sound_and_spectrum_are_of_the_chosen_channel(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    with Events(bench.port, "/v1/radios/a/events") as events:
        [(_, seen), *_] = until(lambda: events.of("spectrum"), what="a spectrum")
    db = np.array(seen["db"])
    mean = np.array(seen["mean"])
    assert mean.shape == db.shape and (mean <= db).all()
    step = (seen["high_hz"] - seen["low_hz"]) / len(db)
    strongest = seen["low_hz"] + step * int(np.argmax(db))
    assert abs(strongest - VOICE_HZ) < 5_000
    with closing(http.client.HTTPConnection("127.0.0.1", bench.port, timeout=20)) as link:
        link.request("GET", "/v1/radios/a/sound", headers={"X-Airsweeper-Viewer": "1"})
        reply = link.getresponse()
        head = reply.read(44)
        rate = int.from_bytes(head[24:28], "little")
        sound = np.frombuffer(reply.read(4 * rate), "<i2")[rate // 2 :]
    power = np.abs(np.fft.rfft(sound * np.hanning(len(sound))))
    assert abs(np.argmax(power) * rate / len(sound) - 1000) < 5


def test_nobody_listening_gives_the_radio_back(bench: Bench) -> None:
    bench.idle = 1
    bench.settings()
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 3)
    assert bench.ended(name)["state"] == "complete", "nobody has to watch a recording"
    until(lambda: bench.radio("a")["state"] == "free", what="giving the radio back")


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_a_restart_forgets_no_recording(bench: Bench, how: signal.Signals) -> None:
    service = bench.start()
    bench.tune("a", VOICE_HZ)
    done = bench.begin("a", 1)
    assert bench.ended(done)["state"] == "complete"
    name = bench.begin("a", 30)
    bench.recorded(name, 0.5)
    empty = None
    if how == signal.SIGKILL:  # and one that gets no samples at all
        bench.tune("b", VOICE_HZ)
        # Tune can answer before the listening driver starts. Only the next
        # capture, for the recording, should see the fault at start-up.
        with Events(bench.port, "/v1/radios/b/events") as events:
            until(lambda: events.of("spectrum"), what="samples from b")
        bench.fault("made-up-2", "late")
        empty = bench.begin("b", 30)
    service.send_signal(how)
    service.wait(20)
    if empty:
        bench.fault("made-up-2")
    bench.start()
    one = bench.recording(name)
    assert one["state"] == "partial"
    assert one["reason"] == (
        "the live service was restarted"
        if how == signal.SIGKILL
        else "the live service was stopped"
    )
    assert 0.5 <= one["recorded_s"] < 30
    assert bench.recording(done)["state"] == "complete"
    assert [p["name"] for p in one["processing"]] == [name]
    if empty:
        lost = bench.recording(empty)
        assert (lost["state"], lost["recorded_s"], lost["parts"]) == ("failed", 0, [])
    bench.tune("a", VOICE_HZ)


def test_a_lost_radio_ends_the_recording_and_can_come_back(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 30)
    bench.recorded(name, 0.5)
    bench.fault("made-up-1", "unplug")
    one = bench.ended(name)
    assert (one["state"], one["reason"]) == ("partial", "the radio stopped giving samples")
    assert one["dropped"] is None, "nobody counted the samples"
    until(lambda: bench.radio("a")["state"] == "fault", what="the fault")
    bench.fault("made-up-1")
    bench.tune("a", VOICE_HZ)


def test_a_radio_lost_during_the_space_check_refuses_the_recording(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("AIRSWEEPER_LOCKS", "SIMULATED"):
        monkeypatch.setenv(key, bench.env[key])
    app = create_app(bench.folder, load(bench.folder.config), RADIO_COMMAND)
    with TestClient(app, base_url="http://localhost", headers={"X-Airsweeper-Viewer": "1"}) as page:
        tuned = page.post("/v1/radios/a/tune", json={"hz": VOICE_HZ, "mode": "nfm"})
        assert tuned.status_code == 200

        def slow_disk(folder: Folder) -> int:
            bench.fault("made-up-1", "unplug")
            until(
                lambda: page.get("/v1/status").json()["radios"][0]["state"] == "fault",
                what="the radio being lost during the space check",
            )
            return 10**12

        monkeypatch.setattr(Folder, "free", slow_disk)
        reply = page.post("/v1/radios/a/record", json={"seconds": 30})
        assert (reply.status_code, reply.json()["error"]["code"]) == (409, "fault")
        assert page.get("/v1/status").json()["recordings"] == []


def test_a_full_disk_keeps_what_was_recorded(bench: Bench) -> None:
    bench.env["SIMULATED_FILE_LIMIT"] = str(RATE * 4 + 2)  # one second, and half a sample
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 10)
    one = bench.ended(name)
    assert one["state"] == "partial"
    assert "disk" in one["reason"]
    assert one["recorded_s"] == 1.0
    assert bench.radio("a")["state"] == "listening"


def test_a_recording_stops_before_the_plan_runs_out_of_room(bench: Bench) -> None:
    path = bench.folder.config
    text = path.read_text().replace("gain = 0.0", f"gain = 0.0\nrate_hz = {RATE}")
    # four minutes on each of two radios are 0.49 GB, and this recording is 0.03 GB
    path.write_text(text.replace("[live]", "limit_gb = 0.55\n[live]"))
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 30)
    bench.recorded(name, 0.5)
    with (bench.folder.recordings / "something-else").open("wb") as other:
        other.truncate(100_000_000)
    one = bench.ended(name)
    assert one["state"] == "partial"
    assert one["reason"].startswith("the disk is nearly full")


def test_a_program_without_the_lock_keeps_the_radio_that_it_has(bench: Bench) -> None:
    """Such as a recording command that was installed before there was a lock."""
    bench.start()
    with (bench.root / "usb" / "made-up-1.usb").open("a") as older:
        fcntl.flock(older, fcntl.LOCK_EX)
        code, found = bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
        assert (code, found["error"]["code"]) == (409, "fault")
        assert "the radio is busy" in found["error"]["message"]
        assert bench.radio("a")["state"] == "fault"
    bench.tune("a", VOICE_HZ)


@pytest.mark.parametrize(("limit", "code"), [(0.9, 409), (1.1, 201)])
def test_the_room_for_a_plan_is_at_the_rate_of_the_plan(
    bench: Bench, limit: float, code: int
) -> None:
    """A plan records at the best rate and a live user at the lowest, here a quarter of it."""
    bench.env["SIMULATED_BEST_RATE"] = str(4 * RATE)
    path = bench.folder.config
    text = path.read_text().replace("[live]", f"limit_gb = {limit}\n[live]")
    text = text.replace('labels = ["a", "b"]', 'labels = ["a"]')
    before, _, rest = text.partition('[[radio]]\nlabel = "b"')
    path.write_text(before + rest[rest.index("[[pass]]") :])
    bench.start()
    assert bench.tune("a", VOICE_HZ)["rate_hz"] == RATE
    # four minutes at the planned rate are 0.98 GB, at the live rate 0.25 GB
    found = bench.post("/radios/a/record", {"seconds": 5})
    assert found[0] == code, found


def test_no_recording_starts_without_room_for_the_plan(bench: Bench) -> None:
    bench.reserve = 1e9
    bench.settings()
    bench.start()
    bench.tune("a", VOICE_HZ)
    code, found = bench.post("/radios/a/record", {"seconds": 5})
    assert (code, found["error"]["code"]) == (409, "no_room")
    assert not list(bench.folder.recordings.iterdir())


def test_a_busy_catalogue_holds_up_saving_not_capture(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    with closing(Catalogue(bench.folder.catalogue)) as writer, writer.transaction():
        name = bench.begin("a", 1)
        # The samples and metadata are complete, but the queue needs the writer lock.
        until((bench.folder.recordings / f"{name}.sigmf-meta").exists, what="the sidecar")
        with pytest.raises(AssertionError, match=f"state=saving, data_bytes={4 * RATE}"):
            bench.ended(name, seconds=0)
    one = bench.ended(name)
    assert one["state"] == "complete"
    assert one["processing"] == [{"name": name, "state": "ready"}]


def test_a_busy_catalogue_keeps_the_captured_duration_visible(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    with closing(Catalogue(bench.folder.catalogue)) as writer, writer.transaction():
        name = bench.begin("a", 2)
        data = bench.folder.recordings / f"{name}.sigmf-data"
        meta = bench.folder.recordings / f"{name}.sigmf-meta"
        until(meta.exists, what="the captured samples and metadata")
        captured = data.read_bytes(), meta.read_bytes()
        assert read_meta(meta).samples == 2 * RATE
        waiting = bench.recording(name)
        assert waiting["state"] == "saving"
        assert waiting["recorded_s"] == 2
        assert "catalogue" in waiting["save_note"] and "retry" in waiting["save_note"]
        assert not waiting["processing"]
        [recent] = bench.get("/status")[1]["recordings"]
        assert recent["save_note"] == waiting["save_note"]
        assert (recent["state"], recent["recorded_s"]) == ("saving", 2)
    done = bench.ended(name)
    assert (done["state"], done["recorded_s"], done["reason"]) == ("complete", 2, "")
    assert not done.get("save_note")
    assert done["processing"] == [{"name": name, "state": "ready"}]
    assert (data.read_bytes(), meta.read_bytes()) == captured


def test_a_finished_recording_is_analysed_under_its_own_name(bench: Bench) -> None:
    bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 2)
    one = bench.ended(name)
    assert one["parts"] == [name]
    assert one["processing"] == [{"name": name, "state": "ready"}]
    analysis = bench.program(
        "analyse", "--once", "--data", str(bench.folder.root), module="airsweeper"
    )
    out = analysis.communicate(timeout=200)[0]
    assert analysis.returncode == 0, out
    assert bench.recording(name)["processing"] == [{"name": name, "state": "done"}]
    meta = read_meta(bench.folder.recordings / f"{name}.sigmf-meta")
    assert (meta.name, meta.pass_name, meta.samples) == (name, name, 2 * RATE)
    with closing(Catalogue(bench.folder.catalogue, readonly=True)) as catalogue:
        assert catalogue.count("ready", "a") == 0, "a plan would pause for these"


def test_only_the_viewer_is_answered(bench: Bench) -> None:
    bench.start()
    with closing(http.client.HTTPConnection("127.0.0.1", bench.port, timeout=10)) as link:
        link.request("GET", "/v1/status", headers={"Origin": "http://other.example"})
        assert link.getresponse().status == 403
    for body in ({"hz": True, "mode": "nfm"}, {"hz": VOICE_HZ}, {"hz": VOICE_HZ, "path": "/x"}):
        assert bench.post("/radios/a/tune", body)[0] == 400
    assert bench.post("/radios/a/tune", {"hz": VOICE_HZ, "mode": "wfm"})[0] == 409
    assert bench.post("/radios/c/tune", {"hz": VOICE_HZ, "mode": "nfm"})[0] == 404


def test_the_real_command_with_the_invented_radio(bench: Bench) -> None:
    """No part is replaced here: "airsweeper live" and the synthetic driver that the demo uses."""
    path = bench.folder.config
    path.write_text(path.read_text().replace("gain = 0.0", "gain = 0.0\nrate_hz = 250000"))
    bench.ready(bench.program("live", "--data", str(bench.folder.root), module="airsweeper"))
    bench.tune("a", 145_500_000)
    name = bench.begin("a", 2)
    assert bench.ended(name, 60)["state"] == "complete"
    meta = read_meta(bench.folder.recordings / f"{name}.sigmf-meta")
    assert (meta.samples, meta.synthetic) == (500_000, True)


def test_a_second_service_is_refused(bench: Bench) -> None:
    bench.start()
    second = bench.program("live", str(Path(bench.folder.root)))
    assert second.wait(30) != 0
    assert bench.get("/status")[0] == 200
