"""Which fields of a decoder can be filtered, by type.

A named filter has its own control on a screen. Every other field in OTHER can be matched by its
exact value, by typing its name and the value. Raw bytes and copies of a column are in neither.
"field.NAME" reaches any field, also a nested one such as field.header.length.
"""

from __future__ import annotations


def _names(text: str) -> tuple[str, ...]:
    return tuple(text.split())


NAMED: dict[str, tuple[str, ...]] = {
    "dmr": _names(
        """kind colour variant service protected slot feature_set opcode site model network
            destination group source system version response manufacturer status action
            priority channel emergency"""
    ),
    "tetra": _names(
        """variant slot air_interface_encryption location_area main_carrier colour_code
            corrected_bits mcc mnc key_id address_type encryption_mode"""
    ),
    "mpt": _names("variant category function ident1 prefix channel_low ident2 channel"),
    "pocsag": _names("address corrected_bits function speed certainty"),
    "si443x": _names("symbol_rate variant"),
    "telemetry-crc8": _names("symbol_rate"),
    "manchester-7812": _names("symbol_rate variant"),
    "paired-fsk": _names("symbol_rate variant"),
    "nxdn-data": _names(
        """call_type destination opcode source variant cipher_type key_id ran function
            rf_channel encrypted status"""
    ),
    "mbus-n-b": _names("address ci manufacturer medium symbol_rate variant version"),
    "zigbee-subghz": _names("symbol_rate"),
    "sensor-rtl433": _names("model id status subtype action network channel battery_ok"),
    "fhss-23000": _names("symbol_rate variant"),
    "pocsag-512-batch": _names("speed"),
    "flex": _names("address service speed"),
    "lora": _names("""factor payload_checked payload_crc_present profile_hint symbol_rate sync"""),
    "il2p": _names("aprs destination path source speed pid"),
    "e9ca": _names("symbol_rate variant"),
    "x3d": _names("action id model network subtype"),
    "toyota-tpms": _names("id model status"),
    "ysf": _names("cm dt variant destination_id source_id source"),
    "ramses2": _names("opcode symbol_rate variant"),
    "mbus-2400": _names("address manufacturer medium symbol_rate variant version"),
    "tyre-rtl433": _names("id model status brand"),
    "cc-76800": _names("symbol_rate variant"),
    "ax25": _names("aprs destination path pid source speed"),
    "dmr-lrrp": _names("colour destination group kind response slot source"),
    "dcs": _names("dcs_code"),
    "paired-2400": _names("symbol_rate variant"),
    "v23-kermit": _names("symbol_rate variant"),
    # A signal that nothing reads. These are measurements, in columns of their own.
    "unknown": ("modulation", "symbol_rate", "signal_group"),
}
OTHER = frozenset(
    _names(
        """
    access_code_1 access_code_2 access_label access_parameter access_restricted acknowledgement activity
    additional_info
    address_corrected address_mode addresses advanced_link alternatives announcement
    application arguments asynchronous attempts backoff band bandwidth_hz base_length_1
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
    partition payload_bits payload_bytes pdu_type phase_corrected_bits phase_corrected_words
    poll_final position_format priority_cell priority_hash priority_repeater psdu_bytes qos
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
