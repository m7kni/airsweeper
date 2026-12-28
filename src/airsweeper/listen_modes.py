"""Private Mode S replies and ADS-B extended squitters on 1090 MHz.

ICAO Annex 10 volume IV section 3.1.2 and Doc 9871 (extended squitter
fields and global airborne compact position reporting). No receiver position
is assumed, so surface positions and single CPR halves give no fix.
"""

from fractions import Fraction
from math import acos, atan2, cos, degrees, floor, hypot, pi, radians

import numpy as np
from scipy.signal import resample_poly

from airsweeper.detectors import modes

NAME = "listen_modes"
VERSION = 3
MODES = ("ads-b", "mode-s")
COUNTED_MODES = MODES
CHECK = "CRC-24"
AP_FORMATS = (0, 4, 5, 16, 20, 21)
PROOF_SECONDS = 60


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


def _extended(me, data, halves, key, when):
    tc = me >> 51
    data["type_code"] = tc
    if 1 <= tc <= 4:
        chars = [(me >> shift) & 63 for shift in range(42, -1, -6)]
        name = "".join(chr(c + 64 if c < 32 else c) for c in chars).strip()
        if name and all(1 <= c <= 26 or c == 32 or 48 <= c <= 57 for c in chars):
            data["callsign"] = name
    elif tc == 19:
        _velocity(me, data)
    elif tc == 28 and (me >> 48 & 7) == 1:
        data["squawk"] = _squawk((me >> 32) & 8191)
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


def read(iq, rate, mode):
    """Read a contiguous centred channel, keeping CPR state only for this cut."""
    yield from _read(iq, rate, mode, None)


def read_counted(iq, rate, mode):
    """Return unchanged rows and (passed, failed) direct CRC-24 checks.

    Count DF17/18 and, in Mode S, DF11 before address and content filtering.
    AP and legal non-zero PI overlays are not independent checks. They retain
    their existing corroboration rules and never contribute to either total.
    """
    checks = _Checks()
    rows = list(_read(iq, rate, mode, checks))
    return rows, (checks.passed, checks.failed)


def _read(iq, rate, mode, checks):
    if mode not in MODES or rate < 2_000_000:
        raise ValueError("expected Mode S or ADS-B at 2 MS/s or above")
    prune = 10
    halves = {}
    history = {}
    for when, df, address, raw in _frames(iq, rate, mode == "mode-s", checks):
        data = {"type": mode, "df": df}
        if df in AP_FORMATS:
            _corroborate(history, when, address, raw, data)
            yield when, "CRC-24/AP", data
            continue
        if raw is not None:
            data["frame_hex"] = raw.hex()
        if df == 18 and raw[0] & 7:
            data["other_address"] = f"{address:06X}"
        else:
            data.update(
                icao=f"{address:06X}",
                parties=[{"scheme": "icao24", "role": "sender", "value": f"{address:06X}"}],
            )
        if df in (17, 18):
            me = int.from_bytes(raw[4:11])
            key = (df, raw[0] & 7 if df == 18 else 0, address)
            if when >= prune:
                halves = {k: v for k, v in halves.items() if when - v[0] <= 10}
                prune = when + 10
            _extended(me, data, halves, key, when)
        yield when, "CRC-24/PI" if raw is None else CHECK, data
