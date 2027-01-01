"""KNX RF Ready clear link fields, EN 13757-4 format A and EN 50090-5-3.

Link parsing follows rtl_433 m_bus.c parse_block2. Typed DPT decoding
follows EN 50090 / KNX 03_07_01 DPT 1, 5, 7, 9, 10, 11, 14 and 16, but only
when the caller supplies an explicitly known DPT for the group address.
Otherwise clear payload bytes and their raw integer are retained without
typed measurements. KNX Data Secure frames (EN 50090-3-4, data TPCI with
APCI 0x03F1) keep link headers and omit ``frame_hex``.
"""

import math
import struct

_APCI_NAMES = {
    0x0000: "GroupValueRead",
    0x0040: "GroupValueResponse",
    0x0080: "GroupValueWrite",
    0x03F1: "SecureData",
}
_DPT9_MEASUREMENTS = {
    "001": ("temperature_C", "°C"),
    "002": ("temperature_difference_K", "K"),
    "004": ("illuminance_lx", "lx"),
    "005": ("wind_speed_m_s", "m/s"),
    "006": ("air_pressure_Pa", "Pa"),
    "007": ("humidity_pct", "%"),
    "008": ("air_quality_ppm", "ppm"),
    "010": ("time_1_s", "s"),
    "020": ("voltage_mV", "mV"),
    "021": ("current_mA", "mA"),
    "022": ("power_density_W_m2", "W/m²"),
    "023": ("kelvin_per_percent_K_pct", "K/%"),
    "024": ("power_kW", "kW"),
    "025": ("volume_flow_l_h", "l/h"),
    "026": ("rain_amount_l_m2", "l/m²"),
    "027": ("temperature_F", "°F"),
    "028": ("wind_speed_km_h", "km/h"),
}


def _dpt_id(dpt):
    if not isinstance(dpt, str):
        return None, None
    value = dpt.strip().lower().removeprefix("dpt-")
    if not value:
        return None, None
    family, dot, sub = value.partition(".")
    if not family.isdigit():
        return None, None
    if dot and (not sub or any(ch not in "0123456789xyz" for ch in sub)):
        return None, None
    return int(family), sub if dot else None


def _dpt9(raw):
    if raw == 0x7FFF:
        return None
    sign = raw & 0x8000
    exponent = (raw >> 11) & 0x0F
    mantissa = raw & 0x07FF
    if sign:
        mantissa = -((~mantissa & 0x07FF) + 1)
    return mantissa * 0.01 * (2**exponent)


def _decode_apdu(payload, dpt=None):
    facts = {}
    measurements = []
    if not payload:
        return facts, measurements
    raw = int.from_bytes(payload, "big")
    facts["raw_int"] = raw
    family, sub = _dpt_id(dpt)
    if family is None:
        return facts, measurements
    if family == 1 and len(payload) == 1:
        value = payload[0]
        if value in (0, 1):
            facts.update(dpt=dpt, value=bool(value))
            if sub == "001":
                facts.update(switch=bool(value), state="on" if value else "off")
    elif family == 5 and len(payload) == 1 and sub == "001":
        percent = round(payload[0] * 100 / 255, 1)
        facts.update(
            dpt=dpt,
            value=percent,
            percent=percent,
            dpt5_percent=percent,
        )
        measurements.append({"name": "percent", "unit": "%", "value": percent})
    elif family == 7 and len(payload) == 2:
        facts.update(dpt=dpt, value=raw)
    elif family == 9 and len(payload) == 2:
        value = _dpt9(raw)
        if value is None:
            facts.update(dpt=dpt, invalid=True)
        else:
            facts.update(dpt=dpt, dpt9_value=value)
            name_unit = _DPT9_MEASUREMENTS.get(sub)
            if name_unit is not None:
                name, unit = name_unit
                facts.update(value=value, **{name: value})
                measurements.append({"name": name, "unit": unit, "value": value})
    elif family == 10 and len(payload) == 3 and sub == "001":
        hour = payload[0] & 0x1F
        minute = payload[1] & 0x3F
        second = payload[2] & 0x3F
        if hour <= 23 and minute <= 59 and second <= 59:
            facts.update(
                dpt=dpt,
                time=f"{hour:02d}:{minute:02d}:{second:02d}",
                weekday=(payload[0] >> 5) & 0x07,
            )
    elif family == 11 and len(payload) == 3 and sub == "001":
        day = payload[0] & 0x1F
        month = payload[1] & 0x0F
        year = payload[2] & 0x7F
        if year <= 99 and 1 <= month <= 12 and 1 <= day <= 31:
            full_year = 1900 + year if year >= 90 else 2000 + year
            facts.update(dpt=dpt, date=f"{full_year:04d}-{month:02d}-{day:02d}")
    elif family == 14 and len(payload) == 4:
        value = struct.unpack(">f", payload)[0]
        if math.isfinite(value):
            facts.update(dpt=dpt, value=value, float_value=value, dpt14_value=value)
            measurements.append({"name": "value", "unit": "1", "value": value})
        else:
            facts.update(dpt=dpt, invalid=True)
    elif family == 16 and len(payload) == 14 and sub in ("000", "001"):
        encoding = "latin-1" if sub == "001" else "ascii"
        text = bytes(byte for byte in payload if byte != 0).decode(encoding, errors="replace")
        facts.update(dpt=dpt, text=text)
    return facts, measurements


def link(data, dpt=None):
    """Take only complete, block-checked format A data, with CRC octets removed."""
    if len(data) < 18 or len(data) != data[0] + 1 or data[1:4] != b"\x44\xff\x03":
        return None
    domain = data[4:10].hex()
    src = data[11:13].hex()
    dst = data[13:15].hex()
    group = bool(data[15] & 128)
    apci = (data[16] & 3) << 8 | data[17]
    service = apci & 0x03C0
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
    if apci == 0x03F1:
        fields["apci_name"] = _APCI_NAMES[apci]
    elif service in _APCI_NAMES:
        fields["apci_name"] = _APCI_NAMES[service]
    # EN 50090-3-4: never replay the S-A_Data marker, even on a malformed TPCI.
    if apci == 0x03F1:
        if not (data[16] & 0x80) and len(data) >= 25:
            fields["security_control"] = data[18]
            fields["sequence_number"] = int.from_bytes(data[19:25], "big")
    elif not (group and service == 0 and len(data) != 18):
        # A GroupValueRead has no value bytes. An overlong one is ambiguous.
        fields["frame_hex"] = data.hex()
        if service in (0x0080, 0x0040):
            payload = data[18:]
            if not payload and _dpt_id(dpt)[0] == 1:
                # DPT 1 carries the compact value in the low six APCI bits.
                payload = bytes([data[17] & 0x3F])
            fields["service"] = _APCI_NAMES[service]
            fields["payload_hex"] = payload.hex()
            if payload:
                facts, measurements = _decode_apdu(payload, dpt)
                fields.update(facts)
                if measurements:
                    fields["measurements"] = measurements
    return fields
