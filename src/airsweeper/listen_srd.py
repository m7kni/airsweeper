"""Offline short-range packet export. Only octets covered by the stated check."""

import numpy as np
from scipy import ndimage

from airsweeper import fsk_checks
from airsweeper.channel import Channel, percentile
from airsweeper.detectors import srd
from airsweeper.framing import burst_edges, fsk_discrim
from airsweeper.listen_bursts import spans as transmissions
from airsweeper.model import Candidate, Span

NAME = "listen_srd"
VERSION = 10
MODES = {
    "cc-50000": ("CRC-16/CMS", "unwhitened length, body, big-endian CRC", 1),
    "fhss-23000": ("CRC-16/ARC", "58 octets, little-endian CRC", 0),
    "e9ca": ("CRC-16/CMS", "unwhitened length, body, big-endian CRC", 1),
    "cc-76800": ("CRC-16/CMS", "unwhitened length, body, big-endian CRC", 1),
    "si443x": ("CRC-16/BUYPASS", "post-sync body, big-endian CRC", 0),
    "paired-fsk": ("CRC-16/IBM-3740", "length, body, little-endian CRC", 1),
    "paired-2400": ("sum8", "11 octets, modulo 256 sum", 0),
    "v23-kermit": ("CRC-16/KERMIT", "8N1 body, little-endian CRC", 0),
    "manchester-7812": ("CRC-8", "6, 14 or 17 octets, CRC", 0),
}


def _telemetry_bursts(x, rate):
    # A nearby short packet can exceed the power of the sensor by 20 dB.
    # Estimate the floor in quarter-millisecond blocks before calculating
    # phase, and bridge brief dips between the lower tone and the data.
    step = max(1, round(rate / 4000))
    count = len(x) // step
    if not count or len(x) < 0.085 * rate:
        return
    power = (abs(x[: count * step]) ** 2).reshape(count, step).mean(axis=1)
    floor = percentile(power, 10)
    # A clip can contain only the constant-envelope transmission.
    if floor:
        low, high = np.percentile(abs(x[::step]) ** 2, [10, 90])
        if high < 2 * low:
            floor = 0.0
    threshold = max(2 * floor, 1e-10 * power.max())
    active = ndimage.maximum_filter1d(power > threshold, 13)
    edges = burst_edges(active)
    for first, stop in edges:
        # 40 carrier chips, 32 preamble chips and 144 Manchester chips.
        if (stop - first) * step < srd.TELEMETRY.min_burst_s * rate:
            continue
        # The maximum filter added six blocks per side. Retain one for timing.
        a = (first + 5) * step if first else 0
        b = (stop - 5) * step if stop < count else len(x)
        iq = x[a:b]
        track = fsk_discrim(iq, rate)
        low, high = np.percentile(track[::5], [20, 85])
        # A shifted copy of the tone pair that wraps
        # around Nyquist can also give a valid, inverted bit stream.
        # Leave a tenth of the Nyquist interval clear on either side.
        # Where an inverted copy still fits, its initial carrier is high.
        if (
            abs(high - low - srd.TELEMETRY.spacing_hz) > srd.TELEMETRY.spacing_tolerance_hz
            or max(abs(low), abs(high)) >= 0.45 * rate
            or np.median(track[: round(srd.TELEMETRY.carrier_s * rate)]) > (low + high) / 2
        ):
            continue
        yield srd._Burst(iq, track.astype(np.float64), len(iq) / rate, float(a / rate))


def bursts(iq, rate, mode):
    """Enumerate on-air spans without the survey sampling cap."""
    if len(iq) < rate * 0.002:
        return
    if mode == "telemetry-crc8":
        yield from _telemetry_bursts(np.asarray(iq, dtype=np.complex64), rate)
        return
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, -rate // 2, rate // 2, 0, 1, 1, 1, spans)
    x = np.asarray(iq, np.complex64)
    power = abs(x[:: max(1, rate // 10000)]) ** 2
    noise = float(percentile(power, 10))
    # A carrier filling the cut has no quiet samples to estimate its floor.
    if noise and percentile(power, 90) < 2 * noise:
        noise = 0.0
    limit = 0.25 * rate
    if mode == "paired-2400":
        # The matched filters cover tones at ±63.5 kHz with a 24 kHz
        # bandwidth. Both centres lie beyond a quarter of the 250 kHz bank.
        limit = max(limit, srd.SUM8.tone_hz + srd.SUM8.filter_hz / 2)
        # In digital silence the background gate otherwise compares against
        # zero. Round-off in the moving average can then join separate bursts.
        noise = max(noise, 1e-12 * float(np.max(abs(x))) ** 2)
    channel = Channel(candidate, rate, x, spans, noise)
    narrow = mode in {"mbus-2400", "mbus-n-b", "v23-kermit", "wize-ld1200"}
    # A key is pressed at any distance, so its repeats can differ by 10 dB within a second.
    pad = {
        srd.HOPPER.type: srd.HOPPER.listen_pad_s,
        "paired-fsk": 0.001,
        "paired-2400": 0.001,
        "mbus-n-b": 0.003,
        "manchester-7812": 0.001,
    }.get(mode)
    bursts = srd._bursts(
        channel, slow=narrow, background=bool(pad), pad_s=pad or 0.00015, maximum=None
    )
    if mode == "fhss-23000":
        # The background gate finds weak hops beside louder transmissions,
        # but can join neighbouring bursts. Keep the original edges too.
        bursts.extend(srd._bursts(channel, maximum=None))
    for burst in sorted(bursts, key=lambda b: b.start_s):
        if np.median(abs(burst.track)) > limit:
            continue
        yield burst


def frames(iq, rate, mode, *, ramses_counts=None, ramses_owned=None):
    if mode == "cc-50000":
        from airsweeper.detectors import cc50

        if rate >= cc50.MIN_RATE_HZ and len(iq) >= cc50.MIN_SECONDS * rate:
            for a, b in cc50._ranges(iq, rate):
                for frame in cc50._packets(iq[a:b], rate):
                    yield float(a / rate + frame.onset / cc50.RATE), frame, float(cc50.RATE)
        return
    if mode == "e9ca":
        for a, b in transmissions(iq, rate):
            x = iq[a:b]
            hits = list(_fixed_frames(x, rate, mode))
            if not hits and len(x) >= rate * 0.007:
                # A displaced tone can wrap in the phase discriminator.
                # Estimate the mean phase step afresh for each transmission.
                step = np.angle(np.vdot(x[:-1], x[1:]))
                # Reject an adjacent channel. Both nominal 20 kHz tones
                # must fit inside the original Nyquist interval.
                if abs(step) * rate / (2 * np.pi) + 20_000 >= rate / 2:
                    continue
                centred = x * np.exp(-1j * step * np.arange(len(x)))
                hits = _fixed_frames(centred, rate, mode)
            for t, frame, baud in hits:
                yield a / rate + t, frame, baud
        return
    yield from _fixed_frames(iq, rate, mode, ramses_counts=ramses_counts, ramses_owned=ramses_owned)


def _fixed_frames(iq, rate, mode, *, ramses_counts=None, ramses_owned=None):
    last_hop = {}
    for burst in bursts(iq, rate, mode):
        seen = set()
        for spec in srd.MODES:
            if spec.type != mode or burst.track.size < 70 * rate / spec.baud:
                continue
            for frame, baud in srd._fixed(
                burst, rate, spec, ramses_counts=ramses_counts, ramses_owned=ramses_owned
            ):
                if not frame.checked or not frame.wire:
                    continue
                lead = burst.lead_s if spec.name in {"Paired", "Sum8", "NB", "CC"} else 0
                delay = max(0.0, burst.start_s - lead + frame.onset / baud)
                if mode == "fhss-23000":
                    # The two gates can place the same onset slightly apart.
                    # A complete hop takes over 25 ms.
                    if delay - last_hop.get(frame.wire, -1) < 0.012:
                        continue
                    last_hop[frame.wire] = delay
                key = round(delay * rate), frame.wire
                if key not in seen:
                    seen.add(key)
                    yield float(delay), frame, float(baud)
        if mode == "zwave" and not seen and (retry := srd._r2_retry(burst, rate)):
            yield burst.start_s, retry, float(srd.R2.baud)


def _homematic_header(wire):
    """Undo AskSin++ Message::decode radio coding up to the address pair."""
    length = wire[0]
    if length != 6 and length < 10:
        return b""
    header = bytearray([(~wire[1] ^ 0x89) & 255])
    for i in range(2, min(length, 10)):
        header.append(((wire[i - 1] + 0xDC) & 255) ^ wire[i])
    if length == 6:
        header.append(wire[6] ^ header[1])
    return bytes(header)


def _bidcos_ack(wire, header):
    # E9CA and CRC alone cannot name a BidCoS frame. A clear, ordinary ACK
    # has this control and type, and exactly one payload octet: zero.
    if wire[0] == 10 and header[1:3] == b"\x80\x02" and wire[10] == header[1]:
        source, destination = header[3:6], header[6:9]
        if any(source) and any(destination) and source != destination:
            return source.hex(), destination.hex()
    return None


# BidCoS/AskSin++ decoding. Layouts follow AskSin++ Message.h/Defines.h
# (MIT, github.com/pa-pa/AskSinPP) and FHEM 10_CUL_HM.pm/HMConfig.pm
# (GPLv2). The published eQ-3 default AES key is verified with a small
# pure-Python AES-128 implementation (FIPS-197) so no optional dependency is needed.
_BIDCOS_DEFAULT_KEY = bytes.fromhex("A4E375C6B09FD185F27C4E96FC273AE4")
_BIDCOS_TYPES = {
    0x02: "response",
    0x03: "response_aes",
    0x04: "key_exchange",
    0x10: "info",
    0x11: "action",
    0x40: "remote_event",
    0x41: "sensor_event",
    0x53: "sensor_data",
    0x58: "climate_event",
    0x59: "climate_control",
    0x5E: "power_event_cyclic",
    0x5F: "power_event",
    0x70: "weather_event",
}


def _gf_mul(a, b):
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        a = ((a << 1) ^ 0x1B) & 255 if a & 128 else (a << 1) & 255
        b >>= 1
    return out


def _aes_sbox_value(x):
    inv = 0
    if x:
        for y in range(1, 256):
            if _gf_mul(x, y) == 1:
                inv = y
                break
    s = inv
    for shift in range(1, 5):
        s ^= ((inv << shift) | (inv >> (8 - shift))) & 255
    return s ^ 0x63


_AES_SBOX = bytes(_aes_sbox_value(i) for i in range(256))
_AES_INV_SBOX = bytearray(256)
for _i, _v in enumerate(_AES_SBOX):
    _AES_INV_SBOX[_v] = _i
_AES_INV_SBOX = bytes(_AES_INV_SBOX)
_AES_RCON = (0, 1, 2, 4, 8, 16, 32, 64, 128, 27, 54)


def _aes_xtime(a):
    return ((a << 1) ^ 0x1B) & 255 if a & 128 else (a << 1) & 255


def _aes_mul(a, b):
    return _gf_mul(a, b)


def _aes_expand(key):
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = words[i - 1][:]
        if i % 4 == 0:
            temp = [
                _AES_SBOX[temp[1]] ^ _AES_RCON[i // 4],
                _AES_SBOX[temp[2]],
                _AES_SBOX[temp[3]],
                _AES_SBOX[temp[0]],
            ]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [bytes(word for group in words[r * 4 : r * 4 + 4] for word in group) for r in range(11)]


def _aes_add_key(state, key):
    return [state[i] ^ key[i] for i in range(16)]


def _aes_shift_rows(s):
    return [
        s[0],
        s[5],
        s[10],
        s[15],
        s[4],
        s[9],
        s[14],
        s[3],
        s[8],
        s[13],
        s[2],
        s[7],
        s[12],
        s[1],
        s[6],
        s[11],
    ]


def _aes_inv_shift_rows(s):
    return [
        s[0],
        s[13],
        s[10],
        s[7],
        s[4],
        s[1],
        s[14],
        s[11],
        s[8],
        s[5],
        s[2],
        s[15],
        s[12],
        s[9],
        s[6],
        s[3],
    ]


def _aes_mix_columns(s):
    out = [0] * 16
    for c in range(4):
        i = 4 * c
        a0, a1, a2, a3 = s[i : i + 4]
        out[i] = _aes_mul(a0, 2) ^ _aes_mul(a1, 3) ^ a2 ^ a3
        out[i + 1] = a0 ^ _aes_mul(a1, 2) ^ _aes_mul(a2, 3) ^ a3
        out[i + 2] = a0 ^ a1 ^ _aes_mul(a2, 2) ^ _aes_mul(a3, 3)
        out[i + 3] = _aes_mul(a0, 3) ^ a1 ^ a2 ^ _aes_mul(a3, 2)
    return out


def _aes_inv_mix_columns(s):
    out = [0] * 16
    for c in range(4):
        i = 4 * c
        a0, a1, a2, a3 = s[i : i + 4]
        out[i] = _aes_mul(a0, 14) ^ _aes_mul(a1, 11) ^ _aes_mul(a2, 13) ^ _aes_mul(a3, 9)
        out[i + 1] = _aes_mul(a0, 9) ^ _aes_mul(a1, 14) ^ _aes_mul(a2, 11) ^ _aes_mul(a3, 13)
        out[i + 2] = _aes_mul(a0, 13) ^ _aes_mul(a1, 9) ^ _aes_mul(a2, 14) ^ _aes_mul(a3, 11)
        out[i + 3] = _aes_mul(a0, 11) ^ _aes_mul(a1, 13) ^ _aes_mul(a2, 9) ^ _aes_mul(a3, 14)
    return out


def _aes_encrypt_block(block, key):
    rk = _aes_expand(key)
    s = _aes_add_key(list(block), rk[0])
    for r in range(1, 10):
        s = [_AES_SBOX[x] for x in s]
        s = _aes_shift_rows(s)
        s = _aes_mix_columns(s)
        s = _aes_add_key(s, rk[r])
    s = [_AES_SBOX[x] for x in s]
    s = _aes_shift_rows(s)
    return bytes(_aes_add_key(s, rk[10]))


def _aes_decrypt_block(block, key):
    rk = _aes_expand(key)
    s = _aes_add_key(list(block), rk[10])
    for r in range(9, 0, -1):
        s = _aes_inv_shift_rows(s)
        s = [_AES_INV_SBOX[x] for x in s]
        s = _aes_add_key(s, rk[r])
        s = _aes_inv_mix_columns(s)
    s = _aes_inv_shift_rows(s)
    s = [_AES_INV_SBOX[x] for x in s]
    return bytes(_aes_add_key(s, rk[0]))


def _bidcos_decode(wire):
    """Undo AskSin++ Message::decode for one complete CC1101 length frame."""
    if not wire or wire[0] < 9 or len(wire) != wire[0] + 3:
        return None
    raw = bytearray(wire[1 : 1 + wire[0]])
    prev = raw[0]
    raw[0] = ((~raw[0]) ^ 0x89) & 255
    for i in range(1, len(raw) - 1):
        old = raw[i]
        raw[i] = ((prev + 0xDC) & 255) ^ old
        prev = old
    raw[-1] ^= raw[1]
    return bytes(raw)


def _bidcos_signature(raw, key):
    """Verify the CBC signature FHEM appends to a signed clear BidCoS frame."""
    if len(raw) < 16:
        return None
    base, counter, tag = raw[:-6], raw[-6:-4], raw[-4:]
    # FHEM 10_CUL_HM.pm CUL_HM_generateCBCsignature().
    iv = b"\x49" + base[3:9] + counter + base[0:1] + b"\x00\x00\x00\x00\x00\x05"
    block = (base[0:2] + base[9:])[:16].ljust(16, b"\x00")
    encrypted = _aes_encrypt_block(iv, key)
    mixed = bytes(block[i] ^ encrypted[i] for i in range(16))
    expected = _aes_encrypt_block(mixed, key)[12:16]
    if expected != tag:
        return None
    return base, counter.hex(), tag.hex()


def _bidcos_challenge_key(key, challenge):
    temp = bytearray(key)
    for i in range(6):
        temp[i] ^= challenge[i]
    return bytes(temp)


def _bidcos_verify_response(key, message, challenge, response):
    """Check the AskSin++ AES challenge-response pair using the default key."""
    if len(response) < 16 or len(message) < 10 or len(challenge) < 6:
        return None
    temp = _bidcos_challenge_key(key, challenge)
    iv = message[10:].ljust(16, b"\x00")[:16]
    dec1 = _aes_decrypt_block(response[:16], temp)
    dec1 = bytes(dec1[i] ^ iv[i] for i in range(16))
    dec2 = _aes_decrypt_block(dec1, temp)
    got = bytearray(dec2[6:16])
    want = bytearray(message[:10])
    got[1] &= ~0x40
    want[1] &= ~0x40
    if bytes(got) != bytes(want):
        return None
    return dec1[:4].hex()


def _bidcos_measurements(values):
    return [
        {"name": name, "unit": unit, "value": value}
        for name, unit, value in values
        if value is not None
    ]


def _bidcos_parse(raw):
    """Decode the clear BidCoS message types named by issue #1639.

    Returns (fields, measurements, known). Unknown types stay unclassified so
    random E9CA payloads are not presented as BidCoS.
    """
    typ, p = raw[2], raw[9:]
    fields = {}
    measurements = []
    known = False

    if typ == 0x02 and p and p[0] == 0x00:
        known = True
        fields["subtype"] = "ack"
        fields["ack_code"] = p[1] if len(p) > 1 else None
    elif typ == 0x02 and p and p[0] == 0x01 and len(p) >= 4:
        known = True
        ch = p[1]
        valve = p[2] / 2
        err = p[3]
        status = (err >> 1) & 0x07
        motor = (err >> 4) & 0x03
        fields.update(
            subtype="ack_status",
            channel=ch & 0x3F,
            valve_raw=p[2],
            valve_pct=valve,
            error=err,
            error_name={
                0: "ok",
                1: "blocked",
                2: "loose",
                3: "adjusting range too small",
                4: "critical",
            }.get(status, str(status)),
            battery_low=bool(err & 0x80),
            motor={0: "stop", 1: "opening", 2: "closing"}.get(motor, str(motor)),
        )
        measurements = _bidcos_measurements([("valve_pct", "%", valve)])
    elif typ == 0x02 and p and p[0] == 0x04 and len(p) >= 8:
        known = True
        fields["subtype"] = "aes_challenge"
        fields["challenge_hex"] = p[1:7].hex()
        fields["key_index"] = p[7]
        fields["key_number"] = p[7] // 2
        fields["key_source"] = "default" if p[7] in (0, 1) else "unknown"
    elif typ == 0x03 and len(p) >= 16:
        known = True
        fields["subtype"] = "aes_response"
        fields["aes_response_hex"] = p[:16].hex()
    elif typ == 0x70 and len(p) >= 3:
        known = True
        raw_t = (p[0] << 8) | p[1]
        temp_raw = raw_t & 0x7FFF
        if temp_raw & 0x4000:
            temp_raw -= 0x8000
        temp = temp_raw / 10.0
        humidity = p[2]
        fields.update(
            subtype="weather",
            battery_low=bool(raw_t & 0x8000),
            temperature_C=temp,
            humidity_pct=humidity,
            temperature=temp,
            humidity=humidity,
        )
        measurements = _bidcos_measurements(
            [("temperature_C", "°C", temp), ("humidity_pct", "%", humidity)]
        )
        if len(p) >= 10:
            rain_raw = (p[3] << 8) | p[4]
            rain = rain_raw & 0x7FFF
            wind = (p[5] << 8) | p[6]
            wind_speed = (wind & 0x3FFF) / 10.0
            fields.update(
                rain=rain * 0.295,
                is_raining=bool(rain_raw & 0x8000),
                wind_speed=wind_speed,
                wind_direction=(p[7] * 5),
                sunshine=p[8],
                brightness=p[9],
                wind_dir_range=(wind >> 14) * 22.5,
            )
    elif typ == 0x40 and len(p) >= 2:
        known = True
        ch = p[0]
        fields.update(
            subtype="remote_event",
            channel=ch & 0x3F,
            battery_low=bool(ch & 0x80),
            long_press=bool(ch & 0x40),
            short_press=not bool(ch & 0x40),
            event_counter=p[1],
            state="Long" if ch & 0x40 else "Short",
        )
    elif typ == 0x41 and len(p) >= 3:
        known = True
        ch = p[0]
        state_raw = p[2]
        state = {0x00: "closed", 0x64: "tilted", 0xC8: "open"}.get(state_raw)
        fields.update(
            subtype="sensor_event",
            channel=ch & 0x3F,
            battery_low=bool(ch & 0x80),
            event_counter=p[1],
            state_raw=state_raw,
            state=state or f"0x{state_raw:02x}",
            contact=state,
            contact_closed=state == "closed",
        )
        if state_raw not in (0x00, 0x64, 0xC8) and state_raw <= 200:
            pct = state_raw / 2
            fields["level_pct"] = pct
            measurements = _bidcos_measurements([("level_pct", "%", pct)])
    elif typ == 0x53 and len(p) >= 4:
        known = True
        ch = p[0]
        fields.update(
            subtype="sensor_data",
            channel=ch & 0x3F,
            battery_low=bool(ch & 0x80),
        )
        # FHEM KFM100 tank sensor shares the generic length pattern, so match it first.
        if len(p) >= 7 and (p[1] >> 4) == 4 and p[2:4] == b"\x02\x00":
            raw_value = 1408 - (((p[6] & 0x07) << 8) + p[5])
            fields.update(subtype="sensor_data_kfm100", raw_value=raw_value)
        # FHEM THSensor multi-channel layout: channel byte then (channel, int16).
        elif (len(p) - 1) % 3 == 0:
            values = []
            single = len(p) == 4
            for i in range(1, len(p), 3):
                ch_id = p[i] & 0x3F
                temp_raw = int.from_bytes(p[i + 1 : i + 3], "big")
                if temp_raw & 0xC000:
                    temp_raw -= 0x10000
                temp = temp_raw / 10.0
                key = "temperature_C" if single else f"temperature_C_{ch_id}_{i // 3}"
                values.append((key, "°C", temp))
                fields[f"channel_{ch_id}_temperature_C"] = temp
                if single:
                    fields["temperature_C"] = temp
                    fields["temperature"] = temp
            measurements = _bidcos_measurements(values)
        elif (len(p) - 1) % 2 == 0 and len(p) >= 3:
            values = []
            for i in range(1, len(p), 2):
                temp_raw = int.from_bytes(p[i : i + 2], "big")
                if temp_raw & 0xC000:
                    temp_raw -= 0x10000
                temp = temp_raw / 10.0
                key = f"temperature_C_{i // 2}"
                values.append((key, "°C", temp))
                fields[f"temperature_C_{i // 2}"] = temp
            measurements = _bidcos_measurements(values)
    elif typ == 0x58 and len(p) >= 2:
        known = True
        valve_pct = int(p[1] / 2.56 + 0.5)
        fields.update(
            subtype="climate_event",
            adjust_command=p[0],
            valve_raw=p[1],
            valve_pct=valve_pct,
            valve_position=valve_pct,
        )
        measurements = _bidcos_measurements([("valve_pct", "%", valve_pct)])
    elif typ == 0x59 and len(p) >= 1:
        known = True
        setpoint = (p[0] >> 2) * 0.5
        mode = {0: "auto", 1: "manual", 2: "party", 3: "boost"}.get(p[0] & 3, str(p[0] & 3))
        fields.update(
            subtype="climate_control",
            setpoint_C=setpoint,
            setpoint=setpoint,
            mode=mode,
            control_mode=mode,
        )
        measurements = _bidcos_measurements([("setpoint_C", "°C", setpoint)])
    elif typ == 0x10 and len(p) >= 4:
        known = True
        sub = p[0]
        fields["subtype"] = f"info_{sub:02x}"
        if sub == 0x06:
            ch = p[1]
            level = p[2] / 2
            err = p[3]
            direction = {0: "stop", 1: "up", 2: "down", 3: "error"}.get((err >> 4) & 3)
            fields.update(
                channel=ch & 0x3F,
                level_pct=level,
                level=level,
                state="on" if level >= 100 else "off" if level == 0 else f"{level}%",
                error=err,
                battery_low=bool(err & 0x80),
                timed_on=bool(err & 0x40),
                direction=direction,
            )
            measurements = _bidcos_measurements([("level_pct", "%", level)])
        elif sub in (0x0A, 0x0B):
            word = (p[1] << 8) | p[2]
            actual = word & 0x3FF
            if actual & 0x200:
                actual -= 0x400
            actual_temp = actual / 10.0
            setpoint = ((word >> 10) & 0x3F) * 0.5
            err_byte = p[3]
            fields.update(
                channel=4,
                temperature_C=actual_temp,
                setpoint_C=setpoint,
                measured_temperature=actual_temp,
                desired_temperature=setpoint,
            )
            vals = [("temperature_C", "°C", actual_temp), ("setpoint_C", "°C", setpoint)]
            if sub == 0x0A:
                err = (err_byte >> 5) & 0x07
                fields.update(
                    battery_voltage=(err_byte & 0x1F) / 10 + 1.5,
                    battery_level=(err_byte & 0x1F) / 10 + 1.5,
                    error=err,
                    error_name={
                        0: "ok",
                        1: "ValveTight",
                        2: "adjustRangeTooLarge",
                        3: "adjustRangeTooSmall",
                        4: "communicationERR",
                        5: "unknown",
                        6: "lowBat",
                        7: "ValveErrorPosition",
                    }.get(err, str(err)),
                    battery_low=err == 6,
                )
                if len(p) > 4:
                    valve = p[4] & 0x7F
                    fields["valve_pct"] = valve
                    fields["valve_position"] = valve
                    vals.append(("valve_pct", "%", valve))
                if len(p) > 5:
                    ctrl = p[5]
                    mode = (ctrl >> 6) & 3
                    fields["mode"] = {0: "auto", 1: "manual", 2: "party", 3: "boost"}.get(
                        mode, str(mode)
                    )
                    fields["control_mode"] = fields["mode"]
                    if mode == 3:
                        fields["boost_minutes"] = ctrl & 0x3F
            else:
                bat_raw = err_byte & 0x1F
                fields.update(
                    battery_voltage=bat_raw / 10 + 1.5,
                    battery_low=bool(err_byte & 0x80),
                    comm_reporting=bool(err_byte & 0x40),
                    window_reporting=bool(err_byte & 0x20),
                )
                if len(p) > 4:
                    mode = (p[4] >> 6) & 3
                    fields["mode"] = {0: "auto", 1: "manual", 2: "party", 3: "boost"}.get(
                        mode, str(mode)
                    )
            measurements = _bidcos_measurements(vals)
    elif typ in (0x5E, 0x5F) and len(p) >= 6:
        known = True
        e_cnt = int.from_bytes(p[:3], "big")
        power_raw = int.from_bytes(p[3:6], "big")
        energy = (e_cnt & 0x7FFFFF) / 10.0
        power = power_raw / 100.0
        fields.update(
            subtype="power_event",
            energy_Wh=energy,
            power_W=power,
            energy=energy,
            power=power,
            boot=bool(e_cnt & 0x800000),
        )
        vals = [("energy_Wh", "Wh", energy), ("power_W", "W", power)]
        if len(p) >= 11:
            current = int.from_bytes(p[6:8], "big")
            voltage = int.from_bytes(p[8:10], "big") / 10.0
            freq_raw = p[10] - 256 if p[10] > 127 else p[10]
            frequency = freq_raw / 100.0 + 50.0
            fields.update(current_mA=current, voltage_V=voltage, frequency_Hz=frequency)
            vals += [
                ("current_mA", "mA", current),
                ("voltage_V", "V", voltage),
                ("frequency_Hz", "Hz", frequency),
            ]
        measurements = _bidcos_measurements(vals)
    elif typ == 0x53 and len(p) == 3:
        known = True
        temp_raw = int.from_bytes(p[1:3], "big")
        if temp_raw & 0xC000:
            temp_raw -= 0x10000
        temp = temp_raw / 10.0
        fields.update(
            subtype="sensor_data",
            channel=p[0] & 0x3F,
            battery_low=bool(p[0] & 0x80),
            temperature_C=temp,
            temperature=temp,
        )
        measurements = _bidcos_measurements([("temperature_C", "°C", temp)])
    elif typ == 0x10 and len(p) >= 1:
        known = True
        fields["subtype"] = f"info_{p[0]:02x}"
    elif typ == 0x53 and len(p) >= 1:
        known = True
        fields.update(subtype="sensor_data", channel=p[0] & 0x3F, battery_low=bool(p[0] & 0x80))
    return fields, measurements, known


def _bidcos_clear_fields(raw):
    """Common clear header fields and bidcos parties for a decoded frame."""
    source, destination = raw[3:6], raw[6:9]
    if not any(source):
        return None
    fields = {
        "type": "BidCoS",
        "counter": raw[0],
        "control": raw[1],
        "message_type": raw[2],
        "message_name": _BIDCOS_TYPES.get(raw[2], f"0x{raw[2]:02x}"),
        "source": source.hex(),
        "destination": destination.hex(),
        "decoded_hex": raw.hex(),
        "raw_hex": raw.hex(),
        "payload_hex": raw[9:].hex(),
    }
    parties = [{"scheme": "bidcos", "value": source.hex(), "role": "device"}]
    if any(destination):
        parties.append({"scheme": "bidcos", "value": destination.hex(), "role": "device"})
    fields["parties"] = parties
    return fields


def read(iq, rate, mode):
    if mode in fsk_checks.PACKET_RATES:
        certainty = fsk_checks.certainty(mode).name.lower()
        for delay, frame in fsk_checks.frames(iq, rate, mode):
            yield (
                delay,
                frame.check if certainty == "decoded" else None,
                {
                    "certainty": certainty,
                    "symbol_rate": fsk_checks.PACKET_RATES[mode],
                    "frame_bits": frame.size_bits,
                    "sync": frame.sync,
                    "check": frame.check,
                    **(
                        {"content": frame.body, "frame_hex": frame.frame_hex}
                        if certainty == "decoded"
                        else {}
                    ),
                },
            )
        return
    if mode == "si443x":
        from airsweeper import growatt_link

        yield from growatt_link.read(iq, rate)
        return
    recent = {}
    bidcos_ctx = {"messages": {}, "challenges": {}}
    check, layout, skip = MODES[mode]
    for delay, frame, baud in frames(iq, rate, mode):
        b = frame.wire
        if mode == "manchester-7812":
            yield (
                delay,
                check,
                {
                    "layout": layout,
                    "variant": frame.mode,
                    "symbol_rate": baud,
                    "payload_bytes": frame.size,
                    "frame_hex": b.hex(),
                    "payload_hex": b[: frame.size].hex(),
                },
            )
            continue
        start = skip
        if mode == "si443x" and frame.mode == "length":
            start = 5
        end = -1 if mode == "paired-2400" else -2
        data = {
            "layout": layout,
            "frame_hex": b.hex(),
            "variant": frame.mode,
            "symbol_rate": baud,
            "body_hex": b[start:end].hex(),
            "body_length": len(b[start:end]),
            "check_hex": b[end:].hex(),
        }
        if frame.sync_word is not None:
            data["sync_word"] = frame.sync_word
        if start:
            data["length"] = b[start - 1]
        if mode == "paired-2400":
            # Empirical little-endian hundredths of a degree. A sum alone
            # cannot identify a thermostat among packets sharing this sync.
            room, low, high = (int.from_bytes(b[i : i + 2], "little") for i in (4, 6, 8))
            if 0 <= room <= 5000 and 500 <= low <= high <= 3500:
                data.update(
                    type="Room thermostat",
                    measurements=[
                        {"name": key, "value": value / 100, "unit": "°C"}
                        for key, value in (
                            ("temperature", room),
                            ("setback", low),
                            ("setpoint", high),
                        )
                    ],
                )
        if mode == "e9ca":
            header = _homematic_header(b)
            if b[0] >= 14 and header[:3] == b"\x10\x00\x8e":
                # Replies follow within about 50 ms. Keep pairs local to this read.
                recent = {key: t for key, t in recent.items() if delay - t <= 0.1}
                recent[header[3:]] = delay
                for key in ("frame_hex", "body_hex", "check_hex"):
                    data.pop(key, None)
                data.update(type="Homematic IP", body_encrypted=True)
            elif b[0] == 6:
                recent = {key: t for key, t in recent.items() if delay - t <= 0.1}
                if header in recent and recent[header] < delay:
                    data["type"] = "Homematic IP"
            else:
                raw = _bidcos_decode(b)
                if raw is not None:
                    fields, measurements, known = _bidcos_parse(raw)
                    clear_raw = raw
                    sig = _bidcos_signature(raw, _BIDCOS_DEFAULT_KEY)
                    if sig is not None:
                        clear_raw, sig_counter, sig_tag = sig
                        fields, measurements, known = _bidcos_parse(clear_raw)
                        data.update(
                            key_source="default",
                            aes_signature="valid",
                            aes_verified=True,
                            signature_counter=sig_counter,
                            signature_hex=sig_tag,
                        )
                    if known:
                        common = _bidcos_clear_fields(clear_raw)
                        if common is not None:
                            data.update(common)
                            data.update(fields)
                            if measurements:
                                data["measurements"] = measurements
                            # Keep a short-lived context for challenge-response
                            # signing and for the original signed message.
                            typ = clear_raw[2]
                            src, dst, cnt = clear_raw[3:6], clear_raw[6:9], clear_raw[0]
                            if typ == 0x02 and clear_raw[9:10] == b"\x04" and len(clear_raw) >= 17:
                                bidcos_ctx["messages"] = {
                                    k: v
                                    for k, v in bidcos_ctx["messages"].items()
                                    if delay - v[0] <= 0.5
                                }
                                key = (cnt, dst, src)
                                original = bidcos_ctx["messages"].get(key)
                                challenge = clear_raw[10:16]
                                key_idx = clear_raw[16]
                                bidcos_ctx["challenges"][(cnt, dst, src)] = (
                                    delay,
                                    challenge,
                                    key_idx,
                                    original[1] if original else None,
                                )
                                if key_idx in (0, 1):
                                    data["key_source"] = "default"
                                    data["key_number"] = 0
                                else:
                                    data["key_source"] = "unknown"
                                    data["key_number"] = key_idx // 2
                            elif typ == 0x03 and len(clear_raw) >= 25:
                                bidcos_ctx["challenges"] = {
                                    k: v
                                    for k, v in bidcos_ctx["challenges"].items()
                                    if delay - v[0] <= 0.5
                                }
                                challenge_ctx = bidcos_ctx["challenges"].pop((cnt, src, dst), None)
                                response = clear_raw[9:25]
                                data.pop("aes_response_hex", None)
                                data["aes_response"] = True
                                if challenge_ctx is not None:
                                    _, challenge, key_idx, original = challenge_ctx
                                    if key_idx in (0, 1):
                                        data["key_source"] = "default"
                                        data["key_number"] = 0
                                        if original is not None:
                                            auth = _bidcos_verify_response(
                                                _BIDCOS_DEFAULT_KEY, original, challenge, response
                                            )
                                            if auth is not None:
                                                data["aes_verified"] = True
                                                data["auth_hex"] = auth
                                            else:
                                                data["aes_verified"] = False
                                        else:
                                            data["aes_verified"] = None
                                    else:
                                        data["key_source"] = "unknown"
                                        data["key_number"] = key_idx // 2
                                        data["aes_verified"] = None
                                else:
                                    data["key_source"] = "unknown"
                                if (
                                    data.get("key_source") != "default"
                                    or data.get("aes_verified") is False
                                ):
                                    data.update(encrypted=True, header_only=True)
                                    for key in (
                                        "frame_hex",
                                        "body_hex",
                                        "decoded_hex",
                                        "raw_hex",
                                        "payload_hex",
                                    ):
                                        data.pop(key, None)
                            elif typ != 0x02 and typ != 0x03:
                                bidcos_ctx["messages"] = {
                                    k: v
                                    for k, v in bidcos_ctx["messages"].items()
                                    if delay - v[0] <= 0.5
                                }
                                bidcos_ctx["messages"][(cnt, src, dst)] = (delay, clear_raw)
                    elif pair := _bidcos_ack(b, header):
                        data.update(
                            type="BidCoS",
                            source=pair[0],
                            destination=pair[1],
                            parties=[
                                {"scheme": "bidcos", "value": v, "role": "device"} for v in pair
                            ],
                        )
        if start == 5:
            data.update(
                header_hex=b[:4].hex(), layout="four header octets, length, body, big-endian CRC"
            )
        yield delay, check, data
