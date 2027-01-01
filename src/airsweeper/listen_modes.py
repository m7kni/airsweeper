"""Private Mode S replies and ADS-B extended squitters on 1090 MHz.

ICAO Annex 10 volume IV section 3.1.2 and Doc 9871 (Comm-B, extended squitter
and compact position reporting). A single surface report needs an explicit
nearby reference. No receiver position is assumed.
"""

from fractions import Fraction
from math import acos, atan2, cos, degrees, floor, hypot, pi, radians

import numpy as np
from scipy.signal import resample_poly

from airsweeper.detectors import modes

NAME = "listen_modes"
VERSION = 4
MODES = ("ads-b", "mode-s")
COUNTED_MODES = MODES
CHECK = "CRC-24"
AP_FORMATS = (0, 4, 5, 16, 20, 21)
PROOF_SECONDS = 60

# Surface operational status transmits one size class, not exact dimensions.
_SURFACE_SIZE = (
    (0, 0),
    (15, 23),
    (25, 28.5),
    (25, 34),
    (35, 33),
    (35, 38),
    (45, 39.5),
    (45, 45),
    (55, 45),
    (55, 52),
    (65, 59.5),
    (65, 67),
    (75, 72.5),
    (75, 80),
    (85, 80),
    (85, 90),
)
_MEASUREMENTS = {
    "wind_speed_kt": ("wind_speed", "kn"),
    "wind_direction_deg": ("wind_direction", "deg"),
    "temperature_c": ("temperature", "Cel"),
    "qnh_hpa": ("qnh", "hPa"),
    "mach": ("mach", "1"),
    "ias_kt": ("ias", "kn"),
    "tas_kt": ("tas", "kn"),
    "mcp_altitude_ft": ("mcp_altitude", "ft"),
}


def _field(word, first, last):
    """Number bits in a 56-bit MB or ME field starting at one, MSB first."""
    return word >> (56 - last) & ((1 << (last - first + 1)) - 1)


def _bit(word, bit):
    return bool(word & (1 << (56 - bit)))


def _callsign(word):
    chars = [(word >> shift) & 63 for shift in range(42, -1, -6)]
    if all(1 <= c <= 26 or c == 32 or 48 <= c <= 57 for c in chars):
        return "".join(chr(c + 64 if c < 32 else c) for c in chars).strip()
    return ""


def _zones(lat):
    if abs(lat) >= 87:
        return 2 if abs(lat) == 87 else 1
    return floor(2 * pi / acos(1 - (1 - cos(pi / 30)) / cos(radians(lat)) ** 2))


def _global(even, odd, newer):
    """Solve the two latitude grids first. Longitude needs the same NL on both."""
    j = floor(59 * even[0] - 60 * odd[0] + 0.5)
    latitudes = []
    for n, frame in ((60, even), (59, odd)):
        lat = 360 / n * (j % n + frame[0])
        if lat >= 270:
            lat -= 360
        if abs(lat) > 90:
            return None
        latitudes.append(lat)
    nl = _zones(latitudes[0])
    if nl != _zones(latitudes[1]):
        return None
    m = floor(even[1] * (nl - 1) - odd[1] * nl + 0.5)
    ni = max(1, nl - newer)
    lon = 360 / ni * (m % ni + (even, odd)[newer][1])
    return latitudes[newer], lon - 360 if lon >= 180 else lon


def _squawk(code):
    # Mode A transmits C1 A1 C2 A2 C4 A4 X B1 D1 B2 D2 B4 D4.
    return "".join(
        str(sum(((code >> (p - 2 * i)) & 1) << i for i in range(3))) for p in (11, 5, 12, 4)
    )


def _altitude(code):
    if code & 16:  # Q: binary in steps of 25 feet
        return 25 * ((code >> 5) * 16 + (code & 15)) - 1000

    # Gillham code: reflected binary, with C bits for the 100-foot steps.
    def ungray(value):
        result = 0
        while value:
            result ^= value
            value >>= 1
        return result

    # The least significant digit bit comes first in each Gray group.
    a, b, c, d = (int(f"{int(x):03b}"[::-1], 2) for x in _squawk((code >> 6 << 7) | (code & 63)))
    coarse = ungray(d * 64 + a * 8 + b)
    fine = ungray(c)
    if fine in (0, 5, 6):
        return None
    if fine == 7:
        fine = 5
    return 500 * coarse + 100 * (6 - fine if coarse % 2 else fine) - 1300


def _velocity(me, data):
    subtype = me >> 48 & 7
    if subtype not in (1, 2, 3, 4):
        return
    data.update(ifr_capable=_bit(me, 10), nac_v=_field(me, 11, 13))
    if 0 < (delta := me & 127) < 127:  # 0 is unavailable; 127 is a bound, not a difference
        data["geo_minus_baro_ft"] = (delta - 1) * (-25 if _bit(me, 49) else 25)
    factor = 4 if subtype in (2, 4) else 1
    first, second = (me >> 32) & 1023, (me >> 21) & 1023
    if subtype <= 2 and first and second:
        east = (first - 1) * factor * (-1 if me & (1 << 42) else 1)
        north = (second - 1) * factor * (-1 if me & (1 << 31) else 1)
        data["speed_kmh"] = hypot(east, north) * 1.852
        if east or north:
            data["course_deg"] = degrees(atan2(east, north)) % 360
    if subtype >= 3:
        if me & (1 << 42):
            data["heading_deg"] = first * 360 / 1024
        if second:
            data["airspeed_kt"] = (second - 1) * factor
            data["airspeed_type"] = "true" if me & (1 << 31) else "indicated"
    if vertical := (me >> 10) & 511:
        data["vertical_rate_fpm"] = (vertical - 1) * (-64 if me & (1 << 19) else 64)


def _surface(me, data, reference):
    movement = _field(me, 6, 12)
    data["surface_movement"] = movement
    if movement == 1:
        data["speed_kmh"] = 0.0
    elif 2 <= movement <= 124:
        # Report the lower edge of each quantised speed band (knots).
        for start, speed, step in (
            (109, 100, 5),
            (94, 70, 2),
            (39, 15, 1),
            (13, 2, 0.5),
            (9, 1, 0.25),
            (2, 0.125, 0.125),
        ):
            if movement >= start:
                data["speed_kmh"] = (speed + (movement - start) * step) * 1.852
                break
    if _bit(me, 13):
        # Surface operational status can distinguish true track from heading.
        data["surface_angle_deg"] = _field(me, 14, 20) * 360 / 128
    odd = _bit(me, 22)
    y, x = _field(me, 23, 39), _field(me, 40, 56)
    data.update(cpr_odd=odd, cpr_lat=y, cpr_lon=x)
    if reference is None:
        return

    def nearest(angle, grid, frac):
        return grid * (floor(angle / grid) + floor(0.5 + angle % grid / grid - frac) + frac)

    lat = nearest(reference[0], 90 / (60 - odd), y / 131072)
    if abs(lat) <= 90:
        lon = nearest(reference[1], 90 / max(1, _zones(lat) - odd), x / 131072)
        data.update(latitude=lat, longitude=(lon + 180) % 360 - 180, position_format="ads-b")


def _aircraft_status(me, data):
    subtype = _field(me, 6, 8)
    if subtype == 1:
        data.update(emergency_status=_field(me, 9, 11), squawk=_squawk(_field(me, 12, 24)))
    elif subtype == 2 and (threat := _field(me, 29, 30)) != 3 and not _field(me, 16, 22):
        # Standard ACAS II advisory and complement. Do not interpret the threat identity.
        data.update(
            tcas_ara=_field(me, 9, 22),
            tcas_rac=_field(me, 23, 26),
            tcas_ra_terminated=_bit(me, 27),
            tcas_multiple_threat=_bit(me, 28),
            tcas_threat_type=threat,
        )


def _target_status(me, data):
    subtype = _field(me, 6, 7)
    if subtype == 1:
        if altitude := _field(me, 10, 20):
            name = "fms_altitude_ft" if _bit(me, 9) else "mcp_altitude_ft"
            data[name] = (altitude - 1) * 32
        if pressure := _field(me, 21, 29):
            data["qnh_hpa"] = 800 + (pressure - 1) * 0.8
        if _bit(me, 47):
            data.update(
                autopilot=_bit(me, 48),
                vnav_mode=_bit(me, 49),
                altitude_hold_mode=_bit(me, 50),
                approach_mode=_bit(me, 52),
                tcas_mode=_bit(me, 53),
                lnav_mode=_bit(me, 54),
            )
    elif subtype == 0 and not _bit(me, 11):  # DO-260A layout, including non-availability by source
        source = _field(me, 8, 9)
        if source in (1, 3):
            name = "mcp_altitude_ft" if source == 1 else "fms_altitude_ft"
            data[name] = _field(me, 16, 25) * 100 - 1000
        data["emergency_status"] = _field(me, 54, 56)
    else:
        return
    data.update(nac_p=_field(me, 40, 43), nic_baro=_bit(me, 44), sil=_field(me, 45, 46))


def _operational_status(me, data):
    subtype, version = _field(me, 6, 8), _field(me, 41, 43)
    if subtype > 1:
        return
    data["adsb_version"] = version
    if version not in (1, 2):
        return
    # These are NIC supplements, not a standalone containment radius or NIC.
    data.update(nic_a=_bit(me, 44), nac_p=_field(me, 45, 48), sil=_field(me, 51, 52))
    if subtype == 0:
        data["nic_baro"] = _bit(me, 53)
    elif not _field(me, 9, 10) and (version == 2 or not _field(me, 13, 14)):
        if size := _field(me, 21, 24):
            data["aircraft_length_m"], data["aircraft_width_m"] = _SURFACE_SIZE[size]
        if version == 2:
            data.update(nac_v=_field(me, 17, 19), nic_c=_bit(me, 20))
    if version == 2:
        data["sil_supplement"] = _bit(me, 55)


def _extended(me, data, halves, key, when, reference):
    tc = me >> 51
    data["type_code"] = tc
    if 1 <= tc <= 4:
        data["emitter_category"] = ((14 - tc) << 4) | _field(me, 6, 8)
        if name := _callsign(me):
            data["callsign"] = name
    elif 5 <= tc <= 8:
        _surface(me, data, reference)
    elif tc == 19:
        _velocity(me, data)
    elif tc == 28:
        _aircraft_status(me, data)
    elif tc == 29:
        _target_status(me, data)
    elif tc == 31:
        _operational_status(me, data)
    elif 9 <= tc <= 18 or 20 <= tc <= 22:
        code = me >> 36 & 4095
        if tc >= 20:
            data["altitude_m"] = code
        elif (feet := _altitude(code)) is not None:
            data.update(altitude_ft=feet, altitude_m=feet * 0.3048)
        odd = me >> 34 & 1
        group = (*key, tc >= 20)
        halves[group, odd] = when, ((me >> 17 & 131071) / 131072, (me & 131071) / 131072)
        other = halves.get((group, 1 - odd))
        if (
            other
            and when - other[0] <= 10
            and (fix := _global(halves[group, 0][1], halves[group, 1][1], odd))
        ):
            data.update(latitude=fix[0], longitude=fix[1], position_format="ads-b")


def _windows(iq, rate):
    step = rate // 50
    margin = rate // 5000
    for pos in range(0, len(iq), step):
        start = max(0, pos - margin)
        yield pos, start, iq[start : pos + step + margin]


def _interrogator(rest):
    # Annex 10 IV 3.1.2: 17 zero bits, then II 1..15 or SI 1..63
    # encoded as 16 + SI. SI 0 is unused.
    return (rest > 0) & (rest != 16) & (rest <= 79)


class _Checks:
    """One independent CRC verdict per preamble, including across window seams."""

    def __init__(self):
        self.last = -1.0
        self.passed = self.failed = 0
        self.verdict = None

    def observe(self, when, verdict):
        # As in the reader, timings within 60 us belong to the same reply.
        # A direct pass wins. A plausible PI overlay rules out a direct failure.
        if when - self.last > 60e-6:
            self.last = when
        else:
            if self.verdict is True or verdict is False:
                return
            if self.verdict is False:
                self.failed -= 1
        self.verdict = verdict
        self.passed += verdict is True
        self.failed += verdict is False

    def window(self, fine, end, at, kinds, rest, replies, start, pos, rate):
        length = np.where(kinds >= 16, 112, 56)
        eligible = np.isin(kinds, (11, 17, 18) if replies else (17, 18))
        eligible &= at + (16 + 2 * length) * modes.CHIP <= end
        samples = np.rint((start / rate + at / modes.RATE) * rate)
        eligible &= (samples >= pos) & (samples < pos + rate // 50)
        indices = np.flatnonzero(eligible)
        # The sweep detector deliberately tries loose correlations and adjacent
        # phases. Without a good CRC, require all four preamble pulses to
        # clear the detector's two-to-one power ratio against every quiet chip
        # before charging a failed check.
        preamble = fine[at[indices, None] + np.arange(16 * modes.CHIP)]
        chips = np.sum(abs(preamble.reshape(len(indices), 16, modes.CHIP)) ** 2, axis=2)
        framed = chips[:, modes.PULSES].min(axis=1) > 2 * chips[:, modes.QUIET].max(axis=1)
        radar = (kinds == 11) & _interrogator(rest)
        for i in indices[framed | (rest[indices] == 0) | radar[indices]].tolist():
            verdict = None if radar[i] else bool(rest[i] == 0)
            self.observe(start / rate + int(at[i]) / modes.RATE, verdict)


def _candidates(iq, rate, replies, checks):
    """Bound detector work and keep sample times, including across chunk edges."""
    ratio = Fraction(modes.RATE, rate)
    step = rate // 50
    last = -1.0
    known = {}
    for pos, start, part in _windows(iq, rate):
        fine = resample_poly(part, ratio.numerator, ratio.denominator)
        end = len(fine)
        # The sweep detector looks ahead a long frame even for a short reply.
        if start + len(part) == len(iq):
            fine = np.pad(fine, (0, 600))
        at, kinds, rest, addresses, _ = modes._frames(fine, modes.RATE, 0)
        if checks is not None:
            checks.window(fine, end, at, kinds, rest, replies, start, pos, rate)
        good = (rest == 0) & np.isin(kinds, (11, 17, 18))
        if replies:
            known = {a: t for a, t in known.items() if pos / rate - t <= PROOF_SECONDS}
            possible = list(known) + addresses[good & (kinds != 18)].tolist()
            good |= (rest != 0) & np.isin(rest, possible) & np.isin(kinds, AP_FORMATS)
            good |= (kinds == 11) & _interrogator(rest)
        for i in np.flatnonzero(good).tolist():
            offset = int(at[i])
            when = start / rate + offset / modes.RATE
            if not pos <= round(when * rate) < pos + step or when - last <= 60e-6:
                continue
            df, overlay = int(kinds[i]), int(rest[i])
            radar = df == 11 and overlay != 0
            if df in AP_FORMATS and when - known.get(overlay, -np.inf) > PROOF_SECONDS:
                continue
            length = 112 if df >= 16 else 56
            stop = offset + (16 + 2 * length) * modes.CHIP
            if stop > end:
                continue
            # The detector returns timing and syndrome, not private payloads.
            # Recover only selected frames and recheck the exact bits we publish.
            chips = fine[offset + 16 * modes.CHIP : stop].reshape(length, 2, modes.CHIP)
            power = np.sum(abs(chips) ** 2, axis=2, dtype=float)
            bits = (power[:, 0] > power[:, 1]).astype(int)
            if bits @ modes.REMAINDERS[-length:] % 2 @ modes.PLACES != overlay:
                continue
            raw = np.packbits(bits).tobytes()
            address = overlay if overlay and not radar else int.from_bytes(raw[1:4])
            if not address or address == 0xFFFFFF:
                continue
            if radar:
                # Do not expose the code via frame_hex or let a tentative timing
                # suppress a clean frame at the next sample.
                yield when, df, address, None
                continue
            control = raw[0] & 7
            if df == 18 and control not in (0, 1):
                continue  # TIS-B and rebroadcasts have different address semantics.
            if replies and df in (11, 17):
                known[address] = when
            last = when
            if replies or df in (17, 18):
                yield when, df, address, raw


def _frames(iq, rate, replies, checks):
    candidates = _candidates(iq, rate, replies, checks)
    if not replies:
        yield from candidates
        return

    # Keep compact frame records, not sample windows, so a later clean frame
    # can confirm a pending all-call without changing the original sample order.
    frames = list(candidates)
    confirmed = {a for _, df, a, raw in frames if raw is not None and df in (11, 17)}
    last = -1.0
    for i, (when, df, address, raw) in enumerate(frames):
        if raw is None:
            if address not in confirmed or when - last <= 60e-6:
                continue
            if i + 1 < len(frames) and frames[i + 1][0] - when <= 60e-6:
                continue  # Prefer an overlapping clean frame or the last timing trial.
        last = when
        yield when, df, address, raw


def _corroborate(history, when, address, raw, data):
    """Address parity is a match, not an independent check of the contents."""
    field = int.from_bytes(raw[2:4]) & 8191
    identity = data["df"] in (5, 21)
    if identity:
        value = _squawk(field)
    else:
        # AC13 includes an M bit not present in the ADS-B altitude field.
        if field & 64:  # metric coding is reserved
            return
        value = _altitude((field >> 7 << 6) | (field & 63))
        if value is None:
            return
    key = address, identity
    previous = history.get(key)
    history[key] = when, value
    if previous is None or (elapsed := when - previous[0]) > PROOF_SECONDS:
        return
    if identity:
        if value == previous[1]:
            data["squawk"] = value
    # Allow one 25-foot step of rounding and up to 6,000 feet per minute.
    elif abs(value - previous[1]) <= 25 + 100 * elapsed:
        data.update(altitude_ft=value, altitude_m=value * 0.3048)


def _bds_values(mb, specs):
    """Reject non-zero unavailable data and implausible values during register inference."""
    fields = {}
    for name, status, end, scale, offset, lower, upper in specs:
        raw = _field(mb, status + 1, end)
        if not _bit(mb, status):
            if raw:
                return None
            continue
        if lower < 0 and _bit(mb, status + 1):
            raw -= 1 << (end - status)
        value = raw * scale + offset
        if not lower <= value <= upper:
            return None
        fields[name] = value
    return fields


def _bds40(mb):
    if _field(mb, 40, 47) or _field(mb, 52, 53):
        return None
    fields = _bds_values(
        mb,
        (
            ("mcp_altitude_ft", 1, 13, 16, 0, 0, 50000),
            ("fms_altitude_ft", 14, 26, 16, 0, 0, 50000),
            ("qnh_hpa", 27, 39, 0.1, 800, 900, 1100),
            ("_modes", 48, 51, 1, 0, 0, 7),
            ("target_altitude_source", 54, 56, 1, 0, 0, 3),
        ),
    )
    if not fields or not {"mcp_altitude_ft", "fms_altitude_ft", "qnh_hpa"} & fields.keys():
        return None
    # Decode pressure in tenths without accumulating binary rounding from the wire scale.
    if "qnh_hpa" in fields:
        fields["qnh_hpa"] = round(fields["qnh_hpa"], 1)
    if (modes_value := fields.pop("_modes", None)) is not None:
        fields.update(
            vnav_mode=bool(modes_value & 4),
            altitude_hold_mode=bool(modes_value & 2),
            approach_mode=bool(modes_value & 1),
        )
    return fields


def _bds44(mb):
    # Require meaningful wind and temperature. The Doc 9871 layout has no temperature
    # status bit: bits 24..34 are signed, in quarter degrees.
    merit = _field(mb, 1, 4)
    if not 1 <= merit <= 4 or not _bit(mb, 5):
        return None
    speed, direction = _field(mb, 6, 14), _field(mb, 15, 23)
    temperature = (_field(mb, 24, 34) - 2048 * _bit(mb, 24)) / 4
    if speed > 250 or not -80 <= temperature <= 60 or not (speed or direction or temperature):
        return None
    if (
        _bds_values(
            mb,
            (
                ("pressure", 35, 46, 1, 0, 25, 1100),
                ("turbulence", 47, 49, 1, 0, 0, 3),
                ("humidity", 50, 56, 1, 0, 0, 63),
            ),
        )
        is None
    ):
        return None
    # This shape can also be a common-use capability report (BDS 1,7).
    if not mb & 0xFFFFFFFF:
        return None
    return {
        "wind_speed_kt": speed,
        "wind_direction_deg": direction * 360 / 512,
        "temperature_c": temperature,
    }


def _bds50(mb):
    if not all(_bit(mb, bit) for bit in (1, 12, 24, 46)):
        return None
    fields = _bds_values(
        mb,
        (
            ("roll_deg", 1, 11, 45 / 256, 0, -40, 40),
            ("course_deg", 12, 23, 360 / 2048, 0, 0, 360),
            ("ground_speed_kt", 24, 34, 2, 0, 50, 700),
            ("track_rate_deg_s", 35, 45, 1 / 32, 0, -10, 10),
            ("tas_kt", 46, 56, 2, 0, 50, 700),
        ),
    )
    if fields and abs(fields["ground_speed_kt"] - fields["tas_kt"]) <= 150:
        return fields
    return None


def _bds60(mb):
    if not all(_bit(mb, bit) for bit in (1, 13, 24)) or not (_bit(mb, 35) or _bit(mb, 46)):
        return None
    fields = _bds_values(
        mb,
        (
            ("heading_deg", 1, 12, 360 / 2048, 0, 0, 360),
            ("ias_kt", 13, 23, 1, 0, 50, 700),
            ("mach", 24, 34, 1 / 250, 0, 0.1, 0.9),
            ("baro_vertical_rate_fpm", 35, 45, 32, 0, -6000, 6000),
            ("inertial_vertical_rate_fpm", 46, 56, 32, 0, -6000, 6000),
        ),
    )
    if (
        fields
        and {"baro_vertical_rate_fpm", "inertial_vertical_rate_fpm"} <= fields.keys()
        and abs(fields["baro_vertical_rate_fpm"] - fields["inertial_vertical_rate_fpm"]) > 2000
    ):
        return None
    return fields


def _comm_b(raw, address, when, pending, data):
    if data["dr"] or data["um"]:
        return  # Do not infer a register from a message with multisite/transfer indications.
    mb = int.from_bytes(raw[4:11])
    if mb >> 48 == 0x20:
        if name := _callsign(mb):
            data.update(bds="2,0", callsign=name)
        return
    if data["df"] == 20 and 9 <= _field(mb, 1, 5) <= 18:
        # BDS 0,5 can embed the same barometric altitude as the DF20 header.
        altitude = int.from_bytes(raw[2:4]) & 8191
        if (
            altitude
            and not altitude & 64
            and _field(mb, 9, 20) == ((altitude >> 7 << 6) | (altitude & 63))
        ):
            return
    candidates = [
        (register, fields)
        for register, decode in (
            ("4,0", _bds40),
            ("4,4", _bds44),
            ("5,0", _bds50),
            ("6,0", _bds60),
        )
        if (fields := decode(mb)) is not None
    ]
    if len(candidates) != 1:
        return
    register, fields = candidates[0]
    # These payloads have no explicit register identifier. An address match alone
    # does not establish their format. Require a repeat from the same aircraft.
    key = address, register
    previous = pending.get(key)
    pending[key] = when, mb
    if previous and when - previous[0] <= PROOF_SECONDS and previous[1] == mb:
        data.update(bds=register, **fields)


def _measurements(data):
    if values := [
        {"name": name, "unit": unit, "value": data[key]}
        for key, (name, unit) in _MEASUREMENTS.items()
        if key in data
    ]:
        data["measurements"] = values


def read(iq, rate, mode, *, reference=None):
    """Read a centred channel. A surface CPR reference (lat, lon) must be within 45 NM."""
    yield from _read(iq, rate, mode, None, reference)


def read_counted(iq, rate, mode, *, reference=None):
    """Return unchanged rows and (passed, failed) direct CRC-24 checks.

    Count DF17/18 and, in Mode S, DF11 before address and content filtering.
    AP and legal non-zero PI overlays are not independent checks. They retain
    their existing corroboration rules and never contribute to either total.
    """
    checks = _Checks()
    rows = list(_read(iq, rate, mode, checks, reference))
    return rows, (checks.passed, checks.failed)


def _read(iq, rate, mode, checks, reference):
    if mode not in MODES or rate < 2_000_000:
        raise ValueError("expected Mode S or ADS-B at 2 MS/s or above")
    if reference is not None and not (abs(reference[0]) <= 90 and abs(reference[1]) <= 180):
        raise ValueError("expected a valid surface CPR reference")
    prune = 10
    halves = {}
    history = {}
    pending = {}
    for when, df, address, raw in _frames(iq, rate, mode == "mode-s", checks):
        if when >= prune:
            halves = {k: v for k, v in halves.items() if when - v[0] <= 10}
            pending = {k: v for k, v in pending.items() if when - v[0] <= PROOF_SECONDS}
            prune = when + 10
        data = {"type": mode, "df": df}
        if raw is not None:
            data["frame_hex"] = raw.hex()
        if df == 18 and raw[0] & 7:
            data["other_address"] = f"{address:06X}"
        else:
            data.update(
                icao=f"{address:06X}",
                parties=[{"scheme": "icao24", "role": "sender", "value": f"{address:06X}"}],
            )
        if df in AP_FORMATS:
            if df in (4, 5, 20, 21):
                header = int.from_bytes(raw[1:3])
                data.update(fs=raw[0] & 7, dr=header >> 11, um=(header >> 5) & 63)
            _corroborate(history, when, address, raw, data)
            if df in (20, 21):
                _comm_b(raw, address, when, pending, data)
            _measurements(data)
            yield when, "CRC-24/AP", data
        else:
            if df in (17, 18):
                me = int.from_bytes(raw[4:11])
                key = (df, raw[0] & 7 if df == 18 else 0, address)
                _extended(me, data, halves, key, when, reference)
                _measurements(data)
            yield when, "CRC-24/PI" if raw is None else CHECK, data
