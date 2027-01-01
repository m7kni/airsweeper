"""KNX RF Ready clear link fields, EN 13757-4 format A and EN 50090-5-3.

Link parsing follows rtl_433 m_bus.c parse_block2. KNX Data Secure frames
(EN 50090-3-4, data TPCI with APCI 0x03F1) keep link headers and omit
``frame_hex``.
"""


def link(data):
    """Take only complete, block-checked format A data, with CRC octets removed."""
    if len(data) < 18 or len(data) != data[0] + 1 or data[1:4] != b"\x44\xff\x03":
        return None
    domain = data[4:10].hex()
    src = data[11:13].hex()
    dst = data[13:15].hex()
    group = bool(data[15] & 128)
    apci = (data[16] & 3) << 8 | data[17]
    fields = {
        "network": "knx-rf",
        "layout": "KNX RF Ready, EN 13757 format A",
        "complete": True,
        "length": data[0],
        "control": data[1],
        "serial_or_domain": domain,
        "link_control": data[10],
        "source": src,
        "destination": dst,
        "group": group,
        "l_npci": data[15],
        "tpci": data[16] >> 2,
        "apci": apci,
        "header_hex": data[:18].hex(),
        "parties": [
            {"scheme": "knx-individual", "value": domain + "/" + src, "role": "sender"},
            {
                "scheme": "knx-group" if group else "knx-individual",
                "value": domain + "/" + dst,
                "role": "group" if group else "receiver",
            },
            {"scheme": "knx-serial-or-domain", "value": domain, "role": "network"},
        ],
    }
    # EN 50090-3-4: never replay the S-A_Data marker, even on a malformed TPCI.
    if apci == 0x03F1:
        if not (data[16] & 0x80) and len(data) >= 25:
            fields["security_control"] = data[18]
            fields["sequence_number"] = int.from_bytes(data[19:25], "big")
    elif not (group and apci == 0 and len(data) != 18):
        # A GroupValueRead has no value bytes. An overlong one is ambiguous.
        fields["frame_hex"] = data.hex()
    return fields
