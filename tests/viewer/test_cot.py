"""The offline CoT formatter reads synthetic rows in the viewer's JSON export shape."""

import json
import socket
from xml.etree.ElementTree import fromstring

import pytest

from airsweeper import cli
from airsweeper.viewer.cot import format_event


def _item(protocol="aprs"):
    return {
        "key": "ab" * 32,
        "state": "present",
        "kind": "frame",
        "type": protocol,
        "checked": "passed",
        "encrypted": False,
        "call": None,
        "position": {
            "format": protocol,
            "latitude": 0,
            "longitude": -7 / 10**8,
            "altitude_m": 120,
            "time": "2025-01-01T11:59:30.125000Z",
            "sender": {"value": "invented sender"},
        },
        "time": "2025-01-01T11:59:31.000000Z",
        "recording": {"radio": "invented receiver", "setup": {"latitude": 8 / 10**3}},
        "fields": {"comment": "invented comment"},
        "raw_hex": "0123",
    }


@pytest.mark.parametrize(
    ("protocol", "cot_type"),
    [
        ("ads-b", "a-u-A"),
        ("aprs", "a-u"),
        ("rs41", "a-u-A"),
        ("dfm", "a-u-A"),
        ("m10", "a-u-A"),
        ("m20", "a-u-A"),
    ],
)
def test_public_positions_have_only_a_cot_point(protocol, cot_type):
    row = _item(protocol)
    packet = format_event(row)
    assert packet is not None
    event = fromstring(packet)
    assert event.tag == "event"
    uid = event.attrib.pop("uid")
    assert uid and uid != row["key"]
    assert event.attrib == {
        "version": "2.0",
        "type": cot_type,
        "how": "m",
        "time": "2025-01-01T11:59:30.125000Z",
        "start": "2025-01-01T11:59:30.125000Z",
        "stale": "2025-01-01T12:00:30.125000Z",
    }
    assert event.text is None
    [point] = event
    assert point.tag == "point" and point.text is None and point.tail is None and not list(point)
    assert point.attrib == {
        "lat": "0.00000000",
        "lon": "-0.00000007",
        "hae": "9999999",
        "ce": "9999999",
        "le": "9999999",
    }


def test_loopback_export_needs_separate_position_consent(tmp_path):
    config = tmp_path / "viewer.toml"
    path = tmp_path / "selection.json"
    rows = [_item("dmr"), _item() | {"kind": "message"}, _item() | {"encrypted": True}, _item()]
    path.write_text(json.dumps({"export": {"version": 1}, "items": rows}))
    args = ["viewer", "cot", str(path), "--config", str(config)]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(0.5)
        config.write_text(f"[viewer]\ncot_host='127.0.0.1'\ncot_port={listener.getsockname()[1]}\n")
        assert cli.main(args) != cli.OK
        with config.open("a") as file:
            file.write("cot_positions=true\n")
        assert cli.main(args) == cli.OK
        packet = listener.recv(4096)
        assert packet == format_event(_item()) and b"invented" not in packet
        with pytest.raises(TimeoutError):
            listener.recv(4096)


def test_moved_item_uses_the_current_observation_uid():
    row = _item()
    current = format_event(row)
    assert current is not None
    old_key = "12" * 32
    old = format_event(row | {"key": old_key})
    moved = format_event(row | {"state": "moved", "key": old_key, "moved_to": row["key"]})
    assert moved == current
    assert old is not None
    assert fromstring(old).get("uid") != fromstring(current).get("uid")


@pytest.mark.parametrize("protocol", ["dmr-lrrp", "flex", "unknown", "mode-s", "ax25", "APRS"])
def test_other_protocols_cannot_export_even_checked_coordinates(protocol):
    assert format_event(_item(protocol)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"state": "gone"},
        {"state": "moved", "moved_to": None},
        {"kind": "call"},
        {"kind": "message"},
        {"call": {"status": "clear"}},
        {"checked": "failed"},
        {"encrypted": True},
        {"encrypted": None},
        {"key": "invented sender"},
        {"position": None},
    ],
)
def test_public_protocol_does_not_override_disclosure_rules(change):
    assert format_event(_item() | change) is None


@pytest.mark.parametrize(
    "change",
    [
        {"format": "dstar-dprs"},
        {"latitude": None},
        {"latitude": True},
        {"latitude": -91},
        {"longitude": 181},
        {"longitude": float("inf")},
        {"latitude": float("nan")},
        {"longitude": "0"},
        {"time": "2025-01-01T11:59:30"},
        {"time": "not a timeZ"},
        {"time": "9999-12-31T23:59:30Z"},
    ],
)
def test_bad_position_is_not_exported(change):
    row = _item()
    row["position"].update(change)
    assert format_event(row) is None
