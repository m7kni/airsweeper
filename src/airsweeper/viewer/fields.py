"""Which fields of a decoder can be filtered, by type.

The search API publishes named fields by protocol and exact fields for the search box. Names
describe typed metadata, not payloads. "field.NAME" still reaches unlisted and nested fields.
"""

from __future__ import annotations

from airsweeper.packet_protocols import registration


def _names(text: str) -> tuple[str, ...]:
    return tuple(text.split())


_AX25 = _names("aprs destination path pid source speed")
_DSC = _names("variant category distress_nature channel position_utc")
_SONDE = _names("serial telemetry.id telemetry.frame telemetry.subtype")
_WEATHER = _names("satellite predicted_norad variant frames_in_run width height")
_P25 = _names("nac wacn system rfss site site_id channel talkgroup source destination duid opcode")
_AVIATION_MOTION = _names("speed_kmh course_deg heading_deg vertical_rate_fpm")
# The Mode S reader also emits these extended squitter fields. CPR fractions are wire values,
# not positions; advertise the interpreted surface motion, not the encoded fix or frame bytes.
_ADSB = (
    *_names(
        """icao callsign squawk df type_code altitude_ft altitude_m emitter_category
            surface_movement surface_angle_deg ifr_capable nac_v geo_minus_baro_ft emergency_status
            tcas_ara tcas_rac tcas_ra_terminated tcas_multiple_threat tcas_threat_type
            mcp_altitude_ft fms_altitude_ft qnh_hpa autopilot vnav_mode altitude_hold_mode
            approach_mode tcas_mode lnav_mode nac_p nic_baro sil adsb_version nic_a nic_c
            aircraft_length_m aircraft_width_m sil_supplement"""
    ),
    *_AVIATION_MOTION,
)
_PACKETS = registration().named_fields
_LORA_PHY = _PACKETS["lora"]
_DVBT = _names("mode guard code_rate cell blocks facts.mode facts.guard facts.code_rate facts.cell")

_EXTRA: dict[str, tuple[str, ...]] = {
    "dmr": _names(
        """kind colour variant service protected slot feature_set opcode site model network
            destination group source system version response manufacturer status action
            priority channel emergency privacy_evidence"""
    ),
    "tetra": _names(
        """variant slot air_interface_encryption location_area main_carrier colour_code
            corrected_bits mcc mnc key_id address_type encryption_mode"""
    ),
    "mpt": _names("variant category function ident1 prefix channel_low ident2 channel"),
    "nxdn-data": _names(
        """call_type destination opcode source variant cipher_type key_id ran function
            rf_channel encrypted status"""
    ),
    "ysf": _names("cm dt variant destination_id source_id source"),
    "dmr-lrrp": _names("colour destination group kind response slot source"),
    "dcs": _names("dcs_code"),
    # Aircraft, maritime and navigation reports.
    "ads-b": _ADSB,
    "mode-s": (
        *_ADSB,
        *_names(
            """fs dr um bds target_altitude_source wind_speed_kt wind_direction_deg temperature_c
                roll_deg ground_speed_kt track_rate_deg_s tas_kt ias_kt mach
                baro_vertical_rate_fpm inertial_vertical_rate_fpm"""
        ),
    ),
    "acars": _names("registration flight flight_id label direction block_id message_number"),
    "vdl2": _names("control information_octets packet_type channel send_sequence receive_sequence"),
    "uat": (
        *_names(
            """icao variant payload_type address_qualifier nic slot_id callsign squawk emitter_category
                emergency_status nac_p nac_v sil north_velocity_kt east_velocity_kt
                magnetic_heading_deg vertical_rate_source ground_station_latitude ground_station_longitude"""
        ),
        *_AVIATION_MOTION,
    ),
    "dme": _names("facts.spacing facts.pairs facts.mode facts.variant carries"),
    "nav-ident": _names("variant facts.variant modulation"),
    "ais": _names("mmsi vessel_name callsign frames carries"),
    **dict.fromkeys(("dsc-vhf", "dsc-mf"), _DSC),
    "navtex": _names("carries station"),
    # Radiosondes and satellite links. Use the reader's typed fields, not its original packet.
    **dict.fromkeys(("rs41", "dfm", "m10", "m20"), _SONDE),
    **dict.fromkeys(("lrpt", "hrpt"), _WEATHER),
    "beacon-406": _names(
        "beacon_id serial serial_type country_code variant protocol_code self_test"
    ),
    "beacon-406-sgb": _names("beacon_id serial country_code variant self_test"),
    "beacon-homing": _names("facts.modulation facts.symbol_rate"),
    "orbcomm": _names(
        """variant list_index channel_hz channel_mhz channels channels_mhz satellite frame
        frame_counter gateway status status_hex data_hex message_id part last week week_number
        time_of_week x_km y_km z_km vx_km_s vy_km_s vz_km_s seconds latitude longitude height_km
        inclination raan arg_latitude period_min"""
    ),
    "inmarsat-c": _names(
        """satellite station variant network_version safetynet frame signalling_channels services
        service_names les_id frame_number frame_2_count empty_frame channel_type channel_type_name
        local_id status_b status randomizing_interval descriptor header_size service service_name
        priority repetition sequence message_sequence_number packet_number packet_sequence_number
        packet_numbers
        continuation presentation address_hex shape area text_encoding binary
        incomplete payload_state payload_reason
        latitude longitude uplink_mhz tdm_slots mes_id mes_id_hex downlink_mhz direction
        logical_channel message_reference_number sub_address number_of_packets last_count les
        station_start station_count stations services_start satellite_name les_name"""
    ),
    **dict.fromkeys(
        (
            "inmarsat-aero-600",
            "inmarsat-aero-1200",
            "inmarsat-aero-10500",
            "inmarsat-aero-8400",
        ),
        _names(
            """variant packet_type packet_name bit_rate direction channel_type aircraft_address
            mode registration flight ground_station label block_id ack more application latitude
            longitude altitude_m position_format time timestamp revision_number
            initial_seq_no_of_a2_31_partial initial_seq_no_of_a2_32_33_partial
            initial_seq_no_of_a2_34_partial initial_seq_no_of_a2_31_complete
            initial_seq_no_of_a2_32_33_complete initial_seq_no_of_a2_34_complete
            has_eirp_table_complete has_eirp_table_partial has_spot_beam_series aes_id ges_id
            q_no ref_no seq_no no_of_bytes_in_last_su call_details binary incomplete payload_state
            payload_reason protected flight_id arinc622 request clearance cpdlc_message"""
        ),
    ),
    "dumphfdl": _names(
        """variant direction mode registration label block_id ack more application
        latitude longitude altitude_m position_format lpdu_type lpdu_type_id hfnpdu arinc622
        miam ohma flight_id message_number message_number_seq reassembly sublabel mfi icao
        assigned_ac_id reason protected"""
    ),
    "iridium": _names(
        """variant sv_id beam_id slot iri_time sv_blocking acqu_subband acqu_channels ra_int ra_ts
        ra_bc_sb ra_pos_x ra_pos_y ra_pos_z geocentric_radius_km burst_frequency_hz group block
        bch_blocks msg_trailer fill msg_ric ric msg_format msg_seq msg_len msg_ctr msg_ctr_max
        msg_checksum pkt_csum frame sync ft lcw_ft lcw_code lcw2 lcw3 latitude longitude
        bcd"""
    ),
    "sat-telemetry": _names(
        "norad satellite predicted_norad framing layout source destination octets"
    ),
    "msf60": _names(
        """year_of_century month day weekday hour minute utc_offset_minutes dut1 dut1_bits
        summer_time_warning summer_time"""
    ),
    "dcf77": _names(
        """year_of_century month day weekday hour minute utc_offset_minutes weather_bits r a1 z1 z2
        a2"""
    ),
    "tdf162": _names(
        """year_of_century month day weekday hour minute utc_offset_minutes a1 z1 z2
        positive_leap_warning negative_leap_warning holiday_tomorrow holiday_today hamming_weight"""
    ),
    "dgps": _names(
        """symbol_rate message_type data_words z_count sequence station_health station_id
        x_m y_m z_m latitude longitude altitude_m almanac"""
    ),
    # Trunked and digital voice headers.
    **dict.fromkeys(("p25", "p25-data", "p25-1", "p25-2", "p25-control"), _P25),
    "dstar": _names("source destination repeater repeater_control data"),
    "m17": _names("source destination can data_type encryption_type stream protocol_id"),
    "dpmr": _names("communications_mode source destination fn version format emergency_priority"),
    "edacs": _names("variant message_type channel group source destination"),
    "smartnet": _names("address command channel group"),
    "cc-76800": _names("sync_word"),
    "lj1200": _names("address function variant"),
    # Meters, sensors and packet links.
    "fx25": _AX25,
    "slowlink": _names("ambiguous"),
    "cc-50000": _names("variant symbol_rate body_length sync_word"),
    "repeated-ppm": _names("facts.row_bits facts.minimum_copies"),
    "fsk-30000": _names("facts.symbol_rate facts.sync facts.length"),
    "fsk-2504": _names("facts.symbol_rate facts.sync facts.frame_bits"),
    "polled-20000": _names("facts.symbol_rate facts.frame_bits facts.blank"),
    "pulse-12": _names("facts.symbol_rate facts.repeats facts.complete"),
    "ffsk-3b28": _names("symbol_rate sync_words facts.sync_words facts.complete"),
    "qam-10000": _names("symbol_rate length crc_ok facts.length facts.crc_ok"),
    "eurochron": _names("facts.model facts.id facts.battery_ok"),
    "ramses2": _names("opcode addresses parameters body_length symbol_rate variant"),
    "wmbus": _names(
        "address manufacturer version medium ci control device device_manufacturer "
        "medium_name function data_crc complete records access concentrator_id timestamp vif "
        "dif l6_app"
    ),
    "wize-ld1200": _names("length wize_version"),
    "knx-rf": _names(
        "serial_or_domain source destination group tpci apci apci_name l_npci link_control "
        "control complete length security_control sequence_number service"
    ),
    "enocean": _names(
        "rorg sender status repeater_count eep eep_type eep_func eep_func_type "
        "rorg_manufacturer manufacturer_id command channel output_pct contact state closed "
        "open pressed button rocker1 rocker2 eb sa r1 r2 energy_bow second_action learn "
        "learn_mode contact_closed contact_open"
    ),
    "e9ca": _names(
        "subtype counter key_source key_number aes_verified aes_signature message_name contact "
        "window_open setpoint valve_pct level_pct temperature_C humidity_pct illumination_lx "
        "battery_pct raw_value"
    ),
    "zwave": _names(
        "home source destination command_class command direction hop repeaters routed_ack "
        "routed_error notification_type notification_event message_name key_source key_number "
        "header_only"
    ),
    "x3d": _names("action id model network subtype rorg command_class command"),
    "sigfox": _names(
        "device sequence direction variant frame_class mac_checked copy carrier_offset flags"
    ),
    "mains-energy": _names(
        "device_type frame_type frame_length voltage_v voltage_1_v voltage_2_v voltage_3_v "
        "frequency_hz current_a power_w power_va power_var power_factor energy_wh"
    ),
    "ble-adv": _names(
        "channel pdu_type adva tx_address_type manufacturer_id local_name tx_power_dbm flags "
        "service_uuids service_data manufacturer_data connectable scannable address address_type"
    ),
    "ieee802154": _names(
        "mac.frame_type mac.version mac.sequence mac.source_pan mac.destination_pan mac.source "
        "mac.destination mac.security_level protocol network_name epid pan_id update_id "
        "aps_command aps_command_id aps_frame_type ack_requested frame_pending frame_control "
        "security key_type key_type_name extended_source extended_destination source_route "
        "multicast discovery routing_method routing_method_name routing_cost ufsi "
        "lfn_window_style use_parent_bsie"
    ),
    "dect": _names(
        "ari_class rfpi pari emc eic poc fpn fps rpn physical_mac_capabilities "
        "higher_layer_capabilities multiframe_number arc qt_type sari_available"
    ),
    "ermes": _names(
        "country_code operator_code paging_area zone batch cycle subsequence border_area "
        "codewords data_bits external external_traffic frequency_subset initial_address "
        "local_address message_number additional_info corrected_bits messages"
    ),
    "zigbee-subghz": _names("mac.source mac.destination pan_id"),
    "lorawan": (
        *_LORA_PHY,
        *_names("device_address dev_addr device_eui join_eui network_id direction port"),
    ),
    "meshtastic": (
        *_LORA_PHY,
        *_names(
            """source destination packet_id channel_hash channel next_hop relay
            hop_limit hop_start want_ack via_mqtt port portnum node_id long_name
            short_name hw_model role telemetry_variant store_forward_type precision_bits"""
        ),
    ),
    "meshcore": (
        *_LORA_PHY,
        *_names(
            """route_type payload_type payload_version path_hops path_hash_size
            channel_hash channel node_type node_name public_key"""
        ),
    ),
    # Public broadcast system metadata.
    "lte": _names("pci plmn plmns tac cell_id band bandwidth_hz"),
    "nr": _names("pci plmn plmns tac cell_id band"),
    "gsm": _names("bsic mcc mnc lac cell_id arfcn frame_number"),
    "umts": _names("psc"),
    "dab": _names(
        "eid ensemble_label service_labels services subchannels programme_types transmitters "
        "fic_blocks ct_utc"
    ),
    **dict.fromkeys(("dvb-t", "dvbt-tps"), _DVBT),
    **dict.fromkeys(
        ("dvb-t2", "dvbt2-l1"),
        _names(
            "facts.cell_id facts.network_id facts.t2_system_id facts.fft facts.guard facts.bandwidth_mhz facts.extended_carriers"
        ),
    ),
    "rds": _names("pi ps pty station af_khz stream"),
    # Some harvest readers put their observations under a scan type, not their listen mode.
    "gen2": _names("facts.queries"),
    # A signal that nothing reads. These are measurements, in columns of their own.
    "unknown": ("modulation", "symbol_rate", "signal_group"),
}
# Viewer-specific additions cannot shadow a PacketProtocol declaration.
NAMED = _PACKETS | {
    mode: tuple(dict.fromkeys((*_PACKETS.get(mode, ()), *extra))) for mode, extra in _EXTRA.items()
}

OTHER = frozenset(
    _names(
        """
    access_code_1 access_code_2 access_label access_parameter access_restricted acknowledgement activity
    additional_info
    address_corrected address_mode addresses advanced_link alternatives announcement
    application arguments asynchronous attempts audio_peak_dbfs backoff band bandwidth_hz base_length_1
    base_length_2 block_check blocks bn body_length broadcast_address broadcast_parameters_1
    broadcast_parameters_2 bt button cc_option cell_load_ca centrifugal_acc check circuit_data
    circulate code coded coding_rate common_slot_counter complete composite_control confirmed
    connected conp control control_system corrected_words counter crc cs ctcss_hz d8psk
    data_call data_follows data_priority data_rate deregistration destination_c
    destination_port dev downlink downlink_id downlink_marker downlink_timeout duplex_spacing
    event extended_advanced_links extension fast_hysteresis fast_threshold fcs_bytes fi field_1
    field_2 fill flags fn format fragment frame frame_18_extension frame_length_factor
    free_repeater ft full gck_supported grant_flags grant_position grant_slot has_tick header
    headers hyperframe immediate integrity inverted ip_checksum ip_destination ip_flags
    ip_fragment_offset ip_header_bytes ip_id ip_length ip_protocol ip_service ip_source ip_ttl
    key_id_flag last late_entry length levels lich linked_sites local_offset mac mask message
    message_check message_type mic migration minimum_mode minimum_priority mle_pdu mode
    moisture mr ms_txpwr_max_cell msg_id msg_no multiframe n neighbour_cell_broadcast
    neighbour_count neighbours network_time offset offset_sign option option_bits optional_flag
    optional_value outbound packet_format padding padding_bits parameter_flags parameters
    partition parts payload_bits payload_bytes pdu_type phase_corrected_bits phase_corrected_words
    poll_final position_format priority_cell priority_hash priority_repeater product psdu_bytes qos
    qualifier qualifier_bits random_access random_wait reason receive_sequence receiver
    register_high register_low registration registration_required repeated reserved
    reserved_frames response_class response_info response_type rest_slot resync retry
    reverse_operation roaming routing rxlev_access_min sap sc sclnp sds_addressing
    secondary_channels security_information segment selective_retry send_sequence sequence
    sequence_num service_detail service_flag service_function service_kind service_options
    sharing_mode short_opcode slot_check slot_hashes slot_pointer slot_states slot_type
    slow_hysteresis slow_threshold_above_fast source_c source_port sql start_fragment states
    structure subscriber_class supervisory sync_errors synchronised system_code target
    target_ack tick time_basis time_reserved time_window_s traffic_marker transfer transfer_ack
    tx_fragment type u_plane_dtx udp_checksum udp_length uplink uplink_id uplink_marker
    valid_words voice voip wait waiting_time whitened words year
    """
    )
)
KNOWN = OTHER.union(*NAMED.values())

# Alternate paths in existing search copies. Programme service is not a general station alias.
ALIASES: dict[str, tuple[str, ...]] = {
    "flight": ("flight_id",),
    "serial": ("telemetry.id",),
    "site_id": ("site",),
    "dev_addr": ("device_address",),
    "pan_id": ("mac.source_pan", "mac.destination_pan"),
    "ps": ("station",),
}
