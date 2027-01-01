"""KNX RF Ready clear link fields, EN 13757-4 format A and EN 50090-5-3.

Link parsing follows rtl_433 m_bus.c parse_block2. DPT decoding follows
EN 50090 / KNX 03_07_01 DPT 1, 5, 9, 10, 11, 14 and 16. KNX Data Secure
frames (EN 50090-3-4, data TPCI with APCI 0x03F1) keep link headers and omit
``frame_hex``.
"""

import math
import struct

_APCI_NAMES = {
    0x0000: "GroupValueRead",
    0x0040: "GroupValueResponse",
    0x0080: "GroupValueWrite",
    0x03F1: "SecureData",
}


def _dpt9(raw):
    if raw == 0x7FFF:
        return None
    sign = raw & 0x8000
    exponent = (raw >> 11) & 0x0F
    mantissa = raw & 0x07FF
    if sign:
        mantissa = -((~mantissa & 0x07FF) + 1)
    return mantissa * 0.01 * (2**exponent)


def _decode_apdu(payload):
    facts = {}
    measurements = []
    if len(payload) == 1:
        value = payload[0]
        if value in (0, 1):
            facts.update(
                dpt="1.xxx",
                value=bool(value),
                switch=bool(value),
                state="on" if value else "off",
                raw_int=value,
            )
        else:
            percent = round(value * 100 / 255, 1)
            facts.update(
                dpt="5.001",
                value=percent,
                percent=percent,
                dpt5_percent=percent,
                raw_int=value,
                dimming_direction="down" if value & 0x80 else "up",
                dimming_step=value & 0x07,
            )
            measurements.append({"name": "percent", "unit": "%", "value": percent})
    elif len(payload) == 2:
        raw = int.from_bytes(payload, "big")
        value = _dpt9(raw)
        facts.update(raw_int=raw, dpt7_value=raw)
        if value is None:
            facts.update(dpt="9.xxx", invalid=True)
        else:
            facts.update(
                dpt="9.xxx",
                value=value,
                dpt9_value=value,
                temperature_C=value,
            )
            measurements.append({"name": "temperature_C", "unit": "°C", "value": value})
    elif len(payload) == 3:
        day = payload[0] & 0x1F
        month = payload[1] & 0x0F
        year = payload[2] & 0x7F
        if 1 <= month <= 12 and 1 <= day <= 31:
            facts.update(
                dpt="11.001",
                date=f"{2000 + year:04d}-{month:02d}-{day:02d}",
                raw_int=int.from_bytes(payload, "big"),
            )
        hour = payload[0] & 0x1F
        minute = payload[1] & 0x3F
        second = payload[2] & 0x3F
        if hour <= 23 and minute <= 59 and second <= 59:
            facts.update(
                dpt="10.001",
                time=f"{hour:02d}:{minute:02d}:{second:02d}",
                weekday=(payload[0] >> 5) & 0x07,
            )
        if "date" not in facts and "time" not in facts:
            facts.update(dpt="unknown", raw_int=int.from_bytes(payload, "big"))
    elif len(payload) == 4:
        value = struct.unpack(">f", payload)[0]
        if math.isfinite(value):
            facts.update(
                dpt="14.xxx",
                value=value,
                float_value=value,
                dpt14_value=value,
                raw_int=int.from_bytes(payload, "big"),
            )
            measurements.append({"name": "value", "unit": "1", "value": value})
        else:
            facts.update(dpt="14.xxx", raw_int=int.from_bytes(payload, "big"))
    elif len(payload) > 4:
        facts["raw_int"] = int.from_bytes(payload, "big")
        if all(32 <= byte <= 126 for byte in payload):
            facts.update(dpt="16.xxx", text=payload.decode("ascii"))
    return facts, measurements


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
    if apci in _APCI_NAMES:
        fields["apci_name"] = _APCI_NAMES[apci]
    # EN 50090-3-4: never replay the S-A_Data marker, even on a malformed TPCI.
    if apci == 0x03F1:
        if not (data[16] & 0x80) and len(data) >= 25:
            fields["security_control"] = data[18]
            fields["sequence_number"] = int.from_bytes(data[19:25], "big")
    elif not (group and apci == 0 and len(data) != 18):
        # A GroupValueRead has no value bytes. An overlong one is ambiguous.
        fields["frame_hex"] = data.hex()
        if apci in (0x0080, 0x0040):
            payload = data[18:]
            fields["service"] = _APCI_NAMES[apci]
            fields["payload_hex"] = payload.hex()
            if payload:
                facts, measurements = _decode_apdu(payload)
                fields.update(facts)
                if measurements:
                    fields["measurements"] = measurements
    return fields
