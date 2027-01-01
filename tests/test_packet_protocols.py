"""Packet metadata through the CLI, harvest, telemetry and viewer without receiving data."""

import re
import subprocess
import sys

import pytest

from airsweeper import cli, diagnostics, listen_devices, listen_readers, telemetry
from airsweeper.harvest import decode, readers
from airsweeper.packet_protocols import PacketProtocol, registration
from airsweeper.viewer import fields
from airsweeper.viewer.api import packets
from tests import test_telemetry

receiver = test_telemetry.receiver


def test_ax25_registration_matches_existing_entry_points(capsys):
    pilot = registration()
    mode = "ax25"
    assert pilot.readers[mode] == listen_readers.PACKET_READERS[mode] == "listen_packet"
    assert mode in pilot.narrow_modes and mode in listen_readers.NARROW_MODES
    assert mode not in listen_devices.DEVICES
    assert all(mode not in rates for rates in pilot.device_families.values())
    group = "packet and signalling"
    assert mode in pilot.cli_groups[group]
    assert cli.main(["listen", "modes"]) == 0
    listing = capsys.readouterr().out
    assert listing.split().count(mode) == 1
    section = re.search(rf"^{group}:\n((?:  .+\n)+)", listing, re.MULTILINE)
    assert section and mode in section[1].split()
    assert "packet-ax25" in pilot.harvest_packets and "packet-ax25" in decode.PACKETS
    assert decode.reader_version("packet-ax25") == listen_readers.reader(mode).VERSION
    assert mode in pilot.decoder_labels
    assert telemetry._decoder(mode, telemetry._DECODERS) == mode
    assert pilot.named_fields[mode] == fields.NAMED[mode]
    assert mode in pilot.ax25_modes and mode in packets._AX25 and mode in packets._TYPES


def test_ais_registration_reaches_listen_harvest_and_viewer(capsys, receiver):
    assert cli.main(["listen", "modes"]) == 0
    assert capsys.readouterr().out.split().count("ais") == 1, "AIS missing from listen modes"
    assert readers.selection(False)["ais"] == ["ais", "packet-ais"]
    assert listen_readers.PACKET_READERS["ais"] == "listen_ais"
    assert "ais" not in listen_devices.DEVICES
    assert decode.reader_version("packet-ais") == listen_readers.reader("ais").VERSION
    assert {"message_type", "mmsi", "callsign"} <= set(fields.NAMED["ais"])
    assert "ais" in packets._TYPES and "ais" not in packets._AX25
    assert diagnostics.init("listen")
    try:
        job = telemetry.start()
        job.stage("decode", 0.1, "ais")
        job.finish()
    finally:
        telemetry.shutdown()
    _, spans, _ = test_telemetry.signals(receiver)
    assert any(
        attr.key == "radio.decoder" and attr.value.string_value == "ais"
        for span in spans
        for attr in span.attributes
    )


def test_ais_harvest_inputs_are_scoped_to_the_reader():
    paths = {"listen_ais.py", "detectors/hdlc.py"}
    assert paths <= decode.reader_inputs("packet-ais", paths)
    assert not paths & decode.reader_inputs("observe", paths)
    assert decode.reader_minimum_rate("packet-ais", 48_000) >= 24_000
    assert decode.reader_context("packet-ais").owns_overlap


@pytest.mark.parametrize(
    ("mode", "module", "field"),
    [("navtex", "listen_navtex", "b1_station"), ("mains-energy", "listen_mains", "frequency_hz")],
)
def test_seaenergy_packet_registration(capsys, mode, module, field):
    assert cli.main(["listen", "modes"]) == 0
    assert capsys.readouterr().out.split().count(mode) == 1
    assert readers.BY_TYPE[mode] == ("packet-" + mode,)
    assert listen_readers.PACKET_READERS[mode] == module
    assert decode.reader_version("packet-" + mode) == listen_readers.reader(mode).VERSION
    assert decode.reader_context("packet-" + mode).owns_overlap
    assert mode in registration().packet_types and field in fields.NAMED[mode]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("reader", "paths"),
    [
        ("packet-navtex", {"listen_navtex.py", "detectors/navtex.py", "detectors/hdlc.py"}),
        ("packet-mains-energy", {"listen_mains.py", "detectors/mains.py"}),
        ("dvbt2-l1", {"harvest/signalling.py", "dvbt2_l1.py", "dvbt2_p1.py", "dvbt2_fec.py"}),
    ],
)
def test_seaenergy_reader_fingerprints_include_helpers(reader, paths):
    assert paths <= decode.reader_inputs(reader, paths)
    assert not paths & decode.reader_inputs("observe", paths)
    assert reader in decode.EXTRA
    assert "dvbt2-l1" in readers.selection(False)["dvb-t2"]


def test_discovery_advertises_only_available_declarations():
    # Discovery runs at import. Start clean so the invented modes cannot leak to other tests.
    program = """
import sys
from airsweeper import packet_protocols as packets

packets.PROTOCOLS += (
    packets.PacketProtocol('example', 'packet', narrow=True),
    packets.PacketProtocol('absent', 'not_installed', narrow=True),
)
from airsweeper import cli, listen_readers

assert 'airsweeper.listen_packet' not in sys.modules
assert 'absent' not in listen_readers.PACKET_READERS
assert listen_readers.reader('example') is listen_readers.reader('ax25')
raise SystemExit(cli.main(['listen', 'modes']))
"""
    listing = subprocess.check_output([sys.executable, "-c", program], text=True, timeout=20)
    assert listing.split().count("example") == 1
    assert listing.split().count("ax25") == 1
    assert "absent" not in listing.split()


def test_one_device_declaration_reaches_consumers(receiver):
    program = """
from airsweeper import packet_protocols as packets
packets.PROTOCOLS += (
    packets.PacketProtocol('example', 'packet', narrow=True, device_rate=48000,
                           named_fields=('speed',), ax25_routes=True),
    packets.PacketProtocol('absent', 'not_installed', narrow=False, device_rate=24000),
)
from airsweeper import cli, diagnostics, listen_devices, listen_readers, telemetry
from airsweeper.harvest import decode
from airsweeper.viewer import fields
from airsweeper.viewer.api import packets as viewer_packets

assert listen_devices.DEVICES['example'] == ('packet', 48000)
assert 'absent' not in listen_devices.DEVICES
assert listen_readers.reader('example') is listen_readers.reader('ax25')
assert 'example' in listen_readers.NARROW_MODES
assert 'packet-example' in decode.EXTRA
assert decode.reader_version('packet-example') == listen_readers.reader('example').VERSION
assert 'packet-absent' not in decode.EXTRA
assert fields.NAMED['example'] == ('speed',)
assert 'example' in viewer_packets._AX25 and 'example' in viewer_packets._TYPES
assert diagnostics.init('listen')
job = telemetry.start()
job.stage('decode', 0.1, 'example')
job.finish()
telemetry.shutdown()
raise SystemExit(cli.main(['listen', 'modes']))
"""
    listing = subprocess.check_output([sys.executable, "-c", program], text=True, timeout=20)
    assert listing.split().count("example") == 1
    assert "absent" not in listing.split()
    _, spans, _ = test_telemetry.signals(receiver)
    assert any(
        attr.key == "radio.decoder" and attr.value.string_value == "example"
        for span in spans
        for attr in span.attributes
    )


def test_one_device_declaration_supplies_all_views_without_global_registration():
    protocol = PacketProtocol(
        "example", "invented", narrow=True, device_rate=48000, named_fields=("speed",)
    )
    result = registration((protocol,))
    assert result.readers == {"example": "listen_invented"}
    assert result.narrow_modes == ["example"]
    assert result.device_families == {"invented": {"example": 48000}}
    assert result.cli_groups == {"invented": ["example"]}
    assert result.harvest_packets == {"packet-example"}
    assert result.decoder_labels == {"example"}
    assert result.named_fields == {"example": ("speed",)}
    assert not result.ax25_modes
    assert "example" not in registration().readers


def test_reject_ambiguous_or_unreachable_packet_modes():
    first = PacketProtocol("example", "one", narrow=True)
    with pytest.raises(ValueError, match="duplicate packet mode: example"):
        registration((first, PacketProtocol("example", "two", narrow=True)))
    with pytest.raises(ValueError, match="no listen path for example"):
        registration((PacketProtocol("example", "one", narrow=False),))
    with pytest.raises(ValueError, match="invalid device rate for example"):
        registration((PacketProtocol("example", "one", narrow=False, device_rate=0),))


@pytest.mark.parametrize("mode", ["ffsk-3b28", "lj1200", "slowlink"])
def test_packet_view_enabled_for_clear_short_range_readers(mode):
    assert mode in registration().packet_types
    assert mode in packets._TYPES


def test_clear_broadcast_registration(capsys):
    from airsweeper.harvest import readers

    expected = {
        "ble-adv": ("ble", 4_000_000, ("pdu_type", "adva", "local_name")),
        "ieee802154": ("802154", 4_000_000, ("mac.source_pan", "mac.source", "mac.destination")),
        "dect": ("dect", 4_608_000, ("physical_mac_capabilities", "rfpi", "pari", "fpn")),
        "ermes": ("ermes", 50_000, ("country_code", "cycle", "subsequence")),
    }
    assert cli.main(["listen", "modes"]) == 0
    words = capsys.readouterr().out.split()
    assert all(words.count(mode) == 1 for mode in expected), (
        "Clear broadcast modes missing from listen"
    )
    sources = {f"listen_{family}.py" for family, _, _ in expected.values()}
    for mode, (family, rate, names) in expected.items():
        name = f"packet-{mode}"
        assert listen_devices.DEVICES[mode] == (family, rate)
        assert decode.reader_minimum_rate(name, rate) == rate
        assert readers.BY_TYPE[mode] == (name,)
        assert decode.reader_version(name) == listen_readers.reader(mode).VERSION
        assert mode in registration().decoder_labels
        assert set(names) <= set(fields.NAMED[mode]) & fields.KNOWN
        assert mode in packets._TYPES
        assert decode.reader_inputs(name, sources) & sources == {f"listen_{family}.py"}
    assert not decode.reader_inputs("packet-ax25", sources) & sources
    assert not decode.reader_inputs("packet-pocsag", sources) & sources
