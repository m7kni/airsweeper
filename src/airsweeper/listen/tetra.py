"""Clear TETRA downlink signalling, ETSI EN 300 392-2 V3.8.1 clauses 14.7.1, 16.9.2, 29.4,
tables 9.9, 14.13 to 14.18, 16.11, 18.17, 21.55 and 21.76 (cross-checked against
MidnightBlueLabs/tetra-bluestation and ftl/tetra-pei). Location reports follow ETSI TS 100
392-18-1 clauses 6.2.1 and 6.2.2.
"""

from collections.abc import Iterator
from datetime import UTC, timedelta
from itertools import combinations

import numpy as np

from airsweeper.detectors import fourfsk
from airsweeper.detectors import tetra as radio
from airsweeper.listen import Batch
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.recordings import Cut
from airsweeper.listen_dmr_data import lip_motion

VERSION = 13

_ALL_STATIONS = (1 << 24) - 1


def _sync(bits: np.ndarray) -> dict:
    fields = {}
    at = 0
    for key, size in (
        ("system_code", 4),
        ("colour_code", 6),
        ("slot", 2),
        ("frame", 5),
        ("multiframe", 6),
        ("sharing_mode", 2),
        ("reserved_frames", 3),
        ("u_plane_dtx", 1),
        ("frame_18_extension", 1),
        ("reserved", 1),
        ("mcc", 10),
        ("mnc", 14),
        ("neighbour_cell_broadcast", 2),
        ("cell_load_ca", 2),
        ("late_entry", 1),
    ):
        fields[key] = int("".join(map(str, bits[at : at + size])), 2)
        at += size
    fields["slot"] += 1
    return fields


def _soft(values: np.ndarray, cell: dict) -> np.ndarray:
    width = values.shape[1] * 2
    seed = 3
    if cell["colour_code"]:
        seed |= cell["mcc"] << 22 | cell["mnc"] << 8 | cell["colour_code"] << 2
    soft = np.stack((values.imag, values.real), axis=2).reshape(len(values), width)
    mask = sum(1 << (32 - n) for n in (1, 2, 4, 5, 7, 8, 10, 11, 12, 16, 22, 23, 26, 32))
    for i in range(width):
        bit = (seed & mask).bit_count() % 2
        seed = (seed >> 1) | (bit << 31)
        if bit:
            soft[:, i] *= -1
    return soft


# Systematic parity columns from the shortened Reed-Muller matrix in EN 300 392-2 (8.13).
_RM = (
    0x9B60,
    0x2DE0,
    0xFC20,
    0xE03C,
    0x983A,
    0x5436,
    0x2C2E,
    0xFFDF,
    0x8339,
    0x42B5,
    0x21AD,
    0x1273,
    0x096B,
    0x04E7,
)


def _repairs() -> dict[int, tuple[int, ...]]:
    # Systematic code: each parity bit changes one syndrome bit. The minimum
    # distance of eight makes every pattern of up to three errors unambiguous.
    columns = (*_RM, *(1 << i for i in reversed(range(16))))
    repairs = {}
    for count in (1, 2, 3):
        for positions in combinations(range(30), count):
            syndrome = 0
            for i in positions:
                syndrome ^= columns[i]
            repairs[syndrome] = positions
    return repairs


_REPAIRS = _repairs()


def _assign(values: np.ndarray, cell: dict, delta: int) -> dict | None:
    if len(values) != 15:
        return None
    soft = _soft(values[None], cell)[0]
    bits = (soft < 0).astype(np.uint8)
    check = 0
    for enabled, row in zip(bits[:14], _RM, strict=True):
        if enabled:
            check ^= row
    syndrome = int(fourfsk.number(bits[14:])) ^ check
    repair = _REPAIRS.get(syndrome, ())
    # Without a CRC, accepting every nearby word would admit 7% of random blocks.
    # Only reverse uncertain decisions (ideal magnitude is 1/sqrt(2)).
    if syndrome and (not repair or any(abs(soft[i]) > 0.35 for i in repair)):
        return None
    for i in repair:
        bits[i] ^= 1
    index = (cell["frame"] - 1) * 4 + cell["slot"] - 1 + delta
    frame = index // 4 % 18 + 1
    header = int(fourfsk.number(bits[:2]))
    first = int(fourfsk.number(bits[2:8]))
    second = int(fourfsk.number(bits[8:14]))
    info = {
        "type": "access-assign",
        "variant": "aach",
        "frame_bits": 30,
        "corrected_bits": len(repair),
        "frame_hex": np.packbits(bits).tobytes().hex(),
        "parties": cell["parties"],
        "frame": frame,
        "slot": index % 4 + 1,
        "header": header,
        "field_1": first,
        "field_2": second,
    }
    if header == 0 or (frame == 18 and header != 3):
        info.update(access_code_1=first >> 4, base_length_1=first & 15)
    else:
        info["traffic_marker" if frame == 18 else "downlink_marker"] = first
    if header == 3 and frame != 18:
        info["uplink_marker"] = second
    else:
        info.update(access_code_2=second >> 4, base_length_2=second & 15)
    return info


def _sch(values: np.ndarray, cell: dict) -> np.ndarray:
    """One row per SCH/HD or SCH/F, ETSI EN 300 392-2 clause 8.3."""
    soft = _soft(values, cell)
    width = soft.shape[1]
    stride = 101 if width == 216 else 103
    coded = soft[:, (stride * np.arange(1, width + 1)) % width].reshape(len(values), -1, 3)
    pairs = np.zeros((len(values), width * 2 // 3, 2))
    pairs[:, ::2] = coded[:, :, :2]
    pairs[:, 1::2, 0] = coded[:, :, 2]
    bits = fourfsk.viterbi(pairs, ((0, 1, 4), (0, 2, 3, 4)), 4)
    # A CRC match in random traffic must also be close to its encoded word.
    past = np.pad(bits, ((0, 0), (4, 0)))
    a = bits ^ past[:, 3:-1] ^ past[:, :-4]
    b = bits ^ past[:, 2:-2] ^ past[:, 1:-3] ^ past[:, :-4]
    sent = np.stack((a[:, ::2], b[:, ::2], a[:, 1::2]), axis=2)
    bits[np.count_nonzero(sent != (coded < 0), axis=(1, 2)) > width // 12] = 0
    return bits[:, :-4]


def _access(take, info):
    for key, width in (
        ("immediate", 4),
        ("waiting_time", 4),
        ("attempts", 4),
        ("frame_length_factor", 1),
        ("slot_pointer", 4),
        ("minimum_priority", 3),
    ):
        info[key] = take(width)


def _reselection(take, info):
    for key in (
        "slow_threshold_above_fast",
        "fast_threshold",
        "slow_hysteresis",
        "fast_hysteresis",
    ):
        info[key] = take(4)
        info["measurements"].append({"name": key, "unit": "dB", "value": 2 * info[key]})


def _time(take, info):
    seconds = take(24)
    sign = take(1)
    offset = take(6)
    year = take(6)
    info.update(
        network_time=seconds,
        offset_sign=sign,
        local_offset=offset,
        year=year,
        time_reserved=take(11),
    )
    if seconds < 0xF142FF:
        info["measurements"].append(
            {"name": "seconds_since_january", "unit": "s", "value": seconds * 2}
        )
    if offset <= 56:
        info["measurements"].append(
            {"name": "utc_offset", "unit": "min", "value": (-15 if sign else 15) * offset}
        )


def _ca_cell(take):
    cell = {
        "identifier": take(5),
        "reselection": take(2),
        "synchronised": take(1),
        "load": take(2),
        "carrier": take(12),
    }
    # Tables 18.22 and 18.26: public cell capabilities, not a registration reply.
    cell["forward_registration"] = bool(cell["reselection"] & 2)
    if take(1):
        for name, width in (
            ("carrier_extension", 10),
            ("mcc", 10),
            ("mnc", 14),
            ("location_area", 14),
            ("maximum_power", 3),
            ("minimum_level", 4),
            ("subscriber_class", 16),
            ("services", 12),
            ("timeshare_or_security", 5),
            ("frame_offset", 6),
        ):
            if take(1):
                cell[name] = take(width)
    if "services" in cell:
        cell["registration"] = bool(cell["services"] & (1 << 11))
    return cell


def _da_cell(take):
    cell = {
        "identifier": take(8),
        "reselection": take(8),
        "synchronised": take(1),
        "wide_area": take(1),
        "path_measurements": take(2),
        "load_known": take(1),
    }
    # Table 18.23 puts forward registration above the expedited-reselection bit
    # and six reserved bits. Do not interpret an unknown reserved pattern.
    if not cell["reselection"] & 0x3F:
        cell["forward_registration"] = bool(cell["reselection"] & 0x80)
    if cell["load_known"]:
        cell["load"] = take(3)
    cell.update(carrier=take(12), modulation=take(3), bandwidth=take(3))
    if take(1):
        for name, width in (
            ("carrier_extension", 10),
            ("mcc", 10),
            ("mnc", 14),
            ("location_area", 14),
            ("local_identifier", 8),
            ("maximum_power", 3),
            ("minimum_level", 4),
            ("subscriber_class", 16),
            ("services", 7),
            ("security", 3),
            ("frame_offset", 6),
            ("reserved_1", 3),
            ("reserved_2", 4),
            ("reserved_3", 8),
        ):
            if take(1):
                cell[name] = take(width)
    return cell


def _channels(take, info, cell_width):
    # EN 300 392-2 tables 18.3 and 18.4 have the same final six optional elements.
    for name, count_width, neighbour, irregular in (
        ("classes", 4, False, False),
        ("neighbour_classes", 5, True, False),
        ("irregular", 5, False, True),
        ("neighbour_irregular", 6, True, True),
    ):
        if not take(1):
            continue
        entries = []
        for _ in range(take(count_width)):
            entry = {}
            if neighbour:
                entry["cell"] = take(cell_width)
            entry.update(
                identifier=take(5 if irregular else 4),
                modulation=take(3),
                bandwidth=take(3),
                maximum_power=take(3),
                minimum_level=take(4),
                reserved=take(5),
            )
            if irregular:
                entry["carrier"] = take(12)
                if take(1):
                    entry["carrier_extension"] = take(10)
            else:
                entry["relative_power"] = take(5)
            entries.append(entry)
        info[name] = entries
    for key in ("reserved_a", "reserved_b"):
        if take(1):
            info[key] = take(32)


def _remove(take, info):
    def channels():
        return {
            "classes": [take(4) for _ in range(take(4))],
            "channels": [take(5) for _ in range(take(5))],
        }

    for name, width in (("remove_ca", 5), ("remove_da", 8)):
        if take(1):
            cells = []
            for _ in range(take(width)):
                cell = {"identifier": take(width), "remove_cell": bool(take(1))}
                if not cell["remove_cell"]:
                    cell.update(channels())
                cells.append(cell)
            info[name] = cells
    if take(1):
        info["remove_serving"] = channels()
    for i, width in enumerate((8, 8, 16, 32)):
        if take(1):
            info[f"reserved_{i}"] = take(width)


def _call(take, info, kind):
    info.update(
        type="d-setup" if kind == 7 else "d-tx-granted",
        call_id=take(14),
        certainty="decoded",
    )
    if kind == 7:
        info.update(call_timeout=take(4), hook=take(1), duplex=take(1), basic_service=take(8))
        # Table 14.35 encryption flag: retain the clear set-up header and its call ID.
        info["communication_type"] = (info["basic_service"] >> 2) & 3
    info.update(transmission_grant=take(2), request_permission=take(1))
    if kind == 7:
        info["priority"] = take(4)
    else:
        # Table 14.18: the encryption control and reserved bits are clear header fields.
        info["encryption_control"] = bool(take(1))
        if take(1):
            return False
    info["optional_elements"] = bool(take(1))
    return True


# EN 300 392-2 tables 14.11, 14.12, 14.16 and 14.66. These can signal to a
# group (14.5.2) as all-stations summaries. Clear, addressed MAC-RESOURCE
# PDUs can retain the supported call-control fields.
_PUBLIC_CALLS = {5: "d-info", 6: "d-release", 9: "d-tx-ceased"}

_LOC_ACCEPT_TYPES = (
    "roaming",
    "temporary",
    "periodic",
    "itsi-attach",
    "service-restoration-roaming",
    "migrating",
    "demand",
    "disabled",
)


def _public_resource(info):
    # An ordinary SSI cannot establish that traffic is public. Accept only the
    # all-stations form, without an assignment or station-specific MAC options.
    return (
        "broadcast_address" in info
        and info["address_type"] == 1
        and not {"power_control", "slot_grant", "allocation_type"}.intersection(info)
    )


def _public_call(take, info, kind):
    if not _public_resource(info):
        return False
    info["call_id"] = take(14)
    if kind == 5:
        info["reset_call_timeout"] = bool(take(1))
        if take(1):  # Polling is for acknowledged group calls, not all stations.
            return False
    elif kind == 6:
        info["disconnect_cause"] = take(5)
    else:
        info["request_permission"] = take(1)
    if take(1):  # Optional section can include addresses or non-public data.
        return False
    info.update(type=_PUBLIC_CALLS[kind], _exact_pdu=True)
    return True


def _group_identity_downlink(take, count_bits: int, info: dict) -> bool:
    """Parse EN 300 392-2 clause 16.10.22 Group Identity Downlink list."""
    groups = []
    consumed = 0
    if count_bits < 6:
        return False
    count = take(6)
    consumed += 6
    for _ in range(count):
        if consumed + 1 > count_bits:
            return False
        detach = take(1)
        consumed += 1
        entry: dict = {"action": "detach" if detach else "attach"}
        if detach:
            if consumed + 2 > count_bits:
                return False
            entry["detachment_downlink"] = take(2)
            consumed += 2
        else:
            if consumed + 5 > count_bits:
                return False
            entry["lifetime"] = take(2)
            entry["class_of_usage"] = take(3)
            consumed += 5
        if consumed + 2 > count_bits:
            return False
        addr_type = take(2)
        consumed += 2
        if addr_type in (0, 1, 3):
            if consumed + 24 > count_bits:
                return False
            gssi = take(24)
            consumed += 24
            entry["gssi"] = gssi
            party = {"scheme": "tetra-group", "role": "group", "value": str(gssi)}
            if party not in info["parties"]:
                info["parties"].append(party)
        if addr_type in (1, 3):
            if consumed + 24 > count_bits:
                return False
            ext = take(24)
            consumed += 24
            entry["mcc"] = ext >> 14
            entry["mnc"] = ext & 16383
        if addr_type in (2, 3):
            if consumed + 24 > count_bits:
                return False
            entry["vgssi"] = take(24)
            consumed += 24
        groups.append(entry)
    if not count or consumed != count_bits:
        return False
    info["groups"] = groups
    return True


def _mm_groups(take, info: dict, *, location_accept: bool = False) -> bool:
    """Accept only the group element allowed here by Annex E and tables 16.1/2/11."""
    if not take(1):
        return True
    # An allowlist excludes security elements and unsupported optional formats.
    if take(4) != (5 if location_accept else 7):
        return False
    length = take(11)
    if location_accept:
        # Table E.11: Type 3 Group Identity Location Accept wraps Type 4.
        used = 0

        def bounded(width):
            nonlocal used
            used += width
            if used > length:
                raise ValueError
            return take(width)

        info["group_identity_accept_reject"] = bounded(1)
        bounded(1)  # reserved
        if (bounded(1) and not _mm_groups(bounded, info)) or used != length:
            return False
    elif not _group_identity_downlink(take, length, info):
        return False
    return not take(1)  # No additional Type 3/4 elements are supported here.


def _mm_address_option(take, info: dict) -> bool:
    if not info["optional_elements"]:
        return True
    if take(1):
        ext = take(24)
        info.update(address_extension=ext, mcc=ext >> 14, mnc=ext & 16383)
    return not take(1)  # No Type 3/4 elements.


def _mm(take, info: dict) -> bool:
    """Clear Mobility Management PDUs, EN 300 392-2 clause 16.9.2."""
    info["certainty"] = "decoded"
    kind = take(4)
    info["mm_pdu"] = kind
    # Only the listed location and group procedures are supported.
    if kind == 5:  # D-LOCATION UPDATE ACCEPT (table 16.11)
        accept = take(3)
        info.update(
            type="d-location-update-accept",
            location_update_accept_type=accept,
            accept_type=_LOC_ACCEPT_TYPES[accept],
        )
        o_bit = bool(take(1))
        info["optional_elements"] = o_bit
        if o_bit:
            if take(1):
                ssi = take(24)
                info["ssi"] = ssi
                party = {"scheme": "tetra-ssi", "role": "receiver", "value": str(ssi)}
                if party not in info["parties"]:
                    info["parties"].append(party)
            if take(1):
                ext = take(24)
                info.update(address_extension=ext, mcc=ext >> 14, mnc=ext & 16383)
            if take(1):
                info["subscriber_class"] = take(16)
            if take(1):
                info["energy_saving_information"] = take(14)
            if take(1):
                info["scch_information"] = take(6)
            return _mm_groups(take, info, location_accept=True)
        return True
    if kind == 6:  # D-LOCATION UPDATE COMMAND (table 16.12)
        group_report = bool(take(1))
        cipher_control = bool(take(1))
        info.update(
            type="d-location-update-command",
            group_identity_report=group_report,
            cipher_control=cipher_control,
        )
        if cipher_control:
            # Ciphering parameters are clear, fixed-width header data (EN 300 392-7).
            info["ciphering_parameters"] = take(10)
        info["optional_elements"] = bool(take(1))
        return _mm_address_option(take, info)
    if kind == 7:  # D-LOCATION UPDATE REJECT (table 16.13)
        upd_type = take(3)
        cause = take(5)
        cipher_control = bool(take(1))
        info.update(
            type="d-location-update-reject",
            location_update_type=upd_type,
            reject_cause=cause,
            cipher_control=cipher_control,
        )
        if cipher_control:
            info["ciphering_parameters"] = take(10)
        info["optional_elements"] = bool(take(1))
        return _mm_address_option(take, info)
    if kind == 9:  # D-LOCATION UPDATE PROCEEDING (table 16.14)
        ssi = take(24)
        ext = take(24)
        info.update(
            type="d-location-update-proceeding",
            ssi=ssi,
            address_extension=ext,
            mcc=ext >> 14,
            mnc=ext & 16383,
            optional_elements=bool(take(1)),
        )
        party = {"scheme": "tetra-ssi", "role": "receiver", "value": str(ssi)}
        if party not in info["parties"]:
            info["parties"].append(party)
        return not info["optional_elements"] or not take(1)
    if kind == 10:  # D-ATTACH/DETACH GROUP IDENTITY (table 16.1)
        info.update(
            type="d-attach-detach-group-identity",
            group_identity_report=bool(take(1)),
            group_identity_ack_request=bool(take(1)),
            attach_detach_mode=bool(take(1)),
        )
        o_bit = bool(take(1))
        info["optional_elements"] = o_bit
        return not o_bit or _mm_groups(take, info)
    if kind == 11:  # D-ATTACH/DETACH GROUP IDENTITY ACKNOWLEDGEMENT (table 16.2)
        info.update(
            type="d-attach-detach-group-identity-ack",
            group_identity_accept_reject=take(1),
            reserved=bool(take(1)),
        )
        o_bit = bool(take(1))
        info["optional_elements"] = o_bit
        return not o_bit or _mm_groups(take, info)
    return False


def _cmce_options(take, info: dict, *specific: tuple[str, int]) -> bool:
    info["optional_elements"] = bool(take(1))
    if not info["optional_elements"]:
        return True
    for name, width in (*specific, ("notification_indicator", 6)):
        if not take(1):
            continue
        if not width:  # Unsupported Type 2 element (or conditional layout).
            return False
        info[name] = take(width)
    return not take(1)  # No Type 3/4 elements.


def _cmce_call_control(take, info: dict, kind: int) -> bool:
    """Clear CMCE point-to-point and call-control PDUs, EN 300 392-2 clause 14.7.1."""
    info["call_id"] = take(14)
    if kind == 0:  # D-ALERT (table 14.4)
        info.update(
            type="d-alert",
            call_timeout_setup=take(3),
            reserved=bool(take(1)),
            duplex=take(1),
            call_queued=bool(take(1)),
        )
        return info["reserved"] and _cmce_options(take, info, ("basic_service", 8))
    if kind == 1:  # D-CALL-PROCEEDING (table 14.5)
        info.update(
            type="d-call-proceeding",
            call_timeout_setup=take(3),
            hook=take(1),
            duplex=take(1),
        )
        return _cmce_options(take, info, ("basic_service", 8), ("call_status", 3))
    if kind == 2:  # D-CONNECT (table 14.7)
        info.update(
            type="d-connect",
            call_timeout=take(4),
            hook=take(1),
            duplex=take(1),
            transmission_grant=take(2),
            request_permission=take(1),
            call_ownership=bool(take(1)),
        )
        return _cmce_options(
            take, info, ("priority", 4), ("basic_service", 8), ("temporary_address", 0)
        )
    if kind == 3:  # D-CONNECT-ACK (table 14.8)
        info.update(
            type="d-connect-ack",
            call_timeout=take(4),
            transmission_grant=take(2),
            request_permission=take(1),
        )
        return _cmce_options(take, info)
    if kind == 4:  # D-DISCONNECT (table 14.9)
        info.update(type="d-disconnect", disconnect_cause=take(5))
        return _cmce_options(take, info)
    if kind == 5:  # D-INFO (table 14.11, addressed)
        info.update(
            type="d-info",
            reset_call_timeout=bool(take(1)),
            poll_request=bool(take(1)),
            optional_elements=bool(take(1)),
        )
        return not info["optional_elements"]  # Poll and modify options are not covered.
    if kind == 6:  # D-RELEASE (table 14.12, addressed)
        info.update(type="d-release", disconnect_cause=take(5))
        return _cmce_options(take, info)
    if kind == 9:  # D-TX-CEASED (table 14.16, addressed)
        info.update(type="d-tx-ceased", request_permission=take(1))
        return _cmce_options(take, info)
    if kind == 10:  # D-TX-CONTINUE (table 14.17)
        info.update(
            type="d-tx-continue",
            do_continue=bool(take(1)),
            request_permission=take(1),
        )
        return _cmce_options(take, info)
    if kind == 12:  # D-TX-WAIT (table 14.20)
        info.update(type="d-tx-wait", request_permission=take(1))
        return _cmce_options(take, info)
    if kind == 13:  # D-TX-INTERRUPT (table 14.19)
        info.update(
            type="d-tx-interrupt",
            transmission_grant=take(2),
            request_permission=take(1),
            encryption_control=bool(take(1)),
            reserved=bool(take(1)),
        )
        if info["reserved"]:
            return False
        info["optional_elements"] = bool(take(1))
        return not info["optional_elements"]  # Transmitting party options are not covered.
    return False


# Table 29.39 and the GSM default extension alphabet (ETSI TS 100 900).
_GSM_DEFAULT = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM_EXTENSION = dict(zip((10, 20, 40, 41, 47, 60, 61, 62, 64, 101), "\f^{}\\[~]|€", strict=True))


def _gsm_text(data):
    # Tables 29.31 to 29.34: septets are packed low bits first into octets;
    # TETRA transports each resulting octet MSB first. Seven padding bits are
    # indistinguishable from an eighth septet, so do not strip a final @ or CR.
    packed = int.from_bytes(data, "little")
    count = len(data) * 8 // 7
    if packed >> (count * 7):
        return None
    text = []
    escaped = False
    for i in range(count):
        septet = (packed >> (i * 7)) & 127
        if escaped:
            char = _GSM_EXTENSION.get(septet)
            if char is None:
                return None
            text.append(char)
            escaped = False
        elif septet == 27:
            escaped = True
        else:
            text.append(_GSM_DEFAULT[septet])
    return None if escaped else "".join(text)


_FORWARD_ADDRESS_TYPES = {
    0: "sna",
    1: "ssi",
    2: "tsi",
    3: "external-subscriber-number",
    7: "none",
}


def _store_forward(data, start):
    """Tables 29.14, 29.18 and 29.25: optional validity and forward address."""
    if start >= len(data):
        return None, start
    header = data[start]
    control = {
        "validity_period": header >> 3,
        "forward_address_type": _FORWARD_ADDRESS_TYPES.get(header & 7),
    }
    if control["forward_address_type"] is None:
        return None, start
    at = start + 1
    kind = header & 7
    if kind == 0:
        if at + 1 > len(data):
            return None, at
        control["forward_address_sna"] = data[at]
        at += 1
    elif kind == 1:
        if at + 3 > len(data):
            return None, at
        control["forward_address_ssi"] = int.from_bytes(data[at : at + 3], "big")
        at += 3
    elif kind == 2:
        if at + 6 > len(data):
            return None, at
        control["forward_address_ssi"] = int.from_bytes(data[at : at + 3], "big")
        control["forward_address_extension"] = int.from_bytes(data[at + 3 : at + 6], "big")
        at += 6
    elif kind == 3:
        if at + 1 > len(data):
            return None, at
        digits = data[at]
        at += 1
        if not 1 <= digits <= 24:
            return None, at
        octets = (digits + 1) // 2
        if at + octets > len(data):
            return None, at
        number = []
        for i in range(octets):
            high, low = data[at + i] >> 4, data[at + i] & 15
            # Table 14.59: 0-9, *, # and +; 13-15 are reserved.
            high_digit = "0123456789*#+"[high] if high < 13 else None
            low_digit = "0123456789*#+"[low] if low < 13 else None
            if high_digit is None or low_digit is None:
                return None, at
            number.append(high_digit)
            if len(number) < digits:
                number.append(low_digit)
            elif low_digit != "0":
                return None, at
        at += octets
        control["forward_subscriber_number"] = "".join(number)
    return control, at


def _text_sdu(data, protocol):
    # Tables 29.14, 29.27 to 29.29 and 29.40. Protocol 130 carries SDS-TL.
    result = {}
    if protocol == 130:
        if len(data) < 4 or data[1] >> 4:
            return None  # Only SDS-TRANSFER carries a text SDU.
        header = data[1]
        result = {
            "message_reference": data[2],
            "delivery_report_request": (header >> 2) & 3,
            "short_form_report": not bool(header & 0x02),
        }
        start = 3
        if header & 0x01:
            control, start = _store_forward(data, start)
            if control is None:
                return None
            result["store_forward_control"] = control
        if start >= len(data):
            return None
        coding = data[start] & 127
        stamp_used = bool(data[start] & 128)
        start += 1
        if stamp_used:
            if start + 3 > len(data):
                return None
            stamp = int.from_bytes(data[start : start + 3], "big")
            if (
                stamp & 0x300000
                or not 1 <= ((stamp >> 16) & 15) <= 12
                or not ((stamp >> 11) & 31)
                or ((stamp >> 6) & 31) >= 24
                or (stamp & 63) >= 60
            ):
                return None
            result["timestamp"] = stamp
            start += 3
    else:
        if len(data) < 2 or data[1] & 128:
            return None
        coding, start = data[1], 2
    payload = data[start:]
    if coding == 0:
        text = _gsm_text(payload)
    elif coding == 1:
        text = payload.decode("latin-1")
    elif coding == 26:
        if payload.startswith((b"\xfe\xff", b"\xff\xfe")):
            return None
        try:
            text = payload.decode("utf-16-be")
        except UnicodeDecodeError:
            return None
    else:
        return None
    if text is None:
        return None
    result.update(text_coding=coding, text=text)
    return result


def _signed(bits, start, width):
    value = int(fourfsk.number(bits[start : start + width]))
    return value - (int(bits[start]) << width)


_ALTITUDE_ACCURACY_M = (1, 2, 5, 15, 50, 150, 300)


def _long_location(bits, size, info):
    """Long Location Report, ETSI TS 100 392-18-1 clause 6.2.2 and table 6.2."""
    at = 10

    def take(width):
        nonlocal at
        if width < 0 or at + width > size:
            raise ValueError
        value = int(fourfsk.number(bits[at : at + width]))
        at += width
        return value

    def signed(width):
        raw = take(width)
        return raw - ((raw >> (width - 1)) << width)

    def angle():
        return take(8) * 360 / 256

    def horizontal_accuracy():
        code = take(6)
        info["horizontal_uncertainty_code"] = code
        if code < 63:
            info["accuracy_m"] = round(2 * 1.2 ** (code + 5) - 4, 3)

    def altitude():
        kind = take(1)
        code = take(11)
        info["altitude_type"] = "wgs84" if kind == 0 else "user-defined"
        info["altitude_code"] = code
        if not code:
            return
        if code <= 1201:
            meters = -200 + code - 1
        elif code <= 1926:
            meters = 1000 + (code - 1201) * 2
        else:
            meters = 2450 + (code - 1926) * 75
        info["altitude_m"] = meters

    def altitude_accuracy():
        code = take(3)
        info["altitude_accuracy_code"] = code
        if code < 7:
            info["altitude_accuracy_m"] = _ALTITUDE_ACCURACY_M[code]

    def ellipse_axes():
        info["half_major_axis_code"] = take(6)
        info["half_minor_axis_code"] = take(6)
        info["angle_deg"] = angle()

    try:
        if take(4) != 3:  # Long location report extension.
            return False
        time_type = take(2)
        info["time_type"] = time_type
        if time_type == 1:
            info["time_elapsed_code"] = take(2)
        elif time_type == 2:
            info["position_time"] = {
                "day": take(5),
                "hour": take(5),
                "minute": take(6),
                "second": take(6),
            }
        elif time_type == 3:
            return False
        shape = take(4)
        info["location_shape"] = shape
        if shape == 0:
            positioned = False
        elif 1 <= shape <= 10:
            positioned = True
            info.update(
                longitude=signed(25) * (360 / 2**25),
                latitude=signed(24) * (180 / 2**24),
            )
            if shape == 2:
                horizontal_accuracy()
            elif shape == 3:
                ellipse_axes()
                info["confidence_level_code"] = take(3)
            elif shape == 4:
                altitude()
            elif shape == 5:
                horizontal_accuracy()
                altitude()
            elif shape == 6:
                ellipse_axes()
                altitude()
                info["confidence_level_code"] = take(3)
            elif shape == 7:
                horizontal_accuracy()
                altitude()
                altitude_accuracy()
            elif shape == 8:
                ellipse_axes()
                altitude()
                altitude_accuracy()
                info["confidence_level_code"] = take(3)
            elif shape == 9:
                info["inner_radius_code"] = take(16)
                info["outer_radius_code"] = take(16)
                info["start_angle_deg"] = angle()
                info["stop_angle_deg"] = angle()
                info["confidence_level_code"] = take(3)
            elif shape == 10:
                error = take(3)
                info["position_error"] = error
                if error == 7:
                    positioned = False
        else:
            return False
        velocity_type = take(3)
        info["velocity_type"] = velocity_type
        speed_kmh = None
        if velocity_type in (1, 2, 3, 4, 5, 6, 7):
            code = take(7)
            if code < 127:
                speed_kmh = float(code) if code < 29 else round(16 * 1.038 ** (code - 13), 1)
                info["speed_kmh"] = speed_kmh
                info["measurements"] = [{"name": "speed", "value": speed_kmh, "unit": "km/h"}]
        if velocity_type in (2, 4, 6, 7):
            info["horizontal_velocity_uncertainty"] = take(3)
        if velocity_type in (3, 4, 7):
            sign = take(1)
            code = take(7)
            if code < 127:
                vertical = float(code) if code < 29 else round(16 * 1.038 ** (code - 13), 1)
                info["vertical_speed_kmh"] = -vertical if sign else vertical
        if velocity_type in (4, 7):
            info["vertical_velocity_uncertainty"] = take(3)
        if velocity_type in (5, 6, 7):
            angle_code = take(8)
            info["direction_of_travel_code"] = angle_code
            if speed_kmh:
                info["course_deg"] = angle_code * 360 / 256
        if velocity_type in (6, 7):
            info["direction_uncertainty"] = take(3)
        info["acknowledgement_request"] = bool(take(1))
        if take(1):
            info["user_defined_data"] = take(8)
        else:
            info["reason_for_sending"] = take(8)
        type5 = []
        while at < size:
            identifier = take(5)
            length = take(6)
            if length == 0:
                extension = take(7)
                if not extension:
                    return False
                length = (extension + 7) * 8
            if at + length > size:
                return False
            raw = bits[at : at + length]
            at += length
            value = int(fourfsk.number(raw))
            item = {"identifier": identifier, "bits": length, "value": value}
            if length % 8 == 0:
                item["data_hex"] = np.packbits(raw).tobytes().hex()
            if identifier == 6 and length == 8:
                info["location_message_reference"] = value
            elif identifier == 12 and length == 8:
                info["result_code"] = value
            elif identifier == 13 and length == 16:
                info["sds_type_1"] = value
            elif identifier == 15 and length == 16:
                info["status_value"] = value
            elif identifier == 23 and length == 10:
                info["backlog_information_available"] = value
            else:
                type5.append(item)
        if type5:
            info["type5_elements"] = type5
    except ValueError:
        return False
    if positioned:
        info["position_format"] = "tetra-lip"
    return True


def _location(data, size, info):
    if size < 10:
        return False
    bits = np.unpackbits(np.frombuffer(data, dtype=np.uint8))[:size]
    pdu_type = int(fourfsk.number(bits[8:10]))
    if pdu_type == 0:
        # The short report has 76 bits after the eight-bit protocol identifier.
        if size != 84:
            return False
        error = int(fourfsk.number(bits[61:64]))
        info.update(
            longitude=_signed(bits, 12, 25) * (360 / 2**25),
            latitude=_signed(bits, 37, 24) * (180 / 2**24),
            position_error=error,
        )
        if error != 7:
            info.update(
                position_format="tetra-lip",
                **lip_motion(int(fourfsk.number(bits[64:71])), int(fourfsk.number(bits[71:75]))),
            )
        return True
    if pdu_type == 1:
        return _long_location(bits, size, info)
    return False


_EXTERNAL_SUBSCRIBER_DIGITS = "0123456789*#+"


def _sds_options(take, info, tail_ok=None):
    """Optional elements for D-SDS-DATA and D-STATUS (EN 300 392-2 tables 14.13, 14.14).

    Both PDUs have no Type 2 elements, so the M-bit follows the O-bit directly.
    Parse the clear external subscriber number and skip other length-delimited
    elements. If the optional section is malformed or does not end at the PDU
    boundary, keep the already decoded clear payload without adding optional
    fields.
    """
    info["optional_elements"] = bool(take(1))
    if not info["optional_elements"]:
        return
    parsed = {}
    try:
        more = take(1)
        while more:
            identifier = take(4)
            length = take(11)
            if not length:
                return
            if identifier == 2:  # External subscriber number, table 14.86.
                if length % 4 or not 4 <= length <= 96:
                    return
                digits = []
                for _ in range(length // 4):
                    digit = take(4)
                    if digit >= 13:  # Table 14.59: 13-15 are reserved.
                        return
                    digits.append(_EXTERNAL_SUBSCRIBER_DIGITS[digit])
                parsed["external_subscriber_number"] = "".join(digits)
            else:
                take(length)
            more = take(1)
    except ValueError:
        return
    if tail_ok is None or tail_ok():
        info.update(parsed)


def _cmce(take, info, tail_ok=None):
    info["certainty"] = "decoded"
    kind = take(5)
    info["cmce_pdu"] = kind
    if kind in (7, 11):
        return _call(take, info, kind)
    if kind in _PUBLIC_CALLS and _public_resource(info):
        return _public_call(take, info, kind)
    if "destination" in info and kind in (0, 1, 2, 3, 4, 5, 6, 9, 10, 12, 13):
        info["_exact_pdu"] = True
        return _cmce_call_control(take, info, kind)
    if kind not in (8, 15):
        return False
    party = take(2)
    if party not in (1, 2):
        return False
    source = take(24)
    extension = take(24) if party == 2 else None
    prefix = "broadcast-" if "broadcast_address" in info else ""
    if kind == 8:
        info.update(type=prefix + "status", status=take(16))
    elif not _sds(take, info, prefix):
        return False
    if not info.get("payload_skipped"):
        _sds_options(take, info, tail_ok)
    info.update(calling_party_type=party, source=source)
    if extension is not None:
        info.update(
            calling_party_extension=extension,
            source_mcc=extension >> 14,
            source_mnc=extension & 16383,
        )
        info["parties"].append(
            {
                "scheme": "tetra-tsi",
                "role": "sender",
                "value": f"{extension >> 14}-{extension & 16383}-{source}",
            }
        )
    else:
        info["parties"].append({"scheme": "tetra-ssi", "role": "sender", "value": str(source)})
    return True


def _sds(take, info, prefix):
    form = take(2)
    size = take(11) if form == 3 else 16 << form
    if form == 3 and size < 8:
        return False
    info.update(type=prefix + "sds", short_data_type=form, data_bits=size)
    data = bytearray(take(8) for _ in range(size // 8))
    if size % 8:
        data.append(take(size % 8) << (8 - size % 8))
    if form == 3:
        protocol = data[0]
        info["protocol_id"] = protocol
        # Encrypted SDS, key management, authentication and nested messages are opaque.
        if protocol in (1, 7, 8, 12, 136, 140):
            info.update(encrypted=protocol in (8, 136), payload_skipped=True)
            return True
        if "destination" in info and protocol not in (2, 9, 10, 130):
            # Do not retain unknown addressed application payloads.
            return False
        if protocol == 10 and not _location(data, size, info) and "destination" in info:
            return False
        if protocol in (2, 9, 130):
            if size < 16 or size % 8:
                return False
            decoded = _text_sdu(data, protocol)
            if decoded is None or not decoded["text"]:
                return False
            info.update(decoded)
    info["data_hex"] = data.hex()
    return True


def _network(take, info, tail_ok=None):
    # Only clear MAC-RESOURCE headers with a subscriber identity, not a management address.
    for key, width in (
        ("fill", 1),
        ("grant_position", 1),
        ("encryption_mode", 2),
        ("random_access", 1),
        ("length", 6),
        ("address_type", 3),
    ):
        info[key] = take(width)
    if info["address_type"] not in (1, 5, 6):
        return False
    destination = take(24)
    if destination == _ALL_STATIONS:
        info["broadcast_address"] = destination
    else:
        # A destination SSI can be individual or group. Do not infer which from its value.
        info["destination"] = destination
        info["parties"].append(
            {"scheme": "tetra-ssi", "role": "receiver", "value": str(destination)}
        )
    if info["address_type"] == 5:
        info["event_label"] = take(10)
    if info["address_type"] == 6:
        info["usage_marker"] = take(6)
    if take(1):
        info["power_control"] = take(4)
    if take(1):
        info["slot_grant"] = take(8)
    allocation = bool(take(1))
    if info["encryption_mode"]:
        # Table 21.55: the MAC header stays clear, while the channel allocation
        # element and TM-SDU may be encrypted. Keep the clear header, skip ciphertext.
        info.update(
            type="mac-resource",
            encrypted=True,
            payload_skipped=True,
            certainty="decoded",
        )
        if allocation:
            info["channel_allocation_encrypted"] = True
        return True
    if allocation:
        # Standard (non-augmented) channel allocation, table 21.87.
        info.update(allocation_type=take(2), assigned_slots=take(4), direction=take(2))
        if not info["direction"]:
            return False
        info.update(clch_permission=take(1), cell_change=take(1), carrier=take(12))
        if take(1):
            info["carrier_extension"] = take(10)
        info["monitoring_pattern"] = take(2)
        if not info["monitoring_pattern"]:
            info["frame_18_monitoring"] = take(2)
    if take(4) != 2:  # BL-UDATA
        return False
    discriminator = take(3)
    if discriminator == 1 and "destination" in info:
        info["_exact_pdu"] = True
        return _mm(take, info)
    if discriminator == 2:
        return _cmce(take, info, tail_ok)
    if discriminator != 5 or "broadcast_address" not in info:
        return False
    kind = take(3)
    info["mle_pdu"] = kind
    if kind == 2:
        info["type"] = "network-broadcast"
        _reselection(take, info)
        info["cell_load_ca"] = take(2)
        if take(1):
            if take(1):
                _time(take, info)
            if take(1):
                info["neighbours"] = [_ca_cell(take) for _ in range(take(3))]
    elif kind == 3:
        info["type"] = "network-extension"
        if take(1):
            _channels(take, info, 5)
    elif kind == 7:
        extension = take(4)
        info["mle_extension"] = extension
        if extension == 1:
            info["type"] = "network-remove"
            if take(1):
                _remove(take, info)
        elif extension == 0:
            info.update(type="network-da", reserved=take(3))
            if take(1):
                if take(1):
                    info["reserved_da"] = take(14)
                if take(1):
                    info["identifier_da"] = take(8)
                if take(1):
                    _reselection(take, info)
                if take(1):
                    info["cell_load_da"] = take(3)
                if take(1):
                    _time(take, info)
                if take(1):
                    info["ca_cell"] = _ca_cell(take)
                if take(1):
                    info["neighbours_da"] = [_da_cell(take) for _ in range(take(3))]
                _channels(take, info, 8)
        else:
            return False
    else:
        return False
    return True


def _fragment(bits, place, pending):
    # EN 300 392-2 tables 21.55, 21.57 and 21.59, clause 23.4.3 and
    # its fill bit deletion rule. Only consecutive SCH/F blocks in the same cell and slot.
    # A missing or bad block breaks the chain, even across a reader window.
    step = 4 * radio.SLOT
    tolerance = 2 * radio.SPS
    previous = None
    for start in list(pending):
        age = place - start
        if age >= step - tolerance:
            part = pending.pop(start)
            if age <= step + tolerance:
                previous = part
    kind = int(fourfsk.number(bits[:3]))
    if kind < 2:
        # Plain SSI, no optional MAC fields, BL-UDATA, CMCE D-SDS-DATA,
        # 24-bit sender, type 4 short text. Do not queue other applications.
        if (
            bits[4:6].any()
            or int(fourfsk.number(bits[7:16])) != 0b111111001
            or int(fourfsk.number(bits[40:57])) != 0b00000100100111101
            or not bits[81:83].all()
            or int(fourfsk.number(bits[94:102])) not in (2, 9)
        ):
            return None
        offset, count, fill = 0, 1, bits[2]
    elif previous is not None:
        earlier, count = previous
        count += 1
        fill = bits[3]
        offset = 4
        if kind == 3:
            # No slot grant or channel allocation. Ignore any following PDU.
            length = int(fourfsk.number(bits[5:11])) * 8
            if not 13 <= length <= len(bits) or bits[11:13].any():
                return None
            bits = bits[:length]
            offset = 13
    else:
        return None
    if fill:
        markers = np.flatnonzero(bits[offset:])
        if not markers.size:
            return None
        bits = bits[: offset + markers[-1]]
    if kind < 2:
        if len(bits) < 102:
            return None
    else:
        if kind == 2 and len(bits) == offset:
            return None
        bits = np.concatenate((earlier, bits[offset:]))
    if len(bits) > 43 + 2632:  # MAC header plus N.202
        return None
    if kind == 3:
        return bits, count
    pending[place] = bits, count
    return None


def _broadcast(bits: np.ndarray, cell: dict, pending=None, place=0) -> dict | None:
    if fourfsk.crc16(bits, start=65535) != 0x1D0F:
        return None
    half = len(bits) == 140
    if half and int(fourfsk.number(bits[:4])) == 8:
        return _sysinfo(bits, cell)
    bits = bits[:-16]
    fragments = 0
    if pending is not None and not bits[0] and (bits[1] or bits[7:13].all()):
        joined = _fragment(bits, place, pending)
        if joined is None:
            return None
        bits, fragments = joined
    at = 0
    limit = len(bits)

    def take(n):
        nonlocal at
        at += n
        if at > limit:
            raise ValueError
        return int(fourfsk.number(bits[at - n : at]))

    info: dict = {
        "variant": "sch-hd" if half else "sch-f",
        "parties": cell["parties"].copy(),
        "measurements": [],
    }

    def optional_tail_ok():
        # The optional section must end at the length boundary or immediately
        # before the clause 23.4.3 fill marker and trailing zeroes.
        if info.get("fill"):
            markers = np.flatnonzero(bits[:limit])
            return bool(markers.size) and at == int(markers[-1]) and not bits[at + 1 : limit].any()
        return at == limit

    try:
        kind = take(2)
        if kind == 2 and take(2) == 1:
            info.update(type="access-define", assigned=take(1), access_code=take(2))
            _access(take, info)
            option = take(2)
            info["optional_flag"] = option
            if option == 1:
                info["subscriber_class"] = take(16)
            if option == 2:
                info["gssi"] = take(24)
                info["parties"].append(
                    {"scheme": "tetra-group", "role": "group", "value": str(info["gssi"])}
                )
            if take(3) != 4:
                return None
            limit = at
        elif kind == 0:
            if not fragments:
                limit = 8 * int(fourfsk.number(bits[7:13]))
            if limit > len(bits) or not _network(take, info, optional_tail_ok):
                return None
            if fragments:
                if at != limit or info["optional_elements"]:
                    return None
                info["fragments"] = fragments
        else:
            return None
    except ValueError:
        return None
    # Other PDUs in this block may be protected. Retain only the parsed PDU.
    if info.get("payload_skipped"):
        return info
    exact_pdu = info.pop("_exact_pdu", False)
    if exact_pdu and not fragments:
        # Clause 23.4.3: the parsed PDU must end at the length boundary or
        # immediately before the one-bit fill marker and trailing zeroes.
        if info["fill"]:
            if at >= limit or not bits[at] or bits[at + 1 : limit].any():
                return None
        elif at != limit:
            return None
    info.update(frame_bits=limit, frame_hex=np.packbits(bits[:limit]).tobytes().hex())
    return info


def _normal(step, anchors, base, start, chains):
    # Positions in the fragment clock are absolute samples at the radio rate.
    origin = base * radio.RATE // RATE
    for name in ("n", "p"):
        match = radio._match(step, radio.PATTERNS[name])
        by_cell = {}
        for place in radio._peaks(match, 0.87):
            if place < 115 * radio.SPS or place + 127 * radio.SPS > len(step):
                continue
            # Y begins 107 symbols into its slot, N/P begins at 122.
            anchor, cell = min(anchors, key=lambda pair: abs(place - pair[0]))
            delta = (place - anchor) / radio.SPS - 15
            if abs(delta - round(delta / 255) * 255) > 2 or abs(delta) > 20000:
                continue
            bb = np.r_[
                step[place - 7 * radio.SPS : place : radio.SPS],
                step[place + 11 * radio.SPS : place + 19 * radio.SPS : radio.SPS],
            ]
            if assignment := _assign(
                bb * np.exp(-1j * np.angle(match[place])), cell, round(delta / 255)
            ):
                yield int(place) - 7 * radio.SPS, assignment
            key = cell["mcc"], cell["mnc"], cell["colour_code"]
            by_cell.setdefault(key, (cell, []))[1].append(place)
        for key, (cell, places) in by_cell.items():
            offsets = np.r_[np.arange(-115, -7), np.arange(19, 127)]
            values = step[np.array(places)[:, None] + radio.SPS * offsets]
            values *= np.exp(-1j * np.angle(match[places]))[:, None]
            if name == "p":
                values = values.reshape(-1, 108)
            pending = chains.setdefault(key, {}) if name == "n" else None
            for i, bits in enumerate(_sch(values, cell)):
                place = int(places[i if name == "n" else i // 2])
                offset = 19 if name == "p" and i % 2 else -115
                pos = place + offset * radio.SPS
                # Padding aids acquisition, but only the owning window may
                # advance a chain. Use the same timestamp as the output filter.
                at = base + round(pos * RATE / radio.RATE)
                if not start <= at < start + 4 * RATE:
                    continue
                if info := _broadcast(bits, cell, pending, origin + place):
                    yield pos, info


def _sysinfo(bits: np.ndarray, cell: dict) -> dict:
    def field(start: int, size: int) -> int:
        return int(fourfsk.number(bits[start : start + size]))

    info: dict = {
        "type": "sysinfo",
        "variant": "sch-hd",
        "frame_bits": 140,
        "frame_hex": np.packbits(bits).tobytes().hex(),
        "parties": cell["parties"],
        "main_carrier": field(4, 12),
        "band": field(16, 4),
        "offset": field(20, 2),
        "duplex_spacing": field(22, 3),
        "reverse_operation": field(25, 1),
        "secondary_channels": field(26, 2),
        "ms_txpwr_max_cell": field(28, 3),
        "rxlev_access_min": field(31, 4),
        "access_parameter": field(35, 4),
        "downlink_timeout": field(39, 4),
        "key_id_flag": field(43, 1),
        "key_id" if bits[43] else "hyperframe": field(44, 16),
        "optional_flag": field(60, 2),
        "optional_value": field(62, 20),
        "location_area": field(82, 14),
        "subscriber_class": field(96, 16),
    }
    if info["optional_flag"] < 2:
        info["common_frames"] = field(62, 20)
    elif info["optional_flag"] == 3:
        section = field(73, 2)
        info.update(
            security_information=field(62, 8),
            sds_addressing=field(70, 2),
            gck_supported=field(72, 1),
            section=section,
            section_bits=field(75, 7),
        )
        labels = (
            (
                "data_priority",
                "extended_advanced_links",
                "qos",
                "d8psk",
                "section_2",
                "section_3",
                "section_4",
            ),
            ("qam_25", "qam_50", "qam_100", "qam_150"),
        )
        if section < 2:
            for i, key in enumerate(labels[section]):
                info[key] = bool(bits[75 + i])
    else:
        info.update(
            immediate=field(62, 4),
            waiting_time=field(66, 4),
            attempts=field(70, 4),
            frame_length_factor=field(74, 1),
            slot_pointer=field(75, 4),
            minimum_priority=field(79, 3),
        )
    for i, name in enumerate(
        (
            "registration",
            "deregistration",
            "priority_cell",
            "minimum_mode",
            "migration",
            "roaming",
            "voice",
            "circuit_data",
            "conp",
            "sclnp",
            "air_interface_encryption",
            "advanced_link",
        )
    ):
        info[name] = bool(bits[112 + i])
    hz = (
        info["band"] * 100000000
        + info["main_carrier"] * 25000
        + (0, 6250, -6250, 12500)[info["offset"]]
    )
    info["measurements"] = [{"name": "main_carrier", "value": hz, "unit": "Hz"}]
    return info


def blocks(iq: IQ, *, partials: bool = False) -> Iterator[tuple[int, dict]]:
    """Time is the start of the 120-bit block, before the sync training sequence."""
    # One channel per invocation. A continuation is due one frame later.
    # Drop stale cells even when the next window has no sync or fragments.
    chains = {}
    for start in range(0, len(iq), 4 * RATE):
        earliest = start * radio.RATE // RATE - 4 * radio.SLOT - 2 * radio.SPS
        chains = {
            key: pending for key, pending in chains.items() if pending and max(pending) >= earliest
        }
        base = max(0, start - RATE // 10)
        part = iq[base : start + 4 * RATE + RATE // 10]
        if len(part) < RATE // 200:
            continue
        turn = np.angle(np.vdot(part[:-1], part[1:]))
        if abs(turn) * RATE / (2 * np.pi) > 3200:
            continue
        step = radio._changes(part, RATE)
        match = radio._match(step, radio.PATTERNS["y"])
        places = radio._peaks(match, 0.85)
        places = places[places >= 60 * radio.SPS]
        if not len(places):
            continue
        symbols = step[places[:, None] + radio.SPS * np.arange(-60, 0)]
        symbols *= np.exp(-1j * np.angle(match[places]))[:, None]
        soft = np.stack([symbols.imag, symbols.real], axis=2).reshape(-1, 120)
        coded = (soft * radio._scrambling())[:, 11 * np.arange(1, 121) % 120]
        anchors = []
        for place, row, received in zip(places, radio._viterbi(coded), coded, strict=True):
            bits = np.asarray(row, dtype=np.uint8)
            sample = base + round((int(place) - 60 * radio.SPS) * RATE / radio.RATE)
            if not radio._checks(bits):
                if partials and start <= sample < start + 4 * RATE:
                    try:
                        fields = _sync(bits)
                    except IndexError, KeyError, TypeError, ValueError:
                        fields = {}
                    if fields:
                        raw = np.packbits(bits[:120]).tobytes()
                        fields = {
                            "type": "sync",
                            "variant": "bsch",
                            "frame": fields.get("frame"),
                            "multiframe": fields.get("multiframe"),
                            "mcc": fields.get("mcc"),
                            "mnc": fields.get("mnc"),
                            "frame_hex": raw.hex(),
                            "bytes": list(raw),
                            "bytes_hex": raw.hex(),
                            "frame_bits": 120,
                        }
                        yield (
                            sample,
                            {
                                "passed": False,
                                "partial_decode": {
                                    "reason": "check_failed",
                                    "corrected": 0,
                                    "fields": list(fields),
                                },
                                "decoded": fields,
                            },
                        )
                continue
            # A lone CRC cannot establish an isolated hit. Bound the distance to
            # the transmitted codeword after puncturing (clause 8.2).
            padded = np.pad(bits, (4, 0))
            first = bits ^ padded[3:-1] ^ padded[:-4]
            second = bits ^ padded[2:-2] ^ padded[1:-3] ^ padded[:-4]
            sent = np.column_stack((first[::2], second[::2], first[1::2])).ravel()
            errors = int(np.count_nonzero(sent != (received < 0)))
            if errors > 5:
                continue
            fields = _sync(bits)
            if not 1 <= fields["frame"] <= 18 or not 1 <= fields["multiframe"] <= 60:
                continue
            fields.update(
                type="sync",
                variant="bsch",
                corrected_bits=errors,
                frame_hex=np.packbits(bits[:76]).tobytes().hex(),
                frame_bits=76,
                parties=[
                    {
                        "role": "network",
                        "scheme": "tetra-network",
                        "value": f"{fields['mcc']}:{fields['mnc']}",
                    }
                ],
            )
            anchors.append((int(place), fields))
            if start <= sample < start + 4 * RATE:
                yield sample, fields
            bbstart = int(place) + 19 * radio.SPS
            bb = step[bbstart : bbstart + 15 * radio.SPS : radio.SPS]
            when = base + round(bbstart * RATE / radio.RATE)
            if start <= when < start + 4 * RATE and (
                assignment := _assign(bb * np.exp(-1j * np.angle(match[place])), fields, 0)
            ):
                yield when, assignment
            first = int(place) + 34 * radio.SPS
            values = step[first : first + 108 * radio.SPS : radio.SPS] * np.exp(
                -1j * np.angle(match[place])
            )
            at = sample + round(94 * RATE / radio.SYMBOL_RATE)
            if (
                len(values) == 108
                and start <= at < start + 4 * RATE
                and (info := _broadcast(_sch(values[None], fields)[0], fields))
            ):
                yield at, info
        if anchors:
            for pos, info in _normal(step, anchors, base, start, chains):
                at = base + round(pos * RATE / radio.RATE)
                if start <= at < start + 4 * RATE:
                    yield at, info


def read(iq: IQ, cut: Cut, hz: int, *, partials: bool = False) -> Batch:
    batch = Batch()
    for sample, fields in blocks(iq, partials=partials):
        if "partial_decode" in fields:
            row = {
                "utc": (cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)).isoformat(),
                "frequency_hz": hz,
                "sample_offset": cut.first + round(sample * cut.rate / RATE),
                "decoder": "tetra-bsch",
                "decoder_version": str(VERSION),
                "mode": "tetra",
                "passed": fields["passed"],
                "partial_decode": fields["partial_decode"],
                "decoded": fields["decoded"],
            }
            batch.messages.append(row)
            continue
        row = {
            "utc": (cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)).isoformat(),
            "frequency_hz": hz,
            "sample_offset": cut.first + round(sample * cut.rate / RATE),
            "decoder": "tetra-bsch",
            "decoder_version": str(VERSION),
            "mode": "tetra",
            "check": "BSCH RCPC and CRC16"
            if fields["type"] == "sync"
            else "BSCH CRC16 and AACH RM"
            if fields["type"] == "access-assign"
            else "BSCH and SCH CRC16",
            "passed": True,
            "decoded": fields,
        }
        if fields.get("position_format") == "tetra-lip":
            # The position writer also saves the checked SDS parent message.
            batch.positions.append(
                dict(
                    row,
                    format="tetra-lip",
                    latitude=fields["latitude"],
                    longitude=fields["longitude"],
                )
            )
        else:
            batch.messages.append(row)
    return batch
