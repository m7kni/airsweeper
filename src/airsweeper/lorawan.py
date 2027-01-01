"""LoRaWAN TS001-1.0.4 (sections 4.2, 4.3, 6.2.4) and 1.1 (section 6.2.4) public fields.

Clear PHY-checked frames (join/rejoin requests and empty or valid 1.0.4
FOpts-only data frames) keep their bytes in ``frame_hex``. Frames carrying
encrypted FRMPayload, ambiguous or invalid FOpts, Join-Accept or unchecked
downlinks emit no ``frame_hex``.
"""

# TS001-1.0.4 core MAC commands: name and parameter length for uplink, then downlink.
_MAC_COMMANDS = {
    0x02: (("LinkCheckReq", 0), ("LinkCheckAns", 2)),
    0x03: (("LinkADRAns", 1), ("LinkADRReq", 4)),
    0x04: (("DutyCycleAns", 0), ("DutyCycleReq", 1)),
    0x05: (("RXParamSetupAns", 1), ("RXParamSetupReq", 4)),
    0x06: (("DevStatusAns", 2), ("DevStatusReq", 0)),
    0x07: (("NewChannelAns", 1), ("NewChannelReq", 5)),
    0x08: (("RXTimingSetupAns", 0), ("RXTimingSetupReq", 1)),
    0x09: (("TxParamSetupAns", 0), ("TxParamSetupReq", 1)),
    0x0A: (("DlChannelAns", 1), ("DlChannelReq", 4)),
    0x0D: (("DeviceTimeReq", 0), ("DeviceTimeAns", 5)),
}


def _fopts(data: bytes, up: bool) -> list[dict] | None:
    result = []
    offset = 0
    while offset < len(data):
        cid = data[offset]
        if (shapes := _MAC_COMMANDS.get(cid)) is None:
            return None  # Without a known length, subsequent bytes are not command boundaries.
        name, count = shapes[0 if up else 1]
        end = offset + 1 + count
        if end > len(data):
            return None
        result.append({"cid": cid, "command": name, "parameters_hex": data[offset + 1 : end].hex()})
        offset = end
    return result


def public(data: bytes, *, checked: bool = True, mac_version: str | None = None) -> dict:
    """Only parse FOpts when trusted context identifies a LoRaWAN 1.0.4 session.

    The MHDR Major field alone does not distinguish 1.0.4 (clear FOpts) from
    1.1 (encrypted FOpts). Unknown versions and unchecked downlinks expose length only.
    """
    if len(data) < 12 or data[0] & 31:
        return {}
    kind = data[0] >> 5
    if not checked and kind not in (3, 5):
        return {}
    if kind in (0, 6):
        return _join(data, kind)
    if kind not in (2, 3, 4, 5):
        return {}
    port = 8 + (data[5] & 15)
    end = len(data) - 4
    if port > end or port == end - 1 or (8 < port < end and data[port] == 0):
        return {}
    up = kind in (2, 4)
    item = {
        "network": "lorawan",
        "direction": "uplink" if up else "downlink",
        "confirmed": kind >= 4,
        "control": data[5],
        "adr": bool(data[5] & 128),
        "ack": bool(data[5] & 32),
        "adr_ack_request" if up else "rfu": bool(data[5] & 64),
        "class_b" if up else "frame_pending": bool(data[5] & 16),
        "counter_low16": int.from_bytes(data[6:8], "little"),
        "options_bytes": data[5] & 15,
        "mic_checked": False,
    }
    if checked:
        address = int.from_bytes(data[1:5], "little")
        item.update(
            device_address=address,
            header_hex=data[:8].hex(),
            parties=[
                {"scheme": "lorawan", "value": str(address), "role": "sender" if up else "receiver"}
            ],
        )
        commands = None
        if mac_version == "1.0.4" and port > 8:
            commands = _fopts(data[8:port], up)
            if commands is not None:
                item["fopts"] = commands
        # FRMPayload (port < end) is always encrypted (TS001 section 4.3.3).
        # FOpts (port > 8) are encrypted in LoRaWAN 1.1 and clear in 1.0.4;
        # retain frame_hex only when the clear FOpts bytes are valid MAC commands.
        if port == end and (port == 8 or commands is not None):
            item["frame_hex"] = data.hex()
    if port < end:
        item["port"] = data[port]
    return item


def _join(data, kind):
    # Exclude the MIC. A join-accept has no clear addressing and is not parsed.
    subtype = data[1] if kind == 6 else None
    if subtype not in (None, 0, 1, 2):
        return {}
    eui = subtype in (None, 1)
    start = 1 if subtype is None else 2
    if len(data) != start + (8 if eui else 3) + 8 + 2 + 4:
        return {}
    device = data[-14:-6][::-1].hex()
    network = data[start:-14][::-1].hex()
    count = int.from_bytes(data[-6:-4], "little")
    item = {
        "network": "lorawan",
        "direction": "uplink",
        "message_type": "join-request" if subtype is None else "rejoin-request",
        "device_eui": device,
        "header_hex": data[:-4].hex(),
        "frame_hex": data.hex(),
        "join_eui" if eui else "network_id": network,
        "mic_checked": False,
        "parties": [
            {"scheme": "eui64", "value": device, "role": "sender"},
            {
                "scheme": "eui64" if eui else "lorawan-netid",
                "value": network,
                "role": "join-server" if eui else "network",
            },
        ],
    }
    if subtype is None:
        item["device_nonce"] = count
    else:
        item.update(rejoin_type=subtype, rejoin_counter=count)
    return item
