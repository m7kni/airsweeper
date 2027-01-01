"""IEEE 802.15.4-2015 sections 7.2 and 9, after the SUN-FSK FCS passes.

Wi-SUN header/payload IEs, Zigbee NWK/APS and beacon fields follow Wireshark
packet-wisun.c, packet-ieee802154.c, packet-zbee-nwk.c, packet-zbee-aps.c and
packet-thread.c. Checked MAC frames whose security level does not encrypt the
payload keep their bytes in ``frame_hex``; encrypted frames keep only parsed
headers and omit ``frame_hex``.
"""

_ZIGBEE_DEFAULT_KEY = bytes.fromhex("5a6967426565416c6c69616e63653039")
_ZIGBEE_APS_KEY_TYPES = {
    0x00: "trust_center_master",
    0x01: "standard_network",
    0x02: "application_master",
    0x03: "application_link",
    0x04: "trust_center_link",
    0x05: "high_security_network",
    0xB0: "ephemeral_global_auth",
    0xB1: "ephemeral_unique_auth",
    0xB2: "basic_auth",
    0xB3: "admin_auth",
}


def header(psdu: bytes) -> dict:
    """Read checked MAC headers, keeping ``frame_hex`` unless the payload is encrypted."""
    try:
        return _read(psdu[:-2])
    except ValueError:
        return {}


def _aes_block(key: bytes, block: bytes) -> bytes:
    from airsweeper.lora_body import _aes128_encrypt_block

    return _aes128_encrypt_block(key, block)


def _zigbee_hash(data: bytes) -> bytes:
    output = bytes(16)
    pos = 0
    while pos + 16 <= len(data):
        block = data[pos : pos + 16]
        output = bytes(a ^ b for a, b in zip(_aes_block(output, block), block, strict=True))
        pos += 16
    tail = bytearray(data[pos:])
    tail.append(0x80)
    while len(tail) != 14:
        tail.append(0)
    tail.extend(((len(data) * 8) >> 8 & 0xFF, len(data) * 8 & 0xFF))
    return bytes(a ^ b for a, b in zip(_aes_block(output, bytes(tail)), tail, strict=True))


def _zigbee_key_hash(key: bytes, byte: int) -> bytes:
    inner = bytes(b ^ 0x36 for b in key) + bytes([byte])
    outer = bytes(b ^ 0x5C for b in key)
    return _zigbee_hash(outer + _zigbee_hash(inner))


def _ccm_decrypt(
    key: bytes, nonce: bytes, aad: bytes, ciphertext: bytes, mic_len: int, mic: bytes
) -> bytes | None:
    if len(nonce) != 13 or len(mic) != mic_len:
        return None
    a0 = bytes([0x01]) + nonce + bytes(2)
    s0 = _aes_block(key, a0)
    tag = bytes(a ^ b for a, b in zip(mic, s0[:mic_len], strict=True))
    plain = bytearray()
    for index, offset in enumerate(range(0, len(ciphertext), 16), 1):
        stream = _aes_block(key, bytes([0x01]) + nonce + index.to_bytes(2, "big"))
        chunk = ciphertext[offset : offset + 16]
        plain.extend(a ^ b for a, b in zip(chunk, stream, strict=False))
    if mic_len == 0:
        return bytes(plain)
    flags = (0x40 if aad else 0) | (((mic_len - 2) // 2) << 3) | 0x01
    x = _aes_block(key, bytes([flags]) + nonce + len(plain).to_bytes(2, "big"))

    def mac_block(block: bytes) -> None:
        nonlocal x
        x = _aes_block(key, bytes(a ^ b for a, b in zip(x, block, strict=True)))

    if aad:
        auth = len(aad).to_bytes(2, "big") + aad
        auth += bytes(-len(auth) % 16)
        for offset in range(0, len(auth), 16):
            mac_block(auth[offset : offset + 16])
    body = bytes(plain) + bytes(-len(plain) % 16)
    for offset in range(0, len(body), 16):
        mac_block(body[offset : offset + 16])
    return bytes(plain) if x[:mic_len] == tag else None


def _parse_schedule(body: bytes, *, broadcast: bool) -> dict:
    out: dict = {}
    pos = 0
    if broadcast:
        if len(body) < 6:
            return out
        out["broadcast_interval"] = int.from_bytes(body[0:4], "little")
        out["broadcast_schedule_id"] = int.from_bytes(body[4:6], "little")
        pos = 6
    if pos + 4 > len(body):
        return out
    out["dwell_interval"] = body[pos]
    out["clock_drift"] = body[pos + 1]
    out["timing_accuracy"] = body[pos + 2]
    control = body[pos + 3]
    pos += 4
    out["channel_control"] = control
    plan = control & 7
    function = (control >> 3) & 7
    exclude = (control >> 6) & 3
    out["channel_plan"] = plan
    out["channel_function"] = function
    out["channel_exclude"] = exclude
    if plan == 0 and pos + 2 <= len(body):
        out["regulatory_domain"] = body[pos]
        out["operating_class"] = body[pos + 1]
        pos += 2
    elif plan == 1 and pos + 6 <= len(body):
        raw = int.from_bytes(body[pos : pos + 4], "little")
        out["frequency_khz"] = raw & 0xFFFFFF
        out["channel_spacing"] = (raw >> 24) & 0xF
        out["number_channels"] = int.from_bytes(body[pos + 4 : pos + 6], "little")
        pos += 6
    elif plan == 2 and pos + 2 <= len(body):
        out["regulatory_domain"] = body[pos]
        out["channel_plan_id"] = body[pos + 1]
        pos += 2
    if function == 0 and pos + 2 <= len(body):
        out["fixed_channel"] = int.from_bytes(body[pos : pos + 2], "little")
        pos += 2
    elif function == 3 and pos + 1 <= len(body):
        count = body[pos]
        pos += 1
        out["hop_count"] = count
        out["hop_list"] = list(body[pos : pos + count])
        pos = min(len(body), pos + count)
    if exclude == 1 and pos + 1 <= len(body):
        count = body[pos]
        pos += 1
        ranges = []
        for _ in range(count):
            if pos + 4 > len(body):
                break
            ranges.append(
                [
                    int.from_bytes(body[pos : pos + 2], "little"),
                    int.from_bytes(body[pos + 2 : pos + 4], "little"),
                ]
            )
            pos += 4
        out["exclude_ranges"] = ranges
    elif exclude == 2:
        out["exclude_mask"] = body[pos:].hex()
    return out


def _merge_wisun(wisun: dict, parsed: dict) -> None:
    for key, value in parsed.items():
        wisun.setdefault(key, value)


def _parse_wisun_payload_ie(content: bytes, result: dict) -> None:
    wisun = result.setdefault("wisun", {})
    pos = 0
    while pos + 2 <= len(content):
        descriptor = int.from_bytes(content[pos : pos + 2], "little")
        pos += 2
        if descriptor & 0x8000:
            element, length = (descriptor >> 11) & 0xF, descriptor & 0x7FF
        else:
            element, length = (descriptor >> 8) & 0x7F, descriptor & 0xFF
        if pos + length > len(content):
            break
        body = content[pos : pos + length]
        pos += length
        if descriptor & 0x8000:
            if element == 1:
                parsed = _parse_schedule(body, broadcast=False)
                wisun["us"] = parsed
                _merge_wisun(wisun, parsed)
            elif element == 2:
                parsed = _parse_schedule(body, broadcast=True)
                wisun["bs"] = parsed
                _merge_wisun(wisun, parsed)
        else:
            if element == 4 and len(body) >= 5:
                pan_size = int.from_bytes(body[0:2], "little")
                routing_cost = int.from_bytes(body[2:4], "little")
                flags = body[4]
                pan = {
                    "pan_size": pan_size,
                    "routing_cost": routing_cost,
                    "flags": flags,
                    "use_parent_bsie": bool(flags & 0x01),
                    "routing_method": (flags >> 1) & 0x01,
                    "routing_method_name": "RPL" if flags & 0x02 else "MHDS",
                    "lfn_window_style": (flags >> 2) & 0x01,
                    "version": (flags >> 5) & 0x07,
                }
                wisun["pan"] = pan
                _merge_wisun(wisun, pan)
                wisun.setdefault("pan_flags", flags)
            elif element == 5:
                name = body.decode("ascii", "replace").rstrip("\x00")
                wisun["netname"] = name
                wisun["network_name"] = name


def _parse_tlvs(data: bytes) -> list[dict]:
    out = []
    pos = 0
    while pos + 2 <= len(data):
        kind = data[pos]
        length = data[pos + 1] + 1
        pos += 2
        if pos + length > len(data):
            break
        out.append({"type": kind, "value_hex": data[pos : pos + length].hex()})
        pos += length
    return out


_MAC_COMMANDS = {
    0x01: ("association_request", "Association Request"),
    0x02: ("association_response", "Association Response"),
    0x03: ("disassociation_notification", "Disassociation Notification"),
    0x04: ("data_request", "Data Request"),
    0x05: ("pan_id_conflict_notification", "PAN ID Conflict Notification"),
    0x06: ("orphan_notification", "Orphan Notification"),
    0x07: ("beacon_request", "Beacon Request"),
    0x08: ("coordinator_realignment", "Coordinator Realignment"),
    0x09: ("gts_request", "GTS Request"),
    0x0A: ("trle_management_request", "TRLE Management Request"),
    0x0B: ("trle_management_response", "TRLE Management Response"),
    0x24: ("vendor_specific", "Vendor Specific"),
}


def _parse_mac_command(data: bytes, pos: int, end: int, result: dict, mac: dict) -> None:
    if pos >= end:
        return
    command_id = data[pos]
    pos += 1
    name, label = _MAC_COMMANDS.get(command_id, (f"unknown_{command_id:02x}", "Unknown Command"))
    command: dict = {"id": command_id, "name": name, "label": label}
    body = data[pos:end]
    if command_id == 0x01 and body:
        cap = body[0]
        command.update(
            capability=cap,
            alternate_pan_coordinator=bool(cap & 0x01),
            device_type="ffd" if cap & 0x02 else "rfd",
            power_source="mains" if cap & 0x04 else "battery",
            receiver_on_idle=bool(cap & 0x08),
            security_capable=bool(cap & 0x40),
            allocate_address=bool(cap & 0x80),
        )
    elif command_id == 0x02 and len(body) >= 3:
        status = body[2]
        command.update(
            short_address=f"{int.from_bytes(body[0:2], 'little'):04x}",
            status=status,
            status_name=("success", "pan_full", "pan_denied")[status] if status < 3 else "reserved",
        )
    elif command_id == 0x03 and body:
        command["reason"] = body[0]
    elif command_id == 0x08 and len(body) >= 7:
        command.update(
            pan_id=f"{int.from_bytes(body[0:2], 'little'):04x}",
            coordinator=f"{int.from_bytes(body[2:4], 'little'):04x}",
            channel=body[4],
            short_address=f"{int.from_bytes(body[5:7], 'little'):04x}",
        )
        if len(body) >= 8:
            command["channel_page"] = body[7]
    elif command_id == 0x09 and body:
        chars = body[0]
        command.update(
            characteristics=chars,
            length=chars & 0x0F,
            direction="receive" if chars & 0x10 else "transmit",
            type="allocate" if chars & 0x20 else "deallocate",
        )
    elif command_id == 0x24 and len(body) >= 3:
        command["vendor_oui"] = f"{int.from_bytes(body[0:3], 'little'):06x}"
    mac["command_id"] = command_id
    mac["command"] = name
    result["command"] = command
    result["mac_command"] = command
    result["command_id"] = command_id
    result["command_name"] = name


def _parse_beacon(data: bytes, pos: int, end: int, result: dict) -> None:
    if pos + 4 > end:
        return
    beacon: dict = {}
    spec = int.from_bytes(data[pos : pos + 2], "little")
    gts_spec = data[pos + 2]
    pos += 3
    beacon.update(
        beacon_order=spec & 0x0F,
        superframe_order=(spec >> 4) & 0x0F,
        final_cap_slot=(spec >> 8) & 0x0F,
        battery_life_extension=bool(spec & 0x1000),
        pan_coordinator=bool(spec & 0x4000),
        association_permit=bool(spec & 0x8000),
        permit_join=bool(spec & 0x8000),
        gts_count=gts_spec & 0x07,
        gts_permit=bool(gts_spec & 0x80),
    )
    gts_count = gts_spec & 0x07
    if gts_count:
        need = 1 + gts_count * 3
        if pos + need > end:
            result["beacon"] = beacon
            return
        beacon["gts_directions"] = data[pos]
        pos += 1
        descriptors = []
        for _ in range(gts_count):
            descriptors.append(
                {
                    "address": f"{int.from_bytes(data[pos : pos + 2], 'little'):04x}",
                    "slot": data[pos + 2] & 0x0F,
                    "length": (data[pos + 2] >> 4) & 0x0F,
                }
            )
            pos += 3
        beacon["gts_descriptors"] = descriptors
    if pos + 1 > end:
        result["beacon"] = beacon
        return
    pending_spec = data[pos]
    pos += 1
    beacon.update(
        pending_short=pending_spec & 0x07,
        pending_long=(pending_spec >> 4) & 0x07,
    )
    short_count, long_count = pending_spec & 0x07, (pending_spec >> 4) & 0x07
    need = short_count * 2 + long_count * 8
    if pos + need > end:
        result["beacon"] = beacon
        return
    if short_count:
        beacon["pending_short_addresses"] = [
            f"{int.from_bytes(data[pos + i * 2 : pos + i * 2 + 2], 'little'):04x}"
            for i in range(short_count)
        ]
        pos += short_count * 2
    if long_count:
        beacon["pending_long_addresses"] = [
            data[pos + i * 8 : pos + i * 8 + 8][::-1].hex() for i in range(long_count)
        ]
        pos += long_count * 8
    payload = data[pos:end]
    if not payload:
        result["beacon"] = beacon
        return
    protocol = payload[0]
    beacon["protocol_id"] = protocol
    if protocol == 0x00 and len(payload) >= 11:
        value = int.from_bytes(payload[1:3], "little")
        beacon.update(
            protocol="zigbee",
            stack_profile=value & 0x0F,
            protocol_version=(value >> 4) & 0x0F,
            router_capacity=bool(value & 0x0400),
            network_depth=(value >> 11) & 0x0F,
            end_device_capacity=bool(value & 0x8000),
            epid=payload[3:11][::-1].hex(),
        )
        beacon["extended_pan_id"] = beacon["epid"]
        offset = 11
        if len(payload) >= offset + 3:
            beacon["tx_offset"] = int.from_bytes(payload[offset : offset + 3], "little")
            offset += 3
            if len(payload) >= offset + 1:
                beacon["update_id"] = payload[offset]
                offset += 1
        if len(payload) > offset:
            beacon["tlvs"] = _parse_tlvs(payload[offset:])
    elif protocol == 0x03 and len(payload) >= 26:
        flags = payload[1]
        beacon.update(
            protocol="thread",
            joining=bool(flags & 0x01),
            native=bool(flags & 0x08),
            version=(flags >> 4) & 0x0F,
            network_name=payload[2:18].decode("ascii", "replace").rstrip("\x00"),
            epid=payload[18:26].hex(),
        )
        beacon["network_id"] = beacon["network_name"]
        beacon["extended_pan_id"] = beacon["epid"]
        beacon["permit_join"] = bool(flags & 0x01)
        offset = 26
        if len(payload) > offset:
            tlvs = []
            pos2 = offset
            while pos2 + 2 <= len(payload):
                kind, length = payload[pos2], payload[pos2 + 1]
                pos2 += 2
                if pos2 + length > len(payload):
                    break
                value = payload[pos2 : pos2 + length]
                pos2 += length
                tlvs.append({"type": kind, "value_hex": value.hex()})
                if kind == 8:
                    beacon["steering_data"] = value.hex()
            beacon["tlvs"] = tlvs
    elif protocol == 0x02 and len(payload) >= 18:
        flags = payload[1]
        beacon.update(
            protocol="zigbee-ip",
            allow_join=bool(flags & 0x01),
            router_capacity=bool(flags & 0x02),
            host_capacity=bool(flags & 0x04),
            unsecure=bool(flags & 0x80),
            network_id=payload[2:18].decode("ascii", "replace").rstrip("\x00"),
        )
        beacon["permit_join"] = bool(flags & 0x01)
    result["beacon"] = beacon


def _parse_zigbee_transport_key(plain: bytes) -> dict | None:
    if len(plain) < 2 or plain[0] != 0x05:
        return None
    key_type = plain[1]
    out: dict = {
        "aps_command": "transport_key",
        "aps_command_id": 0x05,
        "key_type": key_type,
        "key_type_name": _ZIGBEE_APS_KEY_TYPES.get(key_type, f"unknown_{key_type}"),
    }
    if key_type in (0xB0, 0xB1):
        return out
    if len(plain) < 18:
        return None
    out["key_hex"] = plain[2:18].hex()
    out["key"] = out["key_hex"]
    pos = 18
    if key_type in (0x01, 0x05, 0xB2):
        if len(plain) < pos + 17:
            return None
        out["key_sequence"] = plain[pos]
        pos += 1
        out["destination"] = plain[pos : pos + 8][::-1].hex()
        pos += 8
        out["source"] = plain[pos : pos + 8][::-1].hex()
    elif key_type in (0x00, 0x04):
        if len(plain) < pos + 16:
            return None
        out["destination"] = plain[pos : pos + 8][::-1].hex()
        pos += 8
        out["source"] = plain[pos : pos + 8][::-1].hex()
    elif key_type in (0x02, 0x03):
        if len(plain) < pos + 9:
            return None
        out["partner"] = plain[pos : pos + 8][::-1].hex()
        out["initiator"] = bool(plain[pos + 8])
    return out


_ZIGBEE_TRANSPORT_KEY_LENGTHS = {
    0x00: 34,
    0x01: 35,
    0x02: 27,
    0x03: 27,
    0x04: 34,
    0x05: 35,
    0xB0: 2,
    0xB1: 2,
    0xB2: 35,
    0xB3: 18,
}


def _validated_zigbee_transport_key(plain: bytes) -> dict | None:
    """Accept MIC-less plaintext only when it is a complete known transport-key command."""
    if len(plain) < 2 or plain[0] != 0x05:
        return None
    expected = _ZIGBEE_TRANSPORT_KEY_LENGTHS.get(plain[1])
    if expected is None or len(plain) != expected:
        return None
    return _parse_zigbee_transport_key(plain)


def _parse_zigbee_aps(
    data: bytes, nwk_version: int, fallback_src64: bytes | None = None
) -> tuple[dict | None, bytes | None, bool]:
    if not data:
        return None, None, False
    pos = 0

    def take(count: int) -> bytes:
        nonlocal pos
        if pos + count > len(data):
            raise ValueError
        value = data[pos : pos + count]
        pos += count
        return value

    try:
        fc = take(1)[0]
        frame_type = fc & 3
        delivery = (fc >> 2) & 3
        ack_format = bool(fc & 0x10)
        security = bool(fc & 0x20)
        ext_header = bool(fc & 0x80)
        aps: dict = {
            "frame_control": fc,
            "frame_type": ("data", "command", "ack", "interpan")[frame_type],
            "delivery": delivery,
            "security": security,
        }
        if frame_type == 0:
            dst_present = src_present = False
            if delivery in (0, 2):
                dst_present = src_present = True
            elif delivery == 1 and nwk_version <= 1:
                dst_present = not bool(fc & 0x10)
                src_present = not dst_present
            elif delivery == 3 and nwk_version >= 2:
                src_present = True
            else:
                return None, None, False
            if dst_present:
                aps["destination_endpoint"] = take(1)[0]
            if delivery == 3:
                aps["group"] = int.from_bytes(take(2), "little")
            aps["cluster"] = int.from_bytes(take(2 if nwk_version >= 2 else 1), "little")
            aps["profile"] = int.from_bytes(take(2), "little")
            if src_present:
                aps["source_endpoint"] = take(1)[0]
            if nwk_version >= 2:
                aps["counter"] = take(1)[0]
        elif frame_type == 1:
            if nwk_version >= 2:
                aps["counter"] = take(1)[0]
        elif frame_type == 2:
            if not (nwk_version >= 2 and ack_format):
                if delivery in (0, 2):
                    aps["destination_endpoint"] = take(1)[0]
                elif delivery == 3:
                    aps["group"] = int.from_bytes(take(2), "little")
                aps["cluster"] = int.from_bytes(take(2 if nwk_version >= 2 else 1), "little")
                aps["profile"] = int.from_bytes(take(2), "little")
                aps["source_endpoint"] = take(1)[0]
            if nwk_version >= 2:
                aps["counter"] = take(1)[0]
        else:
            aps["cluster"] = int.from_bytes(take(2), "little")
            aps["profile"] = int.from_bytes(take(2), "little")
        if ext_header:
            ext_fc = take(1)[0]
            aps["extended_frame_control"] = ext_fc
            fragmentation = ext_fc & 3
            aps["fragmentation"] = fragmentation
            if fragmentation:
                aps["block_number"] = take(1)[0]
                if frame_type == 2:
                    aps["ack_bitfield"] = take(1)[0]
    except ValueError:
        return None, None, False
    if not security:
        return aps, data[pos:], False
    try:
        sec_pos = pos
        raw_sec_ctrl = take(1)[0]
        level = raw_sec_ctrl & 7
        if level == 0:
            # Zigbee omits the security-level bits on the wire and uses ENC-MIC32.
            level = 5
        sec_ctrl = (raw_sec_ctrl & ~7) | level
        key_id = (raw_sec_ctrl >> 3) & 3
        ext_nonce = bool(raw_sec_ctrl & 0x20)
        counter = int.from_bytes(take(4), "little")
        src64 = take(8) if ext_nonce else None
        key_seqno = take(1)[0] if key_id == 1 else None
    except ValueError:
        return aps, None, True
    aps.update(
        security_level=level,
        security_control=raw_sec_ctrl,
        key_id=key_id,
        frame_counter=counter,
    )
    if src64 is not None:
        aps["extended_source"] = src64[::-1].hex()
    if key_seqno is not None:
        aps["key_sequence"] = key_seqno
    mic_len = (0, 4, 8, 16)[level & 3]
    if pos + mic_len > len(data):
        return aps, None, bool(level & 4)
    ciphertext = data[pos : len(data) - mic_len] if mic_len else data[pos:]
    mic = data[len(data) - mic_len :] if mic_len else b""
    if not (level & 4):
        return aps, ciphertext, False
    nonce_src = src64 if src64 is not None else fallback_src64
    if nonce_src is None:
        return aps, None, True
    controls = [sec_ctrl]
    if sec_ctrl != raw_sec_ctrl:
        controls.append(raw_sec_ctrl)
    if key_id == 2:
        keys = [_zigbee_key_hash(_ZIGBEE_DEFAULT_KEY, 0), _ZIGBEE_DEFAULT_KEY]
    elif key_id == 3:
        keys = [_zigbee_key_hash(_ZIGBEE_DEFAULT_KEY, 2), _ZIGBEE_DEFAULT_KEY]
    else:
        keys = [_ZIGBEE_DEFAULT_KEY]
    for control in controls:
        nonce = nonce_src + counter.to_bytes(4, "little") + bytes([control])
        aad = data[:sec_pos] + bytes([control]) + data[sec_pos + 1 : pos]
        for key in keys:
            plain = _ccm_decrypt(key, nonce, aad, ciphertext, mic_len, mic)
            if plain is not None:
                # Level 4 has no MIC, so every key returns bytes. Require independent
                # plaintext validation before calling it a default-key decode.
                if mic_len == 0 and not (
                    frame_type == 1 and _validated_zigbee_transport_key(plain) is not None
                ):
                    continue
                aps["key_source"] = "default"
                return aps, plain, False
    return aps, None, True


def _is_6lowpan(data: bytes) -> bool:
    """Return whether a MAC payload starts with a recognised 6LoWPAN dispatch."""
    if not data:
        return False
    dispatch = data[0]
    if dispatch in (0x41, 0x42, 0x50, 0xF1):
        return True
    return (
        0x60 <= dispatch <= 0xBF  # LOWPAN_IPHC (RFC 6282) and MESH
        or 0xC0 <= dispatch <= 0xC7  # FRAG1
        or 0xE0 <= dispatch <= 0xE7  # FRAGN
    )


def _parse_zigbee_nwk(
    data: bytes, dst_mode: int, src_mode: int
) -> tuple[dict | None, bytes | None, bool]:
    if len(data) < 8:
        return None, None, False
    fcf = int.from_bytes(data[:2], "little")
    frame_type = fcf & 3
    if frame_type == 2 or fcf & 0xC000:
        return None, None, False
    version = (fcf >> 2) & 0x0F
    if version not in (0, 1, 2):
        return None, None, False
    nwk: dict = {
        "frame_control": fcf,
        "frame_type": ("data", "command", "reserved", "interpan")[frame_type],
        "version": version,
        "discovery": (fcf >> 6) & 3,
        "multicast": bool(fcf & 0x0100),
        "security": bool(fcf & 0x0200),
        "source_route": bool(fcf & 0x0400),
        "extended_destination": bool(fcf & 0x0800),
        "extended_source": bool(fcf & 0x1000),
        "end_device_initiator": bool(fcf & 0x2000),
    }
    if frame_type == 3:
        if dst_mode != 3 or src_mode != 3:
            return None, None, False
        return nwk, None, False
    dst = int.from_bytes(data[2:4], "little")
    src = int.from_bytes(data[4:6], "little")
    nwk.update(
        destination=f"{dst:04x}",
        source=f"{src:04x}",
        destination_id=dst,
        source_id=src,
        radius=data[6],
        sequence=data[7],
    )
    pos = 8
    if version >= 2:
        if fcf & 0x0800:
            if pos + 8 > len(data):
                return nwk, None, False
            nwk["extended_destination"] = data[pos : pos + 8][::-1].hex()
            pos += 8
        if fcf & 0x1000:
            if pos + 8 > len(data):
                return nwk, None, False
            src64_raw = data[pos : pos + 8]
            nwk["extended_source"] = src64_raw[::-1].hex()
            nwk["_src64_bytes"] = src64_raw
            pos += 8
        if fcf & 0x0100:
            if pos + 1 > len(data):
                return nwk, None, False
            nwk["multicast_control"] = data[pos]
            pos += 1
        if fcf & 0x0400:
            if pos + 2 > len(data):
                return nwk, None, False
            relay_count = data[pos]
            nwk["relay_index"] = data[pos + 1]
            nwk["relay_count"] = relay_count
            if pos + 2 + relay_count * 2 > len(data):
                return nwk, None, False
            nwk["relay_list"] = data[pos + 2 : pos + 2 + relay_count * 2].hex()
            pos += 2 + relay_count * 2
    if not (fcf & 0x0200):
        return nwk, data[pos:], False
    if pos + 5 > len(data):
        return nwk, None, True
    raw_sec_ctrl = data[pos]
    level = raw_sec_ctrl & 7
    if level == 0:
        # Zigbee omits the security-level bits on the wire and uses ENC-MIC32.
        level = 5
    key_id = (raw_sec_ctrl >> 3) & 3
    ext_nonce = bool(raw_sec_ctrl & 0x20)
    pos += 1
    counter = int.from_bytes(data[pos : pos + 4], "little")
    pos += 4
    src64 = None
    if ext_nonce:
        if pos + 8 > len(data):
            return nwk, None, True
        src64 = data[pos : pos + 8]
        pos += 8
    key_seqno = None
    if key_id == 1:
        if pos + 1 > len(data):
            return nwk, None, True
        key_seqno = data[pos]
        pos += 1
    nwk.update(
        security_level=level,
        security_control=raw_sec_ctrl,
        key_id=key_id,
        frame_counter=counter,
    )
    if src64 is not None:
        nwk["extended_source_address"] = src64[::-1].hex()
    if key_seqno is not None:
        nwk["key_sequence"] = key_seqno
    if level & 4:
        return nwk, None, True
    mic_len = (0, 4, 8, 16)[level & 3]
    if pos + mic_len > len(data):
        return nwk, None, False
    return nwk, data[pos : len(data) - mic_len], False


def _read(data):
    pos = 0
    end = len(data)

    def take(count):
        nonlocal pos
        pos += count
        if pos > end:
            raise ValueError
        return data[pos - count : pos]

    def number(count):
        return int.from_bytes(take(count), "little")

    control = number(2)
    kind = control & 7
    version = control >> 12 & 3
    dst, src = control >> 10 & 3, control >> 14
    compressed = bool(control & 64)
    if kind > 3 or version == 3 or control & 128 or 1 in (dst, src):
        return {}
    if version < 2 and (control & 0x300 or (compressed and not (dst and src))):
        return {}
    immediate_ack = kind == 2 and version < 2
    if immediate_ack and (control & ~0x3012 or end != 3):
        return {}
    mac = {
        "frame_control": control,
        "frame_type": ("beacon", "data", "ack", "command")[kind],
        "version": version,
        "pending": bool(control & 16),
        "ack_requested": bool(control & 32),
        "pan_compressed": compressed,
    }
    if not control & 256:
        mac["sequence"] = number(1)
    # Table 7-2. With two extended addresses at version 2 there is at most one PAN.
    dest_pan, source_pan = bool(dst), bool(src and not compressed)
    if version == 2:
        if not dst and not src:
            dest_pan = compressed
        elif not src or dst == src == 3:
            dest_pan, source_pan = not compressed, False
    parties = []
    mac_src64 = None
    for key, role, mode, pan in (
        ("destination", "receiver", dst, dest_pan),
        ("source", "sender", src, source_pan),
    ):
        if pan:
            mac[key + "_pan"] = take(2)[::-1].hex()
        if mode:
            raw_address = take(2 if mode == 2 else 8)
            address = raw_address[::-1].hex()
            if key == "source" and mode == 3:
                mac_src64 = raw_address
            mac[key] = address
            network = mac.get(key + "_pan", mac.get("destination_pan"))
            # A short address is meaningful only inside its PAN.
            if mode == 3 or network:
                parties.append(
                    {
                        "scheme": "eui64" if mode == 3 else "802.15.4-short",
                        "role": role,
                        "value": address if mode == 3 else f"{network}/{address}",
                    }
                )
    level = None
    if control & 8:
        if version == 0:
            return {}
        security = number(1)
        if security & (0x80 if version == 2 else 0xE0):
            return {}
        level = security & 7
        end -= (0, 4, 8, 16)[level & 3]
        if pos > end:
            return {}
        mac.update(security_control=security, security_level=level)
        if not security & 32:
            mac["frame_counter"] = number(4)
        key_mode = security >> 3 & 3
        if key_mode > 1:
            mac["key_source"] = take(4 if key_mode == 2 else 8).hex()
        if key_mode:
            mac["key_index"] = number(1)
    result: dict = {"mac": mac, "parties": parties}
    payload_ies = False
    if control & 512:
        elements = []
        while pos < end:
            descriptor = number(2)
            if descriptor & 0x8000:
                return {}
            tag, length = descriptor >> 7, descriptor & 127
            content = take(length)
            if tag in (126, 127):
                if length:
                    return {}
                payload_ies = tag == 126
                break
            elements.append(tag)
            if tag == 0x2A and length == 5 and content[0] == 1:
                result["wisun"] = {
                    "frame_type": content[1],
                    "ufsi": int.from_bytes(content[2:], "little"),
                }
        mac["header_ie_ids"] = elements
    result["header_hex"] = data[:pos].hex()
    encrypted = bool(control & 8 and level is not None and level & 4)
    if not encrypted and payload_ies and pos < end:
        while pos + 2 <= end:
            descriptor = int.from_bytes(data[pos : pos + 2], "little")
            pos += 2
            element = (descriptor & 0x7800) >> 11
            length = descriptor & 0x07FF
            if element == 0xF:
                break
            if pos + length > end:
                pos = end
                break
            content = data[pos : pos + length]
            pos += length
            if element == 4:
                _parse_wisun_payload_ie(content, result)
    if not encrypted and pos < end:
        if kind == 0:
            _parse_beacon(data, pos, end, result)
        elif kind == 3:
            _parse_mac_command(data, pos, end, result, mac)
        elif kind == 1 and not _is_6lowpan(data[pos:end]):
            nwk, payload, protected = _parse_zigbee_nwk(data[pos:end], dst, src)
            if nwk is not None:
                src64_hint = nwk.pop("_src64_bytes", None)
                result["nwk"] = nwk
                if nwk["frame_type"] == "data" and payload is not None:
                    aps, aps_payload, aps_protected = _parse_zigbee_aps(
                        payload, nwk["version"], src64_hint or mac_src64
                    )
                    if aps is not None:
                        result["aps"] = aps
                        if aps_protected:
                            protected = True
                        if aps_payload is not None and aps.get("frame_type") == "command":
                            transport = _parse_zigbee_transport_key(aps_payload)
                            if transport is not None:
                                aps.update(transport)
                                result["aps"] = aps
                                result["transport_key"] = transport
                                result["key_source"] = "default"
                                for field in ("key_hex", "key_type", "destination", "source"):
                                    if field in transport:
                                        result[field] = transport[field]
                if protected:
                    result["_protected"] = True
    # Keep checked MAC frame bytes unless the payload is encrypted. MIC-only
    # security levels (0..3) retain the clear payload and frame_hex.
    if not encrypted and not result.pop("_protected", False):
        result["frame_hex"] = data.hex()
    return result
