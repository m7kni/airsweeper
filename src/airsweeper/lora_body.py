"""Explicit LoRa payloads per Xu et al., From Demodulation to Decoding.

Public fields follow:
- LoRaWAN TS001 section 4 and RP002
- Meshtastic firmware (RadioInterface.h, CryptoEngine.cpp, Channels.h, Channels.cpp,
  DisplayFormatters.cpp) and Meshtastic protobufs (mesh.proto, portnums.proto,
  telemetry.proto, storeforward.proto)
- MeshCore (docs/packet_format.md, docs/payloads.md, docs/faq.md, src/Packet.h,
  src/Packet.cpp, src/Mesh.cpp, src/Utils.cpp, src/helpers/BaseChatMesh.cpp,
  src/helpers/AdvertDataHelpers.h)
- AES-128 / CTR per NIST FIPS 197 and NIST SP 800-38A; Ed25519 per RFC 8032

A PHY check says nothing about the application or its authentication.
"""

import hashlib
import hmac
import math
import re
import struct
from binascii import crc_hqx
from functools import cache, reduce
from operator import xor
from typing import Any

import numpy as np
from scipy import fft

from airsweeper import listen_aprs, lorawan
from airsweeper.detectors import lora

# Published default channel keys (D14(b)): Meshtastic AQ== and MeshCore #Public.
_MESHTASTIC_DEFAULT_PSK = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
_MESHTASTIC_DEFAULT_CHANNELS = {
    reduce(xor, name.encode("ascii"), 0) ^ reduce(xor, _MESHTASTIC_DEFAULT_PSK, 0): name
    for name in (
        "LongFast",
        "LongSlow",
        "LongMod",
        "LongTurbo",
        "MediumFast",
        "MediumSlow",
        "ShortFast",
        "ShortSlow",
        "ShortTurbo",
    )
}
_MESHCORE_PUBLIC_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")
_MESHCORE_PUBLIC_HASH = hashlib.sha256(_MESHCORE_PUBLIC_KEY).digest()[0]  # 0x11

_DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _gf_mul(a: int, b: int) -> int:
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return out


def _build_aes_tables() -> tuple[tuple[int, ...], tuple[int, ...]]:
    sbox = [0] * 256
    inv_sbox = [0] * 256
    sbox[0] = 0x63
    inv_sbox[0x63] = 0
    for x in range(1, 256):
        inv = 1
        base = x
        exp = 254
        while exp:
            if exp & 1:
                inv = _gf_mul(inv, base)
            base = _gf_mul(base, base)
            exp >>= 1
        s = inv
        for shift in (1, 2, 3, 4):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        val = s ^ 0x63
        sbox[x] = val
        inv_sbox[val] = x
    return tuple(sbox), tuple(inv_sbox)


_AES_SBOX, _AES_INV_SBOX = _build_aes_tables()


@cache
def _aes128_round_keys(key: bytes) -> tuple[bytes, ...]:
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        temp = words[i - 1][:]
        if i % 4 == 0:
            temp = [_AES_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        words.append([a ^ b for a, b in zip(words[i - 4], temp, strict=True)])
    return tuple(bytes(b for w in words[4 * r : 4 * r + 4] for b in w) for r in range(11))


def _aes128_encrypt_block(key: bytes, block: bytes) -> bytes:
    rkeys = _aes128_round_keys(key)
    state = [b ^ k for b, k in zip(block, rkeys[0], strict=True)]
    for rnd in range(1, 11):
        state = [_AES_SBOX[b] for b in state]
        state = [state[r + 4 * ((c + r) % 4)] for c in range(4) for r in range(4)]
        if rnd < 10:
            mixed = []
            for c in range(4):
                s0, s1, s2, s3 = state[4 * c : 4 * c + 4]
                mixed.extend(
                    (
                        _gf_mul(s0, 2) ^ _gf_mul(s1, 3) ^ s2 ^ s3,
                        s0 ^ _gf_mul(s1, 2) ^ _gf_mul(s2, 3) ^ s3,
                        s0 ^ s1 ^ _gf_mul(s2, 2) ^ _gf_mul(s3, 3),
                        _gf_mul(s0, 3) ^ s1 ^ s2 ^ _gf_mul(s3, 2),
                    )
                )
            state = mixed
        state = [a ^ b for a, b in zip(state, rkeys[rnd], strict=True)]
    return bytes(state)


def _aes128_decrypt_block(key: bytes, block: bytes) -> bytes:
    rkeys = _aes128_round_keys(key)
    state = [b ^ k for b, k in zip(block, rkeys[10], strict=True)]
    for rnd in range(9, -1, -1):
        state = [state[r + 4 * ((c - r) % 4)] for c in range(4) for r in range(4)]
        state = [_AES_INV_SBOX[b] for b in state]
        state = [a ^ b for a, b in zip(state, rkeys[rnd], strict=True)]
        if rnd > 0:
            mixed = []
            for c in range(4):
                s0, s1, s2, s3 = state[4 * c : 4 * c + 4]
                mixed.extend(
                    (
                        _gf_mul(s0, 14) ^ _gf_mul(s1, 11) ^ _gf_mul(s2, 13) ^ _gf_mul(s3, 9),
                        _gf_mul(s0, 9) ^ _gf_mul(s1, 14) ^ _gf_mul(s2, 11) ^ _gf_mul(s3, 13),
                        _gf_mul(s0, 13) ^ _gf_mul(s1, 9) ^ _gf_mul(s2, 14) ^ _gf_mul(s3, 11),
                        _gf_mul(s0, 11) ^ _gf_mul(s1, 13) ^ _gf_mul(s2, 9) ^ _gf_mul(s3, 14),
                    )
                )
            state = mixed
    return bytes(state)


def _aes128_ctr(key: bytes, nonce12: bytes, data: bytes) -> bytes:
    out = bytearray()
    for block_idx, pos in enumerate(range(0, len(data), 16)):
        stream = _aes128_encrypt_block(key, nonce12 + block_idx.to_bytes(4, "big"))
        chunk = data[pos : pos + 16]
        out.extend(a ^ b for a, b in zip(chunk, stream, strict=False))
    return bytes(out)


def _aes128_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    return b"".join(_aes128_decrypt_block(key, data[i : i + 16]) for i in range(0, len(data), 16))


# RFC 8032 Section 5.1 Ed25519 verification for MeshCore ADVERT broadcasts.
_ED25519_P = (1 << 255) - 19
_ED25519_L = (1 << 252) + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)


def _ed25519_base() -> tuple[int, int, int, int]:
    p = _ED25519_P
    by = (4 * pow(5, p - 2, p)) % p
    x2 = ((by * by - 1) * pow(_ED25519_D * by * by + 1, p - 2, p)) % p
    bx = pow(x2, (p + 3) // 8, p)
    if (bx * bx - x2) % p != 0:
        bx = (bx * _ED25519_I) % p
    if bx & 1:
        bx = p - bx
    return (bx, by, 1, (bx * by) % p)


_ED25519_B = _ed25519_base()


def _ed25519_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    p = _ED25519_P
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % p
    b = ((y1 + x1) * (y2 + x2)) % p
    c = (2 * t1 * t2 * _ED25519_D) % p
    dd = (2 * z1 * z2) % p
    e, f, g, h = (b - a) % p, (dd - c) % p, (dd + c) % p, (b + a) % p
    return ((e * f) % p, (g * h) % p, (f * g) % p, (e * h) % p)


def _ed25519_mul(pt: tuple[int, int, int, int], scalar: int) -> tuple[int, int, int, int]:
    acc = (0, 1, 1, 0)
    cur = pt
    while scalar > 0:
        if scalar & 1:
            acc = _ed25519_add(acc, cur)
        cur = _ed25519_add(cur, cur)
        scalar >>= 1
    return acc


def _ed25519_decompress(raw: bytes) -> tuple[int, int, int, int] | None:
    p = _ED25519_P
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= p:
        return None
    u = (y * y - 1) % p
    v = (_ED25519_D * y * y + 1) % p
    v3 = (v * v * v) % p
    v7 = (v3 * v3 * v) % p
    x = (u * v3 * pow((u * v7) % p, (p - 5) // 8, p)) % p
    check = (v * x * x) % p
    if check == (-u) % p:
        x = (x * _ED25519_I) % p
    elif check != u:
        return None
    if x == 0 and sign == 1:
        return None
    if (x & 1) != sign:
        x = p - x
    return (x, y, 1, (x * y) % p)


def _ed25519_verify(pubkey: bytes, message: bytes, signature: bytes) -> bool:
    if len(pubkey) != 32 or len(signature) != 64:
        return False
    r_pt = _ed25519_decompress(signature[:32])
    a_pt = _ed25519_decompress(pubkey)
    if r_pt is None or a_pt is None:
        return False
    s = int.from_bytes(signature[32:64], "little")
    if s >= _ED25519_L:
        return False
    k = (
        int.from_bytes(hashlib.sha512(signature[:32] + pubkey + message).digest(), "little")
        % _ED25519_L
    )
    lhs = _ed25519_mul(_ED25519_B, s)
    rhs = _ed25519_add(r_pt, _ed25519_mul(a_pt, k))
    p = _ED25519_P
    return (lhs[0] * rhs[2] - rhs[0] * lhs[2]) % p == 0 and (
        lhs[1] * rhs[2] - rhs[1] * lhs[2]
    ) % p == 0


def _clean_utf8(raw: bytes, *, allow_empty: bool = False) -> str | None:
    if not raw:
        return "" if allow_empty else None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if _DISALLOWED_CONTROL.search(text):
        return None
    return text


def _pb_parse(
    data: bytes, schema: dict[int, int], *, repeated: frozenset[int] = frozenset()
) -> dict[int, Any] | None:
    """Strictly parse a protobuf message against an exact {field_number: wire_type} schema."""
    fields: dict[int, Any] = {}
    pos = 0
    end = len(data)
    while pos < end:
        tag = 0
        shift = 0
        while True:
            if pos >= end or shift > 35:
                return None
            byte = data[pos]
            pos += 1
            tag |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num == 0 or schema.get(field_num) != wire_type:
            return None
        if wire_type == 0:
            val = 0
            shift = 0
            while True:
                if pos >= end or shift > 63:
                    return None
                byte = data[pos]
                pos += 1
                if shift == 63 and byte > 1:
                    return None
                val |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            value: object = val
        elif wire_type == 1:
            if pos + 8 > end:
                return None
            value = data[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length = 0
            shift = 0
            while True:
                if pos >= end or shift > 28:
                    return None
                byte = data[pos]
                pos += 1
                length |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            if pos + length > end:
                return None
            value = data[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                return None
            value = data[pos : pos + 4]
            pos += 4
        else:
            return None
        if field_num in repeated:
            fields.setdefault(field_num, []).append(value)
        elif field_num in fields:
            return None
        else:
            fields[field_num] = value
    return fields


def _pb_int32(value: int) -> int | None:
    if value >= 1 << 63:
        value -= 1 << 64
    elif value >= 1 << 31 and value < 1 << 32:
        value -= 1 << 32
    return value if -(1 << 31) <= value < (1 << 31) else None


def _pb_uint32(value: int) -> int | None:
    return value if 0 <= value <= 0xFFFFFFFF else None


def _pb_bool(value: int) -> bool | None:
    return bool(value) if value in (0, 1) else None


def _pb_float32(raw: bytes) -> float | None:
    val = struct.unpack("<f", raw)[0]
    return val if math.isfinite(val) else None


_DATA_SCHEMA = {
    1: 0,  # portnum
    2: 2,  # payload
    3: 0,  # want_response
    4: 5,  # dest
    5: 5,  # source
    6: 5,  # request_id
    7: 5,  # reply_id
    8: 5,  # emoji
    9: 0,  # bitfield
    10: 2,  # xeddsa_signature
}
_POSITION_SCHEMA = {
    1: 5,  # latitude_i (sfixed32)
    2: 5,  # longitude_i (sfixed32)
    3: 0,  # altitude (int32)
    4: 5,  # time (fixed32)
    5: 0,  # location_source
    6: 0,  # altitude_source
    7: 5,  # timestamp (fixed32)
    8: 0,  # timestamp_millis_adjust
    9: 0,  # altitude_hae (sint32)
    10: 0,  # altitude_geoidal_separation (sint32)
    11: 0,  # PDOP
    12: 0,  # HDOP
    13: 0,  # VDOP
    14: 0,  # gps_accuracy
    15: 0,  # ground_speed
    16: 0,  # ground_track
    17: 0,  # fix_quality
    18: 0,  # fix_type
    19: 0,  # sats_in_view
    20: 0,  # sensor_id
    21: 0,  # next_update
    22: 0,  # seq_number
    23: 0,  # precision_bits
}
_USER_SCHEMA = {
    1: 2,  # id
    2: 2,  # long_name
    3: 2,  # short_name
    4: 2,  # macaddr
    5: 0,  # hw_model
    6: 0,  # is_licensed
    7: 0,  # role
    8: 2,  # public_key
    9: 0,  # is_unmessagable
}
_TELEMETRY_SCHEMA = {
    1: 5,  # time
    2: 2,  # device_metrics
    3: 2,  # environment_metrics
    4: 2,  # air_quality_metrics
    5: 2,  # power_metrics
    6: 2,  # local_stats
    7: 2,  # health_metrics
    8: 2,  # host_metrics
    9: 2,  # traffic_management_stats
    11: 2,  # soil_water_metrics
}
_DEVICE_METRICS_SCHEMA = {
    1: 0,  # battery_level
    2: 5,  # voltage
    3: 5,  # channel_utilization
    4: 5,  # air_util_tx
    5: 0,  # uptime_seconds
}
_ENVIRONMENT_METRICS_SCHEMA = {
    **dict.fromkeys((1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20, 22, 23), 5),
    **dict.fromkeys(range(24, 40), 5),
    41: 5,
    **dict.fromkeys((7, 13, 21, 40), 0),
}
_AIR_QUALITY_SCHEMA = {
    **dict.fromkeys((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 19, 20, 26), 0),
    **dict.fromkeys((14, 15, 16, 17, 18, 21, 22, 23, 24, 25), 5),
}
_POWER_METRICS_SCHEMA = dict.fromkeys(range(1, 17), 5)
_LOCAL_STATS_SCHEMA = {
    **dict.fromkeys((1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15), 0),
    2: 5,
    3: 5,
}
_HEALTH_METRICS_SCHEMA = {1: 0, 2: 0, 3: 5}
_HOST_METRICS_SCHEMA = {**dict.fromkeys(range(1, 9), 0), 9: 2}
_TRAFFIC_STATS_SCHEMA = dict.fromkeys(range(1, 8), 0)
_SOIL_WATER_SCHEMA = dict.fromkeys(range(1, 16), 5)
_STORE_FORWARD_SCHEMA = {1: 0, 2: 2, 3: 2, 4: 2, 5: 2, 6: 0}
_SF_STATS_SCHEMA = dict.fromkeys(range(1, 10), 0)
_SF_HISTORY_SCHEMA = {1: 0, 2: 0, 3: 0}
_SF_HEARTBEAT_SCHEMA = {1: 0, 2: 0}
_SF_RR_NAMES = {
    0: "UNSET",
    1: "ROUTER_ERROR",
    2: "ROUTER_HEARTBEAT",
    3: "ROUTER_PING",
    4: "ROUTER_PONG",
    5: "ROUTER_BUSY",
    6: "ROUTER_HISTORY",
    7: "ROUTER_STATS",
    8: "ROUTER_TEXT_DIRECT",
    9: "ROUTER_TEXT_BROADCAST",
    64: "CLIENT_ERROR",
    65: "CLIENT_HISTORY",
    66: "CLIENT_STATS",
    67: "CLIENT_PING",
    68: "CLIENT_PONG",
    106: "CLIENT_ABORT",
}
_MESHTASTIC_PORTS = {
    1: "TEXT_MESSAGE_APP",
    3: "POSITION_APP",
    4: "NODEINFO_APP",
    65: "STORE_FORWARD_APP",
    67: "TELEMETRY_APP",
}


def _meshtastic_position(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _POSITION_SCHEMA)
    if not pb:
        return None
    if 5 in pb and pb[5] not in (0, 1, 2, 3):
        return None
    if 6 in pb and pb[6] not in (0, 1, 2, 3, 4):
        return None
    if 23 in pb and not (0 <= pb[23] <= 32):
        return None
    out: dict[str, object] = {}
    if 1 in pb and 2 in pb:
        lat_i = int.from_bytes(pb[1], "little", signed=True)
        lon_i = int.from_bytes(pb[2], "little", signed=True)
        lat, lon = lat_i / 1e7, lon_i / 1e7
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        if lat_i != 0 or lon_i != 0:
            out.update(
                position_format="meshtastic", latitude=round(lat, 7), longitude=round(lon, 7)
            )
    elif 1 in pb or 2 in pb:
        return None
    if 3 in pb:
        alt = _pb_int32(pb[3])
        if alt is None or not (-10_000 <= alt <= 100_000):
            return None
        out["altitude_m"] = alt
    if 15 in pb:
        speed = _pb_uint32(pb[15])
        if speed is None or speed > 5_000:
            return None
        out["speed_kmh"] = speed
    if 16 in pb:
        track = _pb_uint32(pb[16])
        if track is None or track > 36_000:
            return None
        out["course_deg"] = round(track / 100.0, 2)
    if 19 in pb:
        sats = _pb_uint32(pb[19])
        if sats is None or sats > 128:
            return None
        out["sats_in_view"] = sats
    if 23 in pb:
        out["precision_bits"] = int(pb[23])
    if 4 in pb:
        out["position_time"] = int.from_bytes(pb[4], "little")
    return out if out else None


def _meshtastic_nodeinfo(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _USER_SCHEMA)
    if not pb:
        return None
    out: dict[str, object] = {}
    for num, key in ((1, "node_id"), (2, "long_name"), (3, "short_name")):
        if num in pb:
            text = _clean_utf8(pb[num], allow_empty=True)
            if text is None:
                return None
            if text:
                out[key] = text
    if 4 in pb and len(pb[4]) not in (0, 6):
        return None
    if 5 in pb:
        hw = _pb_uint32(pb[5])
        if hw is None or hw > 511:
            return None
        out["hw_model"] = hw
    if 6 in pb:
        licensed = _pb_bool(pb[6])
        if licensed is None:
            return None
        out["is_licensed"] = licensed
    if 7 in pb:
        role = _pb_uint32(pb[7])
        if role is None or role > 63:
            return None
        out["role"] = role
    if 8 in pb:
        pk = pb[8]
        if len(pk) not in (0, 32):
            return None
        if pk:
            out["public_key"] = pk.hex()
    if 9 in pb:
        unmsg = _pb_bool(pb[9])
        if unmsg is None:
            return None
        out["is_unmessagable"] = unmsg
    if not any(k in out for k in ("node_id", "long_name", "short_name")):
        return None
    return out


def _meshtastic_telemetry(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _TELEMETRY_SCHEMA)
    if not pb:
        return None
    variants = [k for k in pb if k != 1]
    if len(variants) != 1:
        return None
    variant = variants[0]
    raw = pb[variant]
    assert isinstance(raw, bytes)
    out: dict[str, object] = {}
    if 1 in pb:
        out["telemetry_time"] = int.from_bytes(pb[1], "little")
    measurements: list[dict[str, object]] = []
    if variant == 2:
        sub = _pb_parse(raw, _DEVICE_METRICS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "device_metrics"
        if 1 in sub:
            batt = _pb_uint32(sub[1])
            if batt is None:
                return None
            if batt <= 200:
                measurements.append({"name": "battery_level", "value": batt, "unit": "%"})
        for num, name, unit, bounds in (
            (2, "voltage", "V", (0.0, 100.0)),
            (3, "channel_utilization", "%", (0.0, 100.0)),
            (4, "air_util_tx", "%", (0.0, 100.0)),
        ):
            if num in sub:
                val = _pb_float32(sub[num])
                if val is None:
                    return None
                if bounds[0] <= val <= bounds[1]:
                    measurements.append({"name": name, "value": round(val, 4), "unit": unit})
        if 5 in sub:
            up = _pb_uint32(sub[5])
            if up is None:
                return None
            measurements.append({"name": "uptime", "value": up, "unit": "s"})
        if not measurements:
            return None
    elif variant == 3:
        sub = _pb_parse(raw, _ENVIRONMENT_METRICS_SCHEMA, repeated=frozenset({23}))
        if not sub:
            return None
        out["telemetry_variant"] = "environment_metrics"
        env_float_specs = (
            (1, "temperature", "C", (-100.0, 150.0)),
            (2, "humidity", "%", (0.0, 100.0)),
            (3, "pressure", "hPa", (0.0, 2000.0)),
            (4, "gas_resistance", "MOhm", (0.0, 1e6)),
            (5, "voltage", "V", (0.0, 100.0)),
            (6, "current", "mA", (-1e5, 1e5)),
            (14, "wind_speed", "m/s", (0.0, 200.0)),
            (22, "soil_temperature", "C", (-100.0, 150.0)),
        )
        env_uint_specs = (
            (7, "iaq", "index", 500),
            (13, "wind_direction", "deg", 360),
            (21, "soil_moisture", "%", 100),
        )
        for num, name, unit, bounds in env_float_specs:
            if num in sub:
                val = _pb_float32(sub[num])
                if val is None:
                    return None
                if bounds[0] <= val <= bounds[1]:
                    measurements.append({"name": name, "value": round(val, 4), "unit": unit})
        for num, name, unit, upper in env_uint_specs:
            if num in sub:
                val_i = _pb_uint32(sub[num])
                if val_i is None:
                    return None
                if val_i <= upper:
                    measurements.append({"name": name, "value": val_i, "unit": unit})
        # Validate any remaining fields in EnvironmentMetrics are well-formed and finite.
        checked_nums = {num for num, *_ in env_float_specs} | {num for num, *_ in env_uint_specs}
        for num, val_raw in sub.items():
            if num in checked_nums:
                continue
            if _ENVIRONMENT_METRICS_SCHEMA[num] == 5:
                items = val_raw if isinstance(val_raw, list) else [val_raw]
                if any(_pb_float32(v) is None for v in items):
                    return None
            elif _pb_uint32(val_raw) is None:
                return None
        if not measurements and sub.keys() <= checked_nums:
            return None
    else:
        variant_specs = {
            4: ("air_quality_metrics", _AIR_QUALITY_SCHEMA),
            5: ("power_metrics", _POWER_METRICS_SCHEMA),
            6: ("local_stats", _LOCAL_STATS_SCHEMA),
            7: ("health_metrics", _HEALTH_METRICS_SCHEMA),
            8: ("host_metrics", _HOST_METRICS_SCHEMA),
            9: ("traffic_management_stats", _TRAFFIC_STATS_SCHEMA),
            11: ("soil_water_metrics", _SOIL_WATER_SCHEMA),
        }
        vname, vschema = variant_specs[variant]
        sub = _pb_parse(raw, vschema)
        if not sub:
            return None
        for num, val_raw in sub.items():
            if vschema[num] == 5 and _pb_float32(val_raw) is None:
                return None
            if variant == 8 and num == 9 and _clean_utf8(val_raw, allow_empty=True) is None:
                return None
        out["telemetry_variant"] = vname
    if measurements:
        out["measurements"] = measurements
    return out


def _meshtastic_store_forward(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _STORE_FORWARD_SCHEMA)
    if not pb:
        return None
    variants = [k for k in (2, 3, 4, 5) if k in pb]
    if len(variants) > 1:
        return None
    out: dict[str, object] = {}
    if 1 in pb:
        rr = pb[1]
        if rr not in _SF_RR_NAMES:
            return None
        out["store_forward_type"] = _SF_RR_NAMES[rr]
    if 6 in pb:
        orig = _pb_uint32(pb[6])
        if orig is None:
            return None
        out["original_id"] = orig
    if 2 in pb:
        sub = _pb_parse(pb[2], _SF_STATS_SCHEMA)
        if not sub:
            return None
        if 7 in sub and _pb_bool(sub[7]) is None:
            return None
        out["stats"] = {
            k: (bool(sub[n]) if n == 7 else int(sub[n]))
            for n, k in (
                (1, "messages_total"),
                (2, "messages_saved"),
                (3, "messages_max"),
                (4, "up_time"),
                (5, "requests"),
                (6, "requests_history"),
                (7, "heartbeat"),
                (8, "return_max"),
                (9, "return_window"),
            )
            if n in sub
        }
    elif 3 in pb:
        sub = _pb_parse(pb[3], _SF_HISTORY_SCHEMA)
        if not sub:
            return None
        out["history"] = {
            k: int(sub[n])
            for n, k in ((1, "history_messages"), (2, "window"), (3, "last_request"))
            if n in sub
        }
    elif 4 in pb:
        sub = _pb_parse(pb[4], _SF_HEARTBEAT_SCHEMA)
        if not sub:
            return None
        out["heartbeat"] = {
            k: int(sub[n]) for n, k in ((1, "period"), (2, "secondary")) if n in sub
        }
    elif 5 in pb:
        text = _clean_utf8(pb[5])
        if text is None:
            return None
        out["text"] = text
    if not out or (len(out) == 1 and out.get("store_forward_type") == "UNSET"):
        return None
    return out


def _meshtastic_default_app(
    data: bytes, source: int, packet_id: int, channel_hash: int
) -> dict | None:
    channel = _MESHTASTIC_DEFAULT_CHANNELS.get(channel_hash)
    if channel is None or len(data) <= 16:
        return None
    nonce12 = packet_id.to_bytes(4, "little") + bytes(4) + source.to_bytes(4, "little")
    plain = _aes128_ctr(_MESHTASTIC_DEFAULT_PSK, nonce12, data[16:])
    outer = _pb_parse(plain, _DATA_SCHEMA)
    if not outer or 1 not in outer or 2 not in outer:
        return None
    portnum = outer[1]
    port_name = _MESHTASTIC_PORTS.get(portnum)
    if port_name is None:
        return None
    payload = outer[2]
    if not isinstance(payload, bytes) or not payload:
        return None
    if 3 in outer and _pb_bool(outer[3]) is None:
        return None
    if 9 in outer and _pb_uint32(outer[9]) is None:
        return None
    if portnum == 1:
        text = _clean_utf8(payload)
        if text is None:
            return None
        app: dict[str, object] = {"text": text}
    elif portnum == 3:
        parsed = _meshtastic_position(payload)
        if parsed is None:
            return None
        app = parsed
    elif portnum == 4:
        parsed = _meshtastic_nodeinfo(payload)
        if parsed is None:
            return None
        app = parsed
    elif portnum == 65:
        parsed = _meshtastic_store_forward(payload)
        if parsed is None:
            return None
        app = parsed
    elif portnum == 67:
        parsed = _meshtastic_telemetry(payload)
        if parsed is None:
            return None
        app = parsed
    else:
        return None
    app["channel"] = channel
    app["port"] = port_name
    app["portnum"] = int(portnum)
    app["frame_hex"] = data.hex()
    if 3 in outer:
        app["want_response"] = bool(outer[3])
    for num, key in ((6, "request_id"), (7, "reply_id"), (8, "emoji")):
        if num in outer:
            app[key] = int.from_bytes(outer[num], "little")
    return app


_MESHCORE_ROUTES = {
    0x00: "transport-flood",
    0x01: "flood",
    0x02: "direct",
    0x03: "transport-direct",
}
_MESHCORE_TYPES = {
    0x00: "req",
    0x01: "response",
    0x02: "txt_msg",
    0x03: "ack",
    0x04: "advert",
    0x05: "grp_txt",
    0x06: "grp_data",
    0x07: "anon_req",
    0x08: "path",
    0x09: "trace",
    0x0A: "multipart",
    0x0B: "control",
    0x0F: "raw_custom",
}
_MESHCORE_CLEAR_TYPES = frozenset({"ack", "trace", "control"})
_MESHCORE_NODE_TYPES = {1: "chat", 2: "repeater", 3: "room", 4: "sensor"}


def _meshcore_advert(payload: bytes) -> dict | None:
    if len(payload) < 100 or len(payload) > 132:
        return None
    pubkey = payload[:32]
    ts_bytes = payload[32:36]
    sig = payload[36:100]
    appdata = payload[100:]
    if not _ed25519_verify(pubkey, pubkey + ts_bytes + appdata, sig):
        return None
    out: dict[str, object] = {
        "public_key": pubkey.hex(),
        "timestamp": int.from_bytes(ts_bytes, "little"),
        "parties": [{"scheme": "meshcore", "value": pubkey.hex(), "role": "sender"}],
    }
    if appdata:
        flags = appdata[0]
        node_type = flags & 0x0F
        if node_type > 4:
            return None
        if node_type:
            out["node_type"] = _MESHCORE_NODE_TYPES[node_type]
        pos = 1
        if flags & 0x10:
            if pos + 8 > len(appdata):
                return None
            lat_i = int.from_bytes(appdata[pos : pos + 4], "little", signed=True)
            lon_i = int.from_bytes(appdata[pos + 4 : pos + 8], "little", signed=True)
            pos += 8
            lat, lon = lat_i / 1_000_000, lon_i / 1_000_000
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return None
            if lat_i != 0 or lon_i != 0:
                out.update(
                    position_format="meshcore", latitude=round(lat, 6), longitude=round(lon, 6)
                )
        if flags & 0x20:
            if pos + 2 > len(appdata):
                return None
            pos += 2
        if flags & 0x40:
            if pos + 2 > len(appdata):
                return None
            pos += 2
        if flags & 0x80:
            name = _clean_utf8(appdata[pos:])
            if name is None:
                return None
            out["node_name"] = name
        elif pos != len(appdata):
            return None
    return out


def _meshcore_public_text(payload: bytes) -> dict | None:
    if len(payload) < 19 or payload[0] != _MESHCORE_PUBLIC_HASH:
        return None
    mac = payload[1:3]
    ciphertext = payload[3:]
    if len(ciphertext) % 16 != 0:
        return None
    expected = hmac.new(_MESHCORE_PUBLIC_KEY, ciphertext, hashlib.sha256).digest()[:2]
    if not hmac.compare_digest(mac, expected):
        return None
    plain = _aes128_ecb_decrypt(_MESHCORE_PUBLIC_KEY, ciphertext)
    timestamp = int.from_bytes(plain[:4], "little")
    txt_flags = plain[4]
    if txt_flags >> 2 != 0:
        return None
    raw_text = plain[5:]
    stripped = raw_text.rstrip(b"\x00")
    if len(raw_text) - len(stripped) > 15 or b"\x00" in stripped:
        return None
    text = _clean_utf8(stripped)
    if text is None:
        return None
    return {"channel": "Public", "timestamp": timestamp, "text": text}


def _meshcore(data: bytes) -> dict:
    if len(data) < 3:
        return {"frame_hex": data.hex()}
    header = data[0]
    route_code = header & 0x03
    type_code = (header >> 2) & 0x0F
    version = ((header >> 6) & 0x03) + 1
    payload_type = _MESHCORE_TYPES.get(type_code)
    if payload_type is None:
        return {"frame_hex": data.hex()}
    pos = 1
    transport_codes = None
    if route_code in (0x00, 0x03):
        if pos + 4 >= len(data):
            return {"frame_hex": data.hex()}
        transport_codes = [
            int.from_bytes(data[pos : pos + 2], "little"),
            int.from_bytes(data[pos + 2 : pos + 4], "little"),
        ]
        pos += 4
    path_len = data[pos]
    pos += 1
    hash_size = (path_len >> 6) + 1
    hops = path_len & 0x3F
    path_bytes = hops * hash_size
    if hash_size == 4 or path_bytes > 64 or pos + path_bytes >= len(data):
        return {"frame_hex": data.hex()}
    path = data[pos : pos + path_bytes]
    payload = data[pos + path_bytes :]
    if len(payload) > 184:
        return {"frame_hex": data.hex()}
    item: dict[str, object] = {
        "network": "meshcore",
        "route_type": _MESHCORE_ROUTES[route_code],
        "payload_type": payload_type,
        "payload_version": version,
        "path_hops": hops,
        "path_hash_size": hash_size,
    }
    if path:
        item["path_hex"] = path.hex()
    if transport_codes is not None:
        item["transport_codes"] = transport_codes
    if payload_type == "advert" and version == 1:
        item["frame_hex"] = data.hex()
        if advert := _meshcore_advert(payload):
            item.update(advert)
    elif payload_type == "grp_txt" and version == 1:
        item["channel_hash"] = payload[0]
        if decoded := _meshcore_public_text(payload):
            item.update(decoded)
            item["frame_hex"] = data.hex()
    elif payload_type in _MESHCORE_CLEAR_TYPES:
        item["frame_hex"] = data.hex()
    return item


def _block(lines, rows, reduced):
    values = lines // 4 if reduced else (lines - 1) % (1 << rows)
    gray = values ^ (values >> 1)
    for i in range(rows):
        word = sum(((int(v) >> ((i - j) % rows)) & 1) << j for j, v in enumerate(gray))
        # The 4/7 and 4/8 codes can correct a single error. The shorter
        # codes offer detection only. Leave those data bits for the CRC.
        if len(lines) >= 7:
            masks = (0x17, 0x2E, 0x4B, 0x8D)[: len(lines) - 4]
            syndrome = sum(((word & m).bit_count() & 1) << k for k, m in enumerate(masks))
            columns = (13, 7, 11, 14) if len(lines) == 8 else (5, 7, 3, 6)
            if syndrome in columns:
                word ^= 1 << columns.index(syndrome)
        yield word & 15


def _shape(hit, retry=False):
    """Data symbols, nibbles, rows of the first and later blocks, and the low data rate flag."""
    length, cr, has_crc = hit.header
    sf = hit.factor
    slow = ((1 << sf) / hit.bandwidth_hz > 0.016) != retry
    first = sf - 2 if sf >= 7 else sf
    rows = sf - 2 * slow
    nibbles = 2 * (length + 2 * has_crc)
    blocks = max(0, (5 + nibbles - first + rows - 1) // rows)
    return 8 + blocks * (cr + 4), nibbles, first, rows, slow


def seconds(hit, *, retry=False):
    """From the start of the samples searched to the end of the packet, by its checked header."""
    return (hit.clock[0] + _shape(hit, retry)[0] * (1 << hit.factor)) / hit.bandwidth_hz


def payload(chips, hit, *, rate=None, inverted=False, retry=False, soft=None):
    """Read one LDRO setting. Only inverted LoRaWAN downlinks may omit the PHY CRC (RP002)."""
    if hit.clock is None or hit.header is None:
        return None
    length, _, has_crc = hit.header
    if length < 2 or (not has_crc and (retry or not inverted or hit.sync != lora.LORAWAN_SYNC)):
        return None
    sf = hit.factor
    size = 1 << sf
    count, _, _, _, slow = _shape(hit, retry)
    begin, carrier, frac, half = hit.clock
    begin = 2 * begin + int(half) - (carrier % 2)
    end = begin + 2 * size * count
    if rate is not None:
        chips = lora._chips(chips, rate, 2 * hit.bandwidth_hz, end)
    if end > len(chips):
        return None
    data = chips[begin:end:2]
    if inverted:
        data = data.conj()
    bins = np.arange(size)
    ref = np.exp(
        -1j * np.pi * (bins * bins / size - bins + 2 * (frac + carrier // 2) * bins / size)
    ).astype("c8")
    tones = fft.fft(data.reshape(count, size) * ref, axis=1)
    lines = np.argmax(abs(tones), axis=1)
    body = _decode(lines, hit, retry, soft, tones)
    if body is not None or not has_crc or sf < 11 or retry or slow or soft is not None:
        return body

    # A mistimed chirp has two peaks one bandwidth apart. Fold their
    # powers at two samples per chip, then follow the fractional bin
    # from symbol to symbol. The first eight symbols are 1 modulo 4.
    # One extra CRC trial (at most 3/65536 including the LDRO retry,
    # conditional on a header and uniform random check bytes).
    t = np.arange(2 * size) / 2
    ref = np.exp(-1j * np.pi * (t * t / size - t + 2 * (frac + carrier // 2) * t / size)).astype(
        "c8"
    )
    data = chips[begin:end].reshape(count, 2 * size)
    if inverted:
        data = data.conj()
    # Bound the scratch space for a full-length SF12 packet.
    peaks = np.empty(count)
    for start in range(0, count, 16):
        batch = data[start : start + 16]
        power = abs(fft.fft(batch * ref, n=8 * size, axis=1)) ** 2
        folded = power.reshape(len(batch), 2, -1).sum(axis=1)
        peaks[start : start + 16] = np.argmax(folded, axis=1) / 4
    drift = np.unwrap(peaks % 1, period=1)
    drift += np.rint(np.median((peaks[:8] + 1) % 4 - 2 - drift[:8]))
    corrected = np.rint(peaks - drift).astype(int) % size
    return _decode(corrected, hit, retry, soft, tones)


def _decode(lines, hit, retry, soft, tones):
    length, cr, has_crc = hit.header
    _, nibbles, first, rows, slow = _shape(hit, retry)
    sf = hit.factor
    words = list(_block(lines[:8], first, sf >= 7))[5:]
    if soft is not None and rows == sf == 8 and has_crc:
        extra = soft(tones[8:], cr)
        if extra is None:
            return None
        words.extend(extra)
    else:
        for block in lines[8:].reshape(-1, 4 + cr):
            words.extend(_block(block, rows, slow))
    raw = bytearray(words[i] + 16 * words[i + 1] for i in range(0, nibbles, 2))
    state = 255
    for i in range(length):
        raw[i] ^= state
        state = ((state << 1) & 255) | ((state & 0xB8).bit_count() & 1)
    if not has_crc:
        # TS001 data down, unconfirmed or confirmed. No join or uplink guesses.
        return bytes(raw) if raw[0] in (0x60, 0xA0) else None
    check = crc_hqx(raw[:-4], 0) ^ int.from_bytes(raw[-4:-2], "big")
    if check != int.from_bytes(raw[-2:], "little"):
        return None
    return bytes(raw[:-2])


def _aprs(data):
    # The first colon ends the TNC2 header. The report itself can contain colons.
    header, _, body = data.partition(b":")
    match = re.fullmatch(rb"<\xff\x01([A-Z0-9-]{1,9})>([A-Z0-9-]{1,9})(?:,[ -~]+)?", header)
    if not match or not re.fullmatch(rb"[ -~]+", body):
        return None
    source, dest = (v.decode("ascii") for v in match.groups())
    frame = data.hex()
    item = {
        "network": "lora-aprs",
        "body_hex": frame,  # Historical reader field.
        "frame_hex": frame,
        "text": data[3:].decode("ascii"),
        "parties": [
            {"scheme": "callsign", "value": source, "role": "sender"},
            {"scheme": "callsign", "value": dest, "role": "receiver"},
        ],
    }
    if report := listen_aprs.report(body, dest):
        item["report"] = report
        if "latitude" in report and "longitude" in report:
            item.update(
                position_format="aprs", latitude=report["latitude"], longitude=report["longitude"]
            )
    return item


def public(data, sync, *, profile=None):
    """Parse open headers, published default public channels and checked clear LoRa frames."""
    if sync in (None, 0x12) and data.startswith(b"<\xff\x01") and (item := _aprs(data)):
        return item
    if sync == lora.MESHTASTIC_SYNC and len(data) >= 16:
        dest = int.from_bytes(data[:4], "little")
        source = int.from_bytes(data[4:8], "little")
        packet_id = int.from_bytes(data[8:12], "little")
        flags = data[12]
        channel_hash = data[13]
        item: dict[str, object] = {
            "network": "meshtastic",
            "source": source,
            "destination": dest,
            "packet_id": packet_id,
            "hop_limit": flags & 7,
            "want_ack": bool(flags & 8),
            "via_mqtt": bool(flags & 16),
            "hop_start": flags >> 5,
            "channel_hash": channel_hash,
            "next_hop": data[14],
            "relay": data[15],
            "parties": [
                {"scheme": "meshtastic", "value": str(v), "role": r}
                for r, v in [("sender", source), ("receiver", dest)]
            ],
        }
        if app := _meshtastic_default_app(data, source, packet_id, channel_hash):
            item.update(app)
        return item
    if sync == lora.LORAWAN_SYNC:
        return lorawan.public(data)
    if profile == "meshcore":
        return _meshcore(data)
    if sync != lora.MESHTASTIC_SYNC:
        return {"frame_hex": data.hex()}
    return {}
