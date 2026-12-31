"""Operate the real paired CLI via HTTP with a receive-only driver stand-in."""

from pathlib import Path

import pytest

from airsweeper import duo_control
from airsweeper.cli import main
from airsweeper.sigmf import read_meta
from tests.test_sdrplay import play
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["play", "world"]
FLEET = "/api/v1/operations/radios"
CHANGE = "/api/v1/operations/duo"


def test_switch_visits(world: World, play, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = world.browser()
    monkeypatch.delenv("AIRSWEEPER_DUO_CONTROL", raising=False)
    assert "duo" not in client.get(FLEET).json()
    assert client.post(CHANGE, json={}).status_code == 403
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    monkeypatch.setenv("AIRSWEEPER_DUO_CONTROL", str(control))
    monkeypatch.setenv("TEST_DUO", "1")
    monkeypatch.setenv("TEST_FIXED", "1")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    single = tmp_path / "solo.toml"
    pair = tmp_path / "duo.toml"
    out = tmp_path / "slices"
    for mode, path in [("ST", single), ("DT", pair)]:
        path.write_text(
            """[[pass]]
name = "sweep"
ranges_mhz = [[50.0,50.1]]
seconds = 0.1
visits = 4
"""
            + "".join(
                f'''[[radio]]
label = "example-{ch}"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
device_args = {{mode = "{mode}"}}
channel = {ch if mode == "DT" else 0}
gains = {{rfgr = {ch + 1}, ifgr = {ch + 30}}}
'''
                + (f'antenna = "{port}"\n' if mode == "ST" else "")
                for ch, port in enumerate(("RX", "RX2"))
            )
        )
    rename = Path.rename
    visits = []

    def finished(path, target):
        result = rename(path, target)
        if target.parent == out:
            state = client.get(FLEET).json()["duo"]
            assert "example" not in str(state)
            visits.append(state["started"])
            mode = ["second", "first", "shared", "fixed"][len(visits) - 1]
            change = {"revision": state["revision"], "mode": mode}
            assert client.post(CHANGE, json=change | {"mode": "other"}).status_code == 400
            assert client.post(CHANGE, json=change).status_code == (
                409 if len(visits) == 4 else 200
            )
            assert client.post(CHANGE, json=change).status_code == 409
        return result

    # Issue each request after publication, before the CLI starts the next visit.
    monkeypatch.setattr(Path, "rename", finished)
    assert (
        main(
            [
                "record-duo",
                "--data",
                str(tmp_path),
                "--config",
                str(pair),
                "--out",
                str(out),
                "--pass",
                "sweep",
                "--fixed-hz",
                "50050000",
                "--control-dir",
                str(control),
                "--single-config",
                str(single),
            ]
        )
        == 0
    )
    assert visits == ["fixed", "second", "first", "shared"]
    assert client.get(FLEET).json()["duo"] is None
    metas = []
    for m in map(read_meta, out.glob("*/*.sigmf-meta")):
        assert m.rf_chain and m.rf_chain["bias_t"] is False
        metas.append((m.visit, m.radio, m.rf_chain["channel"], m.rf_chain.get("antenna")))
    assert sorted(metas) == [
        (0, "example-0", 0, None),
        (0, "example-1", 1, None),
        (1, "example-1", 0, "RX2"),
        (2, "example-0", 0, "RX"),
        (3, "example-0", 0, None),
        (3, "example-1", 1, None),
    ]


def test_replacement_and_missing_fixed_profile(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "control"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("AIRSWEEPER_DUO_CONTROL", str(folder))
    client = world.browser()
    with duo_control.session(folder, fixed=True, last=False):
        old = client.get(FLEET).json()["duo"]
    with duo_control.session(folder, fixed=False, last=False):
        with (
            pytest.raises(OSError, match="already in use"),
            duo_control.session(folder, fixed=True, last=False),
        ):
            pytest.fail("second recorder should not start")
        state = client.get(FLEET).json()["duo"]
        assert not state["fixed"]
        for revision, mode in [(old["revision"], "second"), (state["revision"], "fixed")]:
            assert client.post(CHANGE, json={"revision": revision, "mode": mode}).status_code == 409
        assert duo_control.start_visit(folder, last=True) == "shared"
