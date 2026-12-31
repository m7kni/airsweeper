"""SDRplay live tuning through the service, guard and holder, without hardware."""

import sys
from collections.abc import Iterator

import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from airsweeper.config import load
from airsweeper.live.app import create_app
from airsweeper.sigmf import read_meta
from airsweeper.viewer.openapi import SCHEMAS
from tests.live.programs import Bench
from tests.live.waiting import until

TUNE = "/v1/radios/local/tune"
CHANNEL = {"hz": 100_000_000, "mode": "nfm", "slot": 0}


@pytest.fixture
def service(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", bench.env["AIRSWEEPER_LOCKS"])
    bench.folder.config.write_text("""[storage]
reserve_gb = 0
[live]
labels = ["local", "remote", "unknown"]
[[radio]]
label = "local"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
gains = { rfgr = 2, ifgr = 45 }
[[radio]]
label = "remote"
rate_hz = 2000000
driver = "sdrplay"
soapy_driver = "remote"
allowed_drivers = ["remote"]
device_args = { remote = "receiver.invalid", "remote:driver" = "sdrplay" }
agc = true
[[radio]]
label = "unknown"
rate_hz = 2000000
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
""")
    command = (sys.executable, "-m", "tests.live.play_receiver")
    app = create_app(bench.folder, load(bench.folder.config), command)
    with TestClient(app, base_url="http://localhost", headers={"X-Airsweeper-Viewer": "1"}) as page:
        yield page


@pytest.mark.parametrize("label", ["local", "remote"])
def test_refuse_overall_gain(service: TestClient, label: str) -> None:
    reply = service.post(f"/v1/radios/{label}/tune", json=CHANNEL | {"gain": 0})
    assert reply.status_code == 400, "numeric SDRplay gain must be refused before opening"
    assert "gains = { rfgr = 0, ifgr = 40 }" in reply.json()["error"]["message"]
    assert all(r["state"] == "free" for r in service.get("/v1/status").json()["radios"])


def test_live_adjustment_and_retune(service: TestClient) -> None:
    before = service.get("/v1/status").json()["radios"][0]
    assert before["initial_reductions"] == {"rfgr": 2, "ifgr": 45}
    assert "rfgr" not in before
    first = service.post(TUNE, json=CHANNEL).json()
    Draft202012Validator(SCHEMAS["LiveRadio"]).validate(first)
    assert (first["gain"], first["rfgr"], first["ifgr"]) == (None, 2, 45)
    assert {"step": 9, "db": 62} in first["rf_steps"]
    for bad in (
        {"rfgr": 1},
        {"ifgr": 20},
        {"rfgr": True, "ifgr": 40},
        *({"rfgr": 1, "ifgr": value} for value in [19, 59.1, 24.5, None]),
    ):
        assert service.post(TUNE, json=CHANNEL | bad).status_code == 400
    changed = service.post(TUNE, json=CHANNEL | {"rfgr": 9, "ifgr": 28}).json()
    assert (changed["rfgr"], changed["ifgr"]) == (9, 29)
    low = CHANNEL | {"hz": 50_000_000}
    refused = service.post(TUNE, json=low)
    assert refused.status_code == 409
    assert refused.json()["error"]["message"].endswith("Try RF step 0."), (
        "RF step advice needs a single full stop"
    )
    current = service.get("/v1/status").json()["radios"][0]
    assert (current["hz"], current["rfgr"], current["ifgr"]) == (100_000_000, 9, 29)
    moved = service.post(TUNE, json=low | {"rfgr": 6, "ifgr": 59}).json()
    assert moved["rf_steps"][-1] == {"step": 6, "db": 61}
    assert (moved["rfgr"], moved["ifgr"]) == (6, 59)
    assert service.post(TUNE, json=low | {"slot": 1}).status_code == 200
    assert service.post(TUNE, json=low | {"rfgr": 1, "ifgr": 20}).status_code == 409


def test_remote_if_agc(service: TestClient) -> None:
    path = "/v1/radios/remote/tune"
    assert service.post(path, json=CHANNEL | {"rfgr": 1, "ifgr": 40}).status_code == 400
    for step in (3, 5):
        tuned = service.post(path, json=CHANNEL | {"rfgr": step}).json()
        assert (tuned["rfgr"], tuned["ifgr"]) == (step, None)


def test_unknown_model(service: TestClient) -> None:
    path = "/v1/radios/unknown/tune"
    assert service.post(path, json=CHANNEL | {"rfgr": 1, "ifgr": 20}).status_code == 409
    assert service.get("/v1/status").json()["radios"][2]["state"] == "free"
    tuned = service.post(path, json=CHANNEL).json()
    assert tuned["rf_steps"] == [{"step": 0, "db": 0}]
    assert (tuned["rfgr"], tuned["ifgr"]) == (0, 40)


@pytest.mark.parametrize("label", ["local", "remote"])
def test_three_second_clip_finishes_without_stop(
    service: TestClient, bench: Bench, label: str
) -> None:
    radio = f"/v1/radios/{label}"
    assert service.post(f"{radio}/tune", json=CHANNEL).status_code == 200
    reply = service.post(f"{radio}/record", json={"seconds": 3})
    assert reply.status_code == 201, reply.text
    started = reply.json()["recording"]
    assert (started["seconds"], started["state"]) == (3, "running")
    path = f"/v1/recordings/{started['id']}"

    def finished() -> dict | None:
        current = service.get(path).json()["recording"]
        return None if current["state"] in {"running", "saving"} else current

    final = until(finished, seconds=15, what="automatic end of a three second clip")
    assert final and (final["state"], final["recorded_s"]) == ("complete", 3)
    assert final["began"] and final["ended"]
    meta = read_meta(bench.folder.recordings / f"{started['id']}.sigmf-meta")
    assert meta.samples == 6_000_000
    assert meta.rf_chain and meta.rf_chain["agc"] is (label == "remote")
    stopped = service.post(f"{path}/stop", json={}).json()["recording"]
    assert (stopped["state"], stopped["recorded_s"]) == ("complete", 3)


def test_recording_locks_and_keeps_applied_stages(service: TestClient, bench: Bench) -> None:
    assert service.post(TUNE, json=CHANNEL | {"gain": "auto"}).status_code == 200
    assert service.post(TUNE, json=CHANNEL | {"rfgr": 3, "ifgr": 28}).status_code == 200
    reply = service.post("/v1/radios/local/record", json={"seconds": 1})
    assert reply.status_code == 201, reply.text
    assert service.post(TUNE, json=CHANNEL | {"rfgr": 0, "ifgr": 40}).status_code == 409
    assert service.post(TUNE, json=CHANNEL | {"hz": 100_010_000}).status_code == 200
    name = reply.json()["recording"]["id"]
    path = bench.folder.recordings / f"{name}.sigmf-meta"
    until(path.exists, what="recorded SDRplay clip")
    meta = read_meta(path)
    assert meta.gain is None
    assert meta.rf_chain == {"gains": {"rfgr": 3, "ifgr": 29}, "agc": False}
