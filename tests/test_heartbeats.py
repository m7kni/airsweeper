"""Radio agent lifecycle with an invented source and a controlled receiver clock."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from airsweeper.heartbeats import Capabilities, Heartbeat, Registration
from airsweeper.sources.synthetic import Synthetic

START = datetime(2025, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
TIMEOUT = 5 * SECOND


def test_report_unplug_expiry_and_recovery() -> None:
    radio = Capabilities.from_radio(Synthetic().describe())
    agent = Registration.register((radio, radio), at=START, previous=None)
    assert asdict(agent.report)["slots"][0] == {
        "low_hz": 24_000_000,
        "high_hz": 1_766_000_000,
        "rates": (2_400_000,),
        "usable": 0.83,
    }
    assert agent.health(now=START, timeout=TIMEOUT) == "online"

    agent = agent.receive(Heartbeat(1, 2, (None, radio)), at=START + SECOND)
    assert agent.report.slots == (None, radio)
    assert agent.health(now=START + 5 * SECOND, timeout=TIMEOUT) == "degraded"
    assert agent.health(now=START + 6 * SECOND, timeout=TIMEOUT) == "offline"

    agent = agent.receive(Heartbeat(1, 3, ()), at=START + 7 * SECOND)
    assert agent.report.slots == ()
    assert agent.health(now=START + 7 * SECOND, timeout=TIMEOUT) == "degraded"
    agent = agent.receive(Heartbeat(1, 4, (radio,)), at=START + 8 * SECOND)
    assert agent.health(now=START + 8 * SECOND, timeout=TIMEOUT) == "online"


def test_restart_fences_off_previous_process() -> None:
    radio = Capabilities.from_radio(Synthetic().describe())
    old = Registration(Heartbeat(1, 88, (radio,)), START)
    new = Registration.register((), at=START + SECOND, previous=old)
    new = new.receive(Heartbeat(2, 1, (radio,)), at=START + 2 * SECOND)
    assert new.report.slots == (radio,)
    assert new.receive(Heartbeat(1, 89, ()), at=START + 3 * SECOND) == new


@pytest.mark.parametrize(("generation", "sequence"), [(1, 99), (2, 1), (2, 2), (3, 0)])
def test_late_or_unregistered_reports_never_revive_an_agent(generation: int, sequence: int) -> None:
    agent = Registration(Heartbeat(2, 2, (None,)), START)
    report = Heartbeat(generation, sequence, (Capabilities.from_radio(Synthetic().describe()),))
    result = agent.receive(report, at=START + TIMEOUT)
    assert result.report.slots == (None,)
    assert result.health(now=START + TIMEOUT, timeout=TIMEOUT) == "offline"


def test_receiver_clock_cannot_move_backwards() -> None:
    agent = Registration(Heartbeat(1, 0, (None,)), START)
    assert agent.receive(Heartbeat(1, 1, ()), at=START - SECOND) == agent
    assert agent.health(now=START - SECOND, timeout=TIMEOUT) == "offline"
    with pytest.raises(ValueError, match="UTC offset"):
        agent.receive(Heartbeat(1, 1, ()), at=START.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timeout"):
        agent.health(now=START, timeout=timedelta(0))


def test_invalid_capabilities_do_not_become_available() -> None:
    radio = Synthetic().describe()
    for invalid in (
        replace(radio, high_hz=radio.low_hz),
        replace(radio, usable=float("nan")),
        replace(radio, rates=()),
        replace(radio, rates=(100, -1)),
    ):
        with pytest.raises(ValueError, match=r"tuning range|usable fraction|sample rates"):
            Capabilities.from_radio(invalid)
