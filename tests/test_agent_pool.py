"""Use only invented receivers, including simulated removal and plan contention."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from airsweeper import cli, sigmf, sources
from airsweeper.config import Radio
from airsweeper.sources import SourceError, lock
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream
from tests import test_soapy

library = test_soapy.library


@pytest.fixture
def options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    (tmp_path / "config.toml").write_text(
        "".join(
            f'''[[radio]]
label = "{label}"
driver = "synthetic"
serial = "{label}"
rate_hz = 256000
'''
            for label in ("fixed", "first", "second")
        )
    )
    return ["agent", "--data", str(tmp_path), "--configured"]


def test_rate_specific_edges(
    options: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.live.test_continuous import Observed

    info = replace(Synthetic().describe(), rates=(256_000,), widths_hz=((256_000, 140_000),))
    monkeypatch.setattr(Synthetic, "describe", lambda self: info)
    radio = Radio("fixed", "synthetic", "fixed", rate_hz=256_000)
    held = lock.Live(radio)
    driver = sources.open_source(radio, live=held)
    live = Observed(radio, driver, held)
    try:
        first = live.tune({"hz": 100_000_000, "mode": "nfm"})
        assert first["usable_hz"] == 140_000
        assert lock.published(radio) == info
        centre = first["centre_hz"]
        assert live.tune({"hz": centre + 63_750, "mode": "nfm"})["centre_hz"] == centre
        assert live.tune({"hz": centre + 63_751, "mode": "nfm"})["centre_hz"] != centre
    finally:
        live._quiet()
        driver.close()

    args = [*options, "--radio", "fixed", "--centre-hz", "100000000", "--pinned"]
    assert cli.main([*args, "99950000", "100063751", "100000000"]) != 0
    assert "pinned channel outside usable bandwidth" in capsys.readouterr().err


def watchlist(folder: Path) -> list[str]:
    path = folder / "watch.toml"
    path.write_text(
        "".join(
            f'''[[tuner]]
label = "{label}"
antenna = "beam"
'''
            for label in ("fixed", "first", "second")
        )
        + """[[watch]]
centre_hz = 100000000
rate_hz = 256000
chunks = 2
antenna = "beam"
gain = 7
"""
    )
    return ["--roving", str(path)]


@pytest.mark.parametrize("by_rate", [True, False], ids=["rate", "coverage"])
def test_dispatch_matches_tuning(options: list[str], tmp_path: Path, by_rate: bool) -> None:
    """An unsuitable first watch must not rule out the receiver for the second."""
    radios = []
    tuners = []
    watches = []
    expected = []
    for i, label in enumerate(("first", "second")):
        centre = 100_000_000 + i * 10_000
        rate = 256_000 if not by_rate or not i else 128_000
        radios.append(
            f'[[radio]]\nlabel = "{label}"\ndriver = "synthetic"\nserial = "{label}"\nrate_hz = {rate}\n'
        )
        if not by_rate:
            radios.append(f"low_hz = {centre - 4000}\nhigh_hz = {centre + 4000}\n")
        tuners.append(f'[[tuner]]\nlabel = "{label}"\nantenna = "beam"\n')
        watches.append(f"[[watch]]\ncentre_hz = {centre}\nrate_hz = {rate}\nchunks = 2\n")
        expected.append((label, centre, rate))
    (tmp_path / "config.toml").write_text("".join(radios))
    plan = tmp_path / "mixed.toml"
    plan.write_text("".join(tuners + watches[::-1]))
    assert cli.main([*options, "--roving", str(plan)]) == 0
    clips = [sigmf.read_meta(p) for p in (tmp_path / "recordings").glob("*.sigmf-meta")]
    assert sorted((m.radio, m.centre_hz, m.rate_hz) for m in clips) == expected


def test_inventory_rechecks_presence(
    options: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = {"first"}

    def driver(radio: Radio) -> Synthetic:
        if radio.label in missing:
            raise SourceError("removed")
        return Synthetic()

    monkeypatch.setattr(sources, "_driver", driver)
    assert cli.main([*options, "--discover"]) == 0
    state = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert state[1] == {"radio": "first", "offline": True}
    missing.clear()
    assert cli.main([*options, "--discover"]) == 0
    state = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert state[1]["radio"] == "first" and state[1]["streaming"]


def test_hybrid_pass_uses_distinct_claims(
    options: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def driver(radio: Radio) -> Synthetic:
        if radio.label == "first":
            raise SourceError("unplugged")
        return Synthetic(SyntheticStream(100_001_000, chunk_samples=5003))

    monkeypatch.setattr(sources, "_driver", driver)
    assert (
        cli.main(
            [
                *options,
                "--radio",
                "fixed",
                "--pinned",
                "99950000",
                "100050000",
                "100001000",
                "--chunks",
                "4",
                *watchlist(tmp_path),
            ]
        )
        == 0
    )
    clips = [sigmf.read_meta(p) for p in (tmp_path / "recordings").glob("*.sigmf-meta")]
    assert sorted((m.radio, m.samples, m.gain) for m in clips) == [
        ("fixed", 2502, 0),
        ("second", 10006, 7),
    ]
    assert all(m.synthetic for m in clips)
    for label in ("fixed", "first", "second"):
        lock.Live(Radio(label, "synthetic", label)).close()


def test_roving_respects_existing_claims(options: list[str], tmp_path: Path) -> None:
    held = lock.Live(Radio("fixed", "synthetic", "fixed"))
    planned = lock.Planned(Radio("first", "synthetic", "first"))
    try:
        assert cli.main([*options, *watchlist(tmp_path)]) == 0
        (path,) = (tmp_path / "recordings").glob("*.sigmf-meta")
        assert sigmf.read_meta(path).radio == "second"
        assert not held.wanted()
    finally:
        planned.close()
        held.close()


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("mode", ["pinned", "live", "roving"])
def test_applied_gain_reaches_each_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from tests.live.test_continuous import Observed

    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    (tmp_path / "config.toml").write_text("""[[radio]]
label = "receiver"
driver = "soapy"
serial = "standin"
rate_hz = 2000000
gain = 12.8
""")
    if mode == "live":
        monkeypatch.setenv("TEST_SOAPY_FAULT", "timed-agc")
        radio = Radio("receiver", "soapy", serial="standin", rate_hz=2000000, agc=True)
        held = lock.Live(radio)
        driver = sources.open_source(radio, live=held)
        live = Observed(radio, driver, held)
        try:
            # The live holder offsets the RF centre from the NFM channel.
            # The C stand-in accepts only a 50.05 MHz centre.
            facts = live.tune({"hz": 49_851_562, "mode": "nfm", "gain": 12})
            assert facts["gain"] == 17.5
            assert live.stream is not None
            for _ in range(100):
                live._turn()
                if live.stream.bytes:
                    break
            assert live.stream.bytes > 0
        finally:
            live._quiet()
            driver.close()
        return
    args = ["agent", "--data", str(tmp_path), "--configured"]
    if mode == "pinned":
        args += [
            "--radio",
            "receiver",
            "--centre-hz",
            "50050000",
            "--pinned",
            "50000000",
            "50100000",
            "50050000",
            "--chunks",
            "2",
        ]
    else:
        plan = tmp_path / "watch.toml"
        plan.write_text("""[[tuner]]
label = "receiver"
antenna = "beam"
[[watch]]
centre_hz = 50050000
rate_hz = 2000000
chunks = 2
""")
        args += ["--roving", str(plan)]
    assert cli.main(args) == 0, "applied gain must not be mistaken for an IQ gap"
    (path,) = (tmp_path / "recordings").glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert (meta.radio, meta.gain) == ("receiver", 13)


@pytest.mark.usefixtures("library")
def test_configured_session_reaches_soapy_standin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    (tmp_path / "config.toml").write_text("""[[radio]]
label = "receiver"
driver = "soapy"
serial = "standin"
rate_hz = 2000000
gain = 12.0
""")
    args = [
        "agent",
        "--data",
        str(tmp_path),
        "--configured",
        "--radio",
        "receiver",
        "--centre-hz",
        "50050000",
        "--pinned",
        "50000000",
        "50100000",
        "50050000",
        "--chunks",
        "2",
    ]
    assert cli.main(args) == 0
    (path,) = (tmp_path / "recordings").glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert (meta.radio, meta.synthetic, meta.gain) == ("receiver", False, 12)
    assert meta.samples > 0 and meta.rate_hz == 32000
    assert "standin" not in path.read_text()


def test_no_implicit_radio_access(options: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(radio: Radio) -> Synthetic:
        pytest.fail("must not open a receiver")

    monkeypatch.setattr(sources, "_driver", unexpected)
    assert cli.main(options) != 0
    assert cli.main([*options, "--radio", "missing"]) != 0
    with pytest.raises(SystemExit):
        cli.main(options[:-1])
