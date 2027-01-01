"""Register lookups from the protocol names that call and activity views hold."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from airsweeper import reference
from tests.test_reference import small
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["small", "world"]

PROTOCOLS = (
    ("nfm", "nfm-voice"),
    ("am", "am-voice"),
    ("airband-am", "am-voice"),
    ("nxdn48", "nxdn"),
    ("nxdn96", "nxdn"),
    ("p25", "p25-1"),
    ("p25p2", "p25-2"),
    ("tetra", "tetra-down"),
    ("mpt", "mpt1327"),
)


@pytest.mark.parametrize(("mode", "type_id"), PROTOCOLS)
def test_register_maps_voice_protocol_names(
    world: World,
    small: reference.Register,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    type_id: str,
) -> None:
    monkeypatch.setattr(
        reference, "_snapshot", lambda tables: small if tables.manifest.id == "uk" else None
    )
    reply = world.browser().get("/api/v1/register", params={"hz": 453_001_000, "type": mode})
    assert reply.status_code == 200, reply.text
    assert reply.json()["possible_users"] == [
        asdict(row) for row in small.possible_users(453_001_000, type_id)
    ]


def test_register_falls_back_to_frequency_for_unknown_protocol(
    world: World, small: reference.Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reference, "_snapshot", lambda tables: small if tables.manifest.id == "uk" else None
    )
    client = world.browser()
    unknown = client.get("/api/v1/register", params={"hz": 453_001_000, "type": "unknown-mode"})
    plain = client.get("/api/v1/register", params={"hz": 453_001_000})
    assert unknown.status_code == plain.status_code == 200
    assert unknown.json() == plain.json()
