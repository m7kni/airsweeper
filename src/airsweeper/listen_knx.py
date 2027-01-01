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
from datetime import date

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
_DPT14_MEASUREMENTS = {
    "000": ("acceleration_m_s2", "m/s²"),
    "001": ("acceleration_angular_rad_s2", "rad/s²"),
    "002": ("activation_energy_J_mol", "J/mol"),
    "003": ("activity_1_s", "s⁻¹"),
    "004": ("mol", "mol"),
    "005": ("amplitude", "1"),
    "006": ("angle_rad", "rad"),
    "007": ("angle_deg", "°"),
    "008": ("angular_momentum_J_s", "J s"),
    "009": ("angular_velocity_rad_s", "rad/s"),
    "010": ("area_m2", "m²"),
    "011": ("capacitance_F", "F"),
    "012": ("charge_density_surface_C_m2", "C/m²"),
    "013": ("charge_density_volume_C_m3", "C/m³"),
    "014": ("compressibility_m2_N", "m²/N"),
    "015": ("conductance_S", "S"),
    "016": ("electrical_conductivity_S_m", "S/m"),
    "017": ("density_kg_m3", "kg/m³"),
    "018": ("electric_charge_C", "C"),
    "019": ("current_A", "A"),
    "020": ("electric_current_density_A_m2", "A/m²"),
    "021": ("electric_dipole_moment_C_m", "C m"),
    "022": ("electric_displacement_C_m2", "C/m²"),
    "023": ("electric_field_strength_V_m", "V/m"),
    "024": ("electric_flux_C", "C"),
    "025": ("electric_flux_density_C_m2", "C/m²"),
    "026": ("electric_polarization_C_m2", "C/m²"),
    "027": ("electric_potential_V", "V"),
    "028": ("electric_potential_difference_V", "V"),
    "029": ("electromagnetic_moment_A_m2", "A m²"),
    "030": ("electromotive_force_V", "V"),
    "031": ("energy_J", "J"),
    "032": ("force_N", "N"),
    "033": ("frequency_Hz", "Hz"),
    "034": ("angular_frequency_rad_s", "rad/s"),
    "035": ("heat_capacity_J_K", "J/K"),
    "036": ("heat_flow_rate_W", "W"),
    "037": ("heat_quantity_J", "J"),
    "038": ("impedance_Ohm", "Ω"),
    "039": ("length_m", "m"),
    "040": ("light_quantity_lm_s", "lm s"),
    "041": ("luminance_cd_m2", "cd/m²"),
    "042": ("luminous_flux_lm", "lm"),
    "043": ("luminous_intensity_cd", "cd"),
    "044": ("magnetic_field_strength_A_m", "A/m"),
    "045": ("magnetic_flux_Wb", "Wb"),
    "046": ("magnetic_flux_density_T", "T"),
    "047": ("magnetic_moment_A_m2", "A m²"),
    "048": ("magnetic_polarization_T", "T"),
    "049": ("magnetization_A_m", "A/m"),
    "050": ("magnetomotive_force_A", "A"),
    "051": ("mass_kg", "kg"),
    "052": ("mass_flux_kg_s", "kg/s"),
    "053": ("momentum_N_s", "N s"),
    "054": ("phase_angle_rad", "rad"),
    "055": ("phase_angle_deg", "°"),
    "056": ("power_W", "W"),
    "057": ("power_factor", "1"),
    "058": ("pressure_Pa", "Pa"),
    "059": ("reactance_Ohm", "Ω"),
    "060": ("resistance_Ohm", "Ω"),
    "061": ("resistivity_Ohm_m", "Ωm"),
    "062": ("self_inductance_H", "H"),
    "063": ("solid_angle_sr", "sr"),
    "064": ("sound_intensity_W_m2", "W/m²"),
    "065": ("speed_m_s", "m/s"),
    "066": ("stress_Pa", "Pa"),
    "067": ("surface_tension_N_m", "N/m"),
    "068": ("common_temperature_C", "°C"),
    "069": ("absolute_temperature_K", "K"),
    "070": ("temperature_difference_K", "K"),
    "071": ("thermal_capacity_J_K", "J/K"),
    "072": ("thermal_conductivity_W_mK", "W/mK"),
    "073": ("thermoelectric_power_V_K", "V/K"),
    "074": ("time_s", "s"),
    "075": ("torque_Nm", "Nm"),
    "076": ("volume_m3", "m³"),
    "077": ("volume_flux_m3_s", "m³/s"),
    "078": ("weight_N", "N"),
    "079": ("work_J", "J"),
    "080": ("apparent_power_VA", "VA"),
    "1200": ("volume_flux_meter_m3_h", "m³/h"),
    "1201": ("volume_flux_ls_L_s", "L/s"),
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
        if year <= 99:
            full_year = 1900 + year if year >= 90 else 2000 + year
            try:
                formatted = date(full_year, month, day).isoformat()
            except ValueError:
                pass
            else:
                facts.update(dpt=dpt, date=formatted)
    elif family == 14 and len(payload) == 4:
        value = struct.unpack(">f", payload)[0]
        if math.isfinite(value):
            name, unit = _DPT14_MEASUREMENTS.get(sub, ("value", "1"))
            facts.update(dpt=dpt, value=value, float_value=value, dpt14_value=value)
            if name != "value":
                facts[name] = value
            measurements.append({"name": name, "unit": unit, "value": value})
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
