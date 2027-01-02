"""Packet metadata for discovery without importing optional DSP.

listen_readers checks availability before publishing narrow modes to listen and the CLI.
"""

from dataclasses import dataclass, field

SONDE_IQ_RATE = 48_000


@dataclass(frozen=True)
class PacketProtocol:
    """One packet mode, with separate device and offline IQ paths."""

    mode: str
    family: str
    narrow: bool
    device_rate: int | None = None
    named_fields: tuple[str, ...] = ()
    ax25_routes: bool = False
    measured: bool = False
    packet_view: bool = True
    offline_rate: int | None = None


def _device(
    mode: str,
    family: str,
    rate: int,
    fields: str = "",
    *,
    narrow: bool = False,
    measured: bool = False,
    packet_view: bool = True,
) -> PacketProtocol:
    return PacketProtocol(
        mode,
        family,
        narrow,
        rate,
        tuple(fields.split()),
        measured=measured,
        packet_view=packet_view,
    )


_CLEAR_BROADCASTS = (
    _device(
        "ble-adv",
        "ble",
        4_000_000,
        "channel pdu_type adva tx_address_type manufacturer_id local_name tx_power_dbm",
    ),
    _device(
        "ieee802154",
        "802154",
        4_000_000,
        "mac.frame_type mac.version mac.sequence mac.source_pan mac.destination_pan mac.source mac.destination mac.security_level",
    ),
    _device(
        "dect",
        "dect",
        4_608_000,
        "ari_class rfpi pari emc eic poc fpn fps rpn physical_mac_capabilities higher_layer_capabilities multiframe_number",
    ),
    _device(
        "ermes",
        "ermes",
        50_000,
        "country_code operator_code paging_area zone batch cycle subsequence",
    ),
)
CLEAR_BROADCAST_RATES = {item.mode: item.device_rate for item in _CLEAR_BROADCASTS}


_AERO_DATA_FIELDS = """variant packet_type packet_name bit_rate direction channel_type
    aircraft_address mode registration flight flight_id ground_station label block_id ack more
    application latitude longitude altitude_m position_format time timestamp revision_number
    initial_seq_no_of_a2_31_partial initial_seq_no_of_a2_32_33_partial
    initial_seq_no_of_a2_34_partial initial_seq_no_of_a2_31_complete
    initial_seq_no_of_a2_32_33_complete initial_seq_no_of_a2_34_complete
    has_eirp_table_complete has_eirp_table_partial has_spot_beam_series aes_id ges_id q_no ref_no
    seq_no no_of_bytes_in_last_su incomplete payload_state payload_reason protected arinc622"""
_AERO_C_FIELDS = """variant packet_type packet_name bit_rate direction channel_type incomplete
    payload_state payload_reason protected"""


PROTOCOLS = (
    *_CLEAR_BROADCASTS,
    PacketProtocol(
        "pocsag",
        "paging",
        True,
        named_fields=("address", "corrected_bits", "function", "speed", "certainty"),
        packet_view=False,
    ),
    PacketProtocol(
        "flex", "paging", True, named_fields=("address", "service", "speed"), packet_view=False
    ),
    PacketProtocol("lj1200", "lj1200", True),
    PacketProtocol("slowlink", "slowlink", True),
    PacketProtocol(
        "pocsag-512-batch", "paging_batch", True, named_fields=("speed",), packet_view=False
    ),
    PacketProtocol(
        mode="ax25",
        family="packet",
        narrow=True,
        named_fields=("aprs", "destination", "path", "pid", "source", "speed"),
        ax25_routes=True,
    ),
    PacketProtocol(
        "il2p",
        "packet_fec",
        True,
        named_fields=("aprs", "destination", "path", "source", "speed", "pid"),
        ax25_routes=True,
    ),
    PacketProtocol("fx25", "packet_fec", True, ax25_routes=True),
    PacketProtocol(
        "ais",
        "ais",
        narrow=True,
        named_fields=(
            "message_type",
            "mmsi",
            "callsign",
            "ship_type",
            "aton_type",
            "heading",
            "draught",
        ),
    ),
    _device("sigfox", "sigfox", 250000),
    *(_device(mode, "sondes", 48000, packet_view=False) for mode in ("rs41", "dfm", "m10", "m20")),
    *(
        PacketProtocol(mode, "sonde_cli", False, packet_view=False, offline_rate=SONDE_IQ_RATE)
        for mode in ("imet4", "imet54", "lms6", "meisei")
    ),
    _device("lrpt", "space", 1000000, packet_view=False),
    _device("hrpt", "space", 6000000, packet_view=False),
    _device("orbcomm", "space", 48000, packet_view=False),
    _device("inmarsat-c", "space", 12000, packet_view=True),
    *(
        _device(mode, "space", 50000, _AERO_DATA_FIELDS, packet_view=True)
        for mode in (
            "inmarsat-aero-600",
            "inmarsat-aero-1200",
            "inmarsat-aero-10500",
        )
    ),
    _device("inmarsat-aero-8400", "space", 50000, _AERO_C_FIELDS, packet_view=True),
    _device("iridium", "space", 1000000, packet_view=False),
    _device("sat-telemetry", "space", 96000, packet_view=False),
    _device("beacon-406", "satellite", 48000, packet_view=False),
    _device("beacon-homing", "satellite", 48000, measured=True, packet_view=False),
    _device("msf60", "timebeacons", 4000, packet_view=False),
    _device("dcf77", "timebeacons", 4000, packet_view=False),
    _device("tdf162", "timebeacons", 4000, packet_view=False),
    _device("dgps", "dgps", 6400, packet_view=False),
    _device("fhss-23000", "srd", 100000, "symbol_rate variant"),
    _device("e9ca", "srd", 100000, "symbol_rate variant"),
    _device("cc-76800", "srd", 250000, "symbol_rate variant sync_word"),
    _device("cc-50000", "srd", 250000, "variant symbol_rate body_length sync_word"),
    _device("fsk-24100", "srd", 100000, "symbol_rate frame_bits sync"),
    _device("fsk-9600-crc8", "srd", 100000, "symbol_rate frame_bits sync"),
    _device("manchester-15625-crc10", "srd", 100000, "symbol_rate frame_bits sync"),
    _device("manchester-16000-crc8", "srd", 100000, "symbol_rate frame_bits sync"),
    _device("si443x", "srd", 250000, "symbol_rate variant"),
    _device("paired-fsk", "srd", 250000, "symbol_rate variant"),
    _device("paired-2400", "srd", 250000, "symbol_rate variant"),
    _device("v23-kermit", "srd", 48000, "symbol_rate variant", narrow=True),
    _device("manchester-7812", "srd", 250000, "symbol_rate variant"),
    _device("repeated-ppm", "pulses", 250000, measured=True, packet_view=False),
    _device("fsk-30000", "pulses", 250000, measured=True, packet_view=False),
    _device("fsk-2504", "pulses", 500000, measured=True, packet_view=False),
    _device("polled-20000", "pulses", 100000, measured=True, packet_view=False),
    _device("pulse-12", "pulse_train", 25000, measured=True, packet_view=False),
    _device("ffsk-3b28", "ffsk_sync", 24000, measured=True),
    _device(
        "lora",
        "mesh",
        500000,
        "factor payload_checked payload_crc_present profile_hint symbol_rate sync",
    ),
    _device("lorawan", "mesh", 500000),
    _device("meshtastic", "mesh", 500000),
    _device("meshcore", "mesh", 250000),
    _device("qam-10000", "qam_packet", 25000, measured=True, packet_view=False),
    _device("enocean", "enocean", 500000),
    _device(
        "mbus-2400",
        "meters",
        48000,
        "address manufacturer medium symbol_rate variant version",
        narrow=True,
    ),
    _device(
        "mbus-n-b",
        "meters",
        48000,
        "address ci manufacturer medium symbol_rate variant version",
        narrow=True,
    ),
    _device("wmbus", "meters", 500000),
    _device("knx-rf", "meters", 500000),
    _device("wize-ld1200", "meters", 48000, narrow=True),
    _device("zigbee-subghz", "meters", 500000, "symbol_rate"),
    _device("telemetry-crc8", "sensors", 150000, "symbol_rate"),
    _device("toyota-tpms", "sensors", 500000, "id model status", packet_view=False),
    _device(
        "sensor-rtl433",
        "sensors",
        1000000,
        "model id status subtype action network channel battery_ok",
        packet_view=False,
    ),
    _device("tyre-rtl433", "sensors", 1000000, "id model status brand", packet_view=False),
    _device("eurochron", "sensors", 250000, measured=True, packet_view=False),
    _device("beacon-406-sgb", "sgb", 153600, packet_view=False),
    _device("ads-b", "modes", 4_000_000, packet_view=False),
    _device("mode-s", "modes", 4_000_000, packet_view=False),
    _device("uat", "uat", 2_500_000, packet_view=False),
    _device(
        "mains-energy",
        "mains",
        500000,
        "device_type frame_type frame_length voltage_v voltage_1_v voltage_2_v voltage_3_v frequency_hz",
    ),
    _device("ramses2", "home", 500000, "opcode symbol_rate variant"),
    _device("zwave", "home", 250000),
    _device("x3d", "home", 500000, "action id model network subtype"),
    PacketProtocol("dsc-vhf", "dsc", narrow=True, packet_view=False),
    PacketProtocol("dsc-mf", "dsc", narrow=True, packet_view=False),
    PacketProtocol(
        "navtex", "navtex", narrow=True, named_fields=("b1_station", "b2_subject", "serial")
    ),
    PacketProtocol("acars", "acars", narrow=True, packet_view=False),
    PacketProtocol("vdl2", "vdlreader", narrow=True, packet_view=False),
)


@dataclass
class PacketRegistration:
    """Fresh contributions to the existing tables, not replacements for unrelated modes."""

    readers: dict[str, str] = field(default_factory=dict)
    narrow_modes: list[str] = field(default_factory=list)
    device_families: dict[str, dict[str, int]] = field(default_factory=dict)
    offline_rates: dict[str, int] = field(default_factory=dict)
    cli_groups: dict[str, list[str]] = field(default_factory=dict)
    harvest_packets: set[str] = field(default_factory=set)
    decoder_labels: set[str] = field(default_factory=set)
    named_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ax25_modes: list[str] = field(default_factory=list)
    measured: set[str] = field(default_factory=set)
    packet_types: list[str] = field(default_factory=list)

    @property
    def reader_families(self) -> dict[str, list[str]]:
        """Group modes for one availability check per optional module."""
        families: dict[str, list[str]] = {}
        for mode, module in self.readers.items():
            families.setdefault(module, []).append(mode)
        return families


def registration(protocols: tuple[PacketProtocol, ...] | None = None) -> PacketRegistration:
    """Project trusted declarations in discovery order. Never take labels from received data."""
    result = PacketRegistration()
    for protocol in PROTOCOLS if protocols is None else protocols:
        mode = protocol.mode
        if mode in result.readers:
            raise ValueError(f"duplicate packet mode: {mode}")
        result.readers[mode] = f"listen_{protocol.family}"
        if protocol.narrow:
            result.narrow_modes.append(mode)
        if protocol.offline_rate is not None:
            if protocol.offline_rate <= 0 or protocol.device_rate is not None or protocol.narrow:
                raise ValueError(f"invalid offline path for {mode}")
            group = "offline decoders"
            result.offline_rates[mode] = protocol.offline_rate
        elif protocol.device_rate is not None:
            if protocol.device_rate <= 0:
                raise ValueError(f"invalid device rate for {mode}")
            group = protocol.family
            result.device_families.setdefault(group, {})[mode] = protocol.device_rate
        elif protocol.narrow:
            group = "packet and signalling"
        else:
            raise ValueError(f"no listen path for {mode}")
        result.cli_groups.setdefault(group, []).append(mode)
        result.harvest_packets.add(f"packet-{mode}")
        result.decoder_labels.add(mode)
        if protocol.named_fields:
            result.named_fields[mode] = protocol.named_fields
        if protocol.measured:
            result.measured.add(mode)
        if protocol.packet_view:
            result.packet_types.append(mode)
        if protocol.ax25_routes:
            result.ax25_modes.append(mode)
    return result
