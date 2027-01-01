"""Clear EnOcean Radio Protocol 1 v1.2 subtelegrams, sections 1 and 4.

EEP layouts follow the EnOcean Alliance EEP 2.6.1 specification (4BS, 1BS,
RPS and VLD) and the openly licensed kipe/enocean decoder.
"""

import numpy as np
from scipy import ndimage, signal

from airsweeper.channel import percentile

NAME = "listen_enocean"
VERSION = 3
MODES = ("enocean",)
RATE = 500000
_SECURITY_RORGS = frozenset(range(0x30, 0x36))


def _bit_value(payload, offset, size):
    value = 0
    for bit in range(offset, offset + size):
        byte = payload[bit // 8]
        value = (value << 1) | ((byte >> (7 - (bit % 8))) & 1)
    return value


def _measurements(values):
    return [
        {"name": name, "unit": unit, "value": value}
        for name, unit, value in values
        if value is not None
    ]


def _context_eep(eep_context, sender):
    if not eep_context or not sender:
        return None
    key = sender.lower() if isinstance(sender, str) else bytes(sender).hex()
    for candidate, value in eep_context.items():
        if isinstance(candidate, bytes):
            candidate = candidate.hex()
        elif isinstance(candidate, str):
            candidate = candidate.lower()
        else:
            continue
        if candidate == key and isinstance(value, str):
            return value.strip().upper()
    return None


def _eep_for_rorg(eep, rorg):
    if not eep:
        return None
    parts = eep.split("-")
    if len(parts) != 3 or parts[0] != f"{rorg:02X}":
        return None
    return eep


def _decode_eep(rorg, payload, *, sender=None, eep_context=None, eep=None):
    """Decode an EEP layout only when the sender's EEP is explicitly known."""
    fields = {}
    measurements = []
    eep = eep if eep is not None else _context_eep(eep_context, sender)
    eep = _eep_for_rorg(str(eep).strip().upper() if eep is not None else None, rorg)
    if rorg == 0xA5 and len(payload) >= 4:
        d = payload[:4]
        learn = not bool(d[3] & 0x08)
        fields.update(learn=learn, learn_mode=learn)
        if learn:
            contains = bool(d[3] & 0x80)
            fields["contains_eep"] = contains
            if contains:
                func = (d[0] >> 2) & 0x3F
                typ = ((d[0] & 0x03) << 5) | (d[1] >> 3)
                manufacturer = ((d[1] & 0x07) << 8) | d[2]
                fields.update(
                    rorg_func=func,
                    rorg_type=typ,
                    manufacturer=manufacturer,
                    rorg_manufacturer=manufacturer,
                    eep_func=func,
                    eep_func_type=typ,
                    manufacturer_id=manufacturer,
                    eep=f"A5-{func:02X}-{typ:02X}",
                    eep_type="4BS",
                )
    elif rorg == 0xD5 and eep == "D5-00-01" and len(payload) >= 1:
        d = payload[0]
        closed = bool(d & 0x01)
        fields.update(
            learn=not bool(d & 0x08),
            learn_mode=not bool(d & 0x08),
            contact="closed" if closed else "open",
            contact_closed=closed,
            contact_open=not closed,
            closed=closed,
            state="closed" if closed else "open",
            eep="D5-00-01",
            eep_type="1BS",
        )
    elif rorg == 0xF6 and eep == "F6-02-01" and len(payload) >= 1:
        b = payload[0]
        r1 = (b >> 5) & 0x07
        eb = bool(b & 0x10)
        r2 = (b >> 1) & 0x07
        sa = bool(b & 0x01)
        fields.update(
            r1=r1,
            r2=r2,
            eb=int(eb),
            sa=int(sa),
            rocker1=r1,
            rocker2=r2,
            energy_bow=eb,
            second_action=sa,
            pressed=eb,
            button="pressed" if eb else "released",
            state="pressed" if eb else "released",
            eep="F6-02-01",
            eep_name="RPS",
        )
    elif rorg == 0xD2 and eep == "D2-01-01" and len(payload) == 3:
        # D2-01-01 switch/dimmer actuator status and set-output commands.
        command = payload[0] & 0x0F
        fields.update(eep="D2-01-01", eep_type="VLD", command=command)
        if command in (1, 4):
            channel = payload[1] & 0x1F
            output = payload[2] & 0x7F
            fields.update(channel=channel, output_raw=output)
            if command == 4:
                fields.update(
                    power_failure=bool(payload[0] & 0x80),
                    power_failure_detected=bool(payload[0] & 0x40),
                    over_current=bool(payload[1] & 0x80),
                    error_level=(payload[1] >> 5) & 0x03,
                    local_control=bool(payload[2] & 0x80),
                )
            if output <= 100:
                fields["output_pct"] = output
                measurements = _measurements([("level_pct", "%", output)])
    elif rorg == 0xD2 and eep == "D2-05-00" and len(payload) == 4:
        # D2-05-00 blinds position and angle.
        command = payload[3] & 0x0F
        position = payload[0] & 0x7F
        angle = payload[1] & 0x7F
        fields.update(
            eep="D2-05-00",
            eep_type="VLD",
            command=command,
            channel=payload[3] >> 4,
            blinds_position=position,
            blinds_angle=angle,
            repositioning=(payload[2] >> 4) & 0x07,
            locking=(payload[2] >> 1) & 0x07,
        )
        vals = []
        if position <= 100:
            fields["position_pct"] = position
            vals.append(("position_pct", "%", position))
        if angle <= 100:
            fields["angle_pct"] = angle
            vals.append(("angle_pct", "%", angle))
        measurements = _measurements(vals)
    elif rorg == 0xD2 and eep == "D2-14-41" and len(payload) >= 9:
        # D2-14-41 indoor multi-function sensor (EEP 2.6.1 valid ranges exclude error sentinels).
        payload = payload[:9]
        temp_raw = _bit_value(payload, 0, 10)
        hum_raw = _bit_value(payload, 10, 8)
        illum_raw = _bit_value(payload, 18, 17)
        acc_status = _bit_value(payload, 35, 2)
        acx_raw = _bit_value(payload, 37, 10)
        acy_raw = _bit_value(payload, 47, 10)
        acz_raw = _bit_value(payload, 57, 10)
        closed = bool(_bit_value(payload, 67, 1))
        temp = round(-40.0 + temp_raw * 0.1, 1) if temp_raw <= 1000 else None
        hum = round(hum_raw * 0.5, 1) if hum_raw <= 200 else None
        illum = illum_raw if illum_raw <= 100000 else None
        acx = round(-2.5 + acx_raw * 0.005, 3) if acx_raw <= 1000 else None
        acy = round(-2.5 + acy_raw * 0.005, 3) if acy_raw <= 1000 else None
        acz = round(-2.5 + acz_raw * 0.005, 3) if acz_raw <= 1000 else None
        fields.update(
            eep="D2-14-41",
            eep_type="VLD",
            acceleration_status=acc_status,
            contact="closed" if closed else "open",
            contact_closed=closed,
        )
        if temp is not None:
            fields["temperature_C"] = temp
        if hum is not None:
            fields["humidity_pct"] = hum
        if illum is not None:
            fields["illumination_lx"] = illum
            fields["illuminance_lx"] = illum
        if acx is not None:
            fields["acceleration_x_g"] = acx
        if acy is not None:
            fields["acceleration_y_g"] = acy
        if acz is not None:
            fields["acceleration_z_g"] = acz
        measurements = _measurements(
            [
                ("temperature_C", "°C", temp),
                ("humidity_pct", "%", hum),
                ("illumination_lx", "lx", illum),
                ("acceleration_x_g", "g", acx),
                ("acceleration_y_g", "g", acy),
                ("acceleration_z_g", "g", acz),
            ]
        )
    return fields, measurements


def _parse(bits, *, eep_context=None):
    data = bytearray()
    ended = False
    for i in range(0, len(bits) - 11, 12):
        code = bits[i : i + 12]
        if code[2] == code[3] or code[6] == code[7] or code[10] == code[11]:
            return None
        data.append(int(np.packbits(code[[0, 1, 2, 4, 5, 6, 8, 9]])[0]))
        if code[10]:
            ended = True
            break
        if len(data) > 40:
            return None
    if not ended or len(data) < 8:
        return None
    # Security RORGs carry protected content. All other clear ERP1 RORGs are
    # admitted, with fixed lengths enforced only for the fixed-size layouts.
    rorg = data[0]
    if rorg in _SECURITY_RORGS:
        return None
    use_crc = bool(data[-2] & 128)
    if use_crc:
        check = 0
        for b in data[:-1]:
            check ^= b
            for _ in range(8):
                check = ((check << 1) ^ (7 if check & 128 else 0)) & 255
    else:
        check = sum(data[:-1]) & 255
    if check != data[-1]:
        return None
    payload = data[1:-6]
    sender = data[-6:-2].hex()
    fields, measurements = _decode_eep(rorg, payload, sender=sender, eep_context=eep_context)
    fields.update(
        rorg=rorg,
        data_hex=payload.hex(),
        sender=sender,
        status=data[-2],
        repeater_count=data[-2] & 15,
        frame_hex=data.hex(),
        symbol_rate=125000,
        parties=[{"role": "sender", "value": sender, "scheme": "enocean"}],
    )
    if measurements:
        fields["measurements"] = measurements
    return ("ERP1 CRC-8" if use_crc else "ERP1 sum8", fields)


def read(iq, rate, mode, *, eep_context=None):
    if mode not in MODES:
        raise ValueError("unknown ERP1 mode")
    if rate < 250000 or len(iq) < rate * 0.0008:
        return
    if rate != RATE:
        iq = signal.resample_poly(iq, RATE, rate)
    # Suppress adjacent channels before thresholding the inverted OOK envelope.
    x = signal.oaconvolve(iq, signal.firwin(65, 105000, fs=RATE), "same")
    power = abs(x)
    floor = float(percentile(power, 10))
    # One 12-symbol codeword either side includes both OOK levels but
    # does not lend a loud subtelegram's peak to a distant quiet one.
    peak = ndimage.maximum_filter1d(power, 2 * 12 * 4 + 1)
    low = (peak >= 2 * floor) & (power < (floor + peak) * 0.5)
    sync = np.array([int(c) for c in "101010101001"], dtype=np.uint8).tobytes()
    found = {}
    for phase in range(4):
        bits = low[phase::4].astype(np.uint8)
        stream = bits.tobytes()
        start = 0
        while (pos := stream.find(sync, start)) >= 0:
            start = pos + 1
            if item := _parse(bits[pos + 12 : pos + 12 + 12 * 40], eep_context=eep_context):
                at = 4 * pos + phase
                if not any(k in found for k in range(at - 4, at + 5)):
                    found[at] = item
    for at, (check, fields) in sorted(found.items()):
        yield at / RATE, check, fields
