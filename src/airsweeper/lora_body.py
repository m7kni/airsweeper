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
_MESHTASTIC_PRESET_NAMES = (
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


def _xor_hash(data: bytes) -> int:
    return reduce(xor, data, 0)


_MESHTASTIC_DEFAULT_CHANNELS = {
    _xor_hash(name.encode("ascii")) ^ _xor_hash(_MESHTASTIC_DEFAULT_PSK): name
    for name in _MESHTASTIC_PRESET_NAMES
}
# Channel hash to candidate (name, key) pairs: unencrypted PSK=0 and the
# public 1-byte PSK aliases 0x01..0x0A (firmware Channels::getKey).
_MESHTASTIC_CHANNEL_CANDIDATES: dict[int, list[tuple[str, bytes | None]]] = {}
for _name in _MESHTASTIC_PRESET_NAMES:
    _name_hash = _xor_hash(_name.encode("ascii"))
    _MESHTASTIC_CHANNEL_CANDIDATES.setdefault(_name_hash, []).append((_name, None))
    for _psk_index in range(1, 11):
        _key = _MESHTASTIC_DEFAULT_PSK[:15] + bytes([_psk_index])
        _hash = _name_hash ^ _xor_hash(_key)
        _MESHTASTIC_CHANNEL_CANDIDATES.setdefault(_hash, []).append((_name, _key))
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


def _pb_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    value = 0
    shift = 0
    end = len(data)
    while True:
        if pos >= end or shift > 63:
            return None
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            return None
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7


def _pb_skip(data: bytes, pos: int, wire_type: int, group: int | None = None) -> int | None:
    """Advance past one unknown field by wire type, including nested groups."""
    end = len(data)
    if wire_type == 0:
        read = _pb_varint(data, pos)
        return None if read is None else read[1]
    if wire_type == 1:
        return pos + 8 if pos + 8 <= end else None
    if wire_type == 2:
        read = _pb_varint(data, pos)
        if read is None:
            return None
        length, pos = read
        return pos + length if pos + length <= end else None
    if wire_type == 5:
        return pos + 4 if pos + 4 <= end else None
    if wire_type in (3, 4):
        while pos < end:
            tag, pos = _pb_varint(data, pos) or (None, pos)
            if tag is None:
                return None
            number, inner = tag >> 3, tag & 7
            if number == 0:
                return None
            if inner == 4:
                return pos if number == group else None
            next_pos = _pb_skip(data, pos, inner, number)
            if next_pos is None:
                return None
            pos = next_pos
        return None
    return None


def _pb_parse(
    data: bytes, schema: dict[int, int], *, repeated: frozenset[int] = frozenset()
) -> dict[int, Any] | None:
    """Parse known protobuf fields strictly and skip unknown fields by wire type."""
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
        if field_num == 0:
            return None
        if field_num not in schema:
            pos = _pb_skip(data, pos, wire_type, field_num if wire_type == 3 else None)
            if pos is None:
                return None
            continue
        if wire_type == 2 and schema[field_num] == 5 and field_num in repeated:
            # Proto3 packed repeated fixed32 values (for example one_wire_temperature).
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
            if length % 4 or pos + length > end:
                return None
            for offset in range(pos, pos + length, 4):
                fields.setdefault(field_num, []).append(data[offset : offset + 4])
            pos += length
            continue
        if schema[field_num] != wire_type:
            return None
        if wire_type == 0:
            read = _pb_varint(data, pos)
            if read is None:
                return None
            value, pos = read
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


# Unishox2 decompression (Apache-2.0, Siara Logics) for Meshtastic compressed text.
_USX_SETS = (
    (
        0,
        32,
        101,
        116,
        97,
        111,
        105,
        110,
        115,
        114,
        108,
        99,
        100,
        104,
        117,
        112,
        109,
        98,
        103,
        119,
        102,
        121,
        118,
        107,
        113,
        106,
        120,
        122,
    ),
    (
        34,
        123,
        125,
        95,
        60,
        62,
        58,
        10,
        0,
        91,
        93,
        92,
        59,
        39,
        9,
        64,
        42,
        38,
        63,
        33,
        94,
        124,
        13,
        126,
        96,
        0,
        0,
        0,
    ),
    (
        0,
        44,
        46,
        48,
        49,
        57,
        50,
        53,
        45,
        47,
        51,
        52,
        54,
        55,
        56,
        40,
        41,
        32,
        61,
        43,
        36,
        37,
        35,
        0,
        0,
        0,
        0,
        0,
    ),
)
_USX_VSECTIONS = (0x7F, 0xBF, 0xDF, 0xEF, 0xFF)
_USX_VSECTION_POS = (0, 4, 8, 12, 20)
_USX_VSECTION_MASK = (0x7F, 0x3F, 0x1F, 0x0F, 0x0F)
_USX_VSECTION_SHIFT = (5, 4, 3, 1, 0)
_USX_VLOOKUP = (
    32,
    32,
    65,
    66,
    99,
    100,
    101,
    102,
    103,
    103,
    136,
    137,
    170,
    170,
    171,
    171,
    172,
    172,
    205,
    206,
    207,
    207,
    208,
    208,
    209,
    209,
    242,
    243,
    244,
    245,
    246,
    247,
    248,
    249,
    250,
    251,
)
_USX_COUNT_BITS = (2, 4, 7, 11, 16)
_USX_COUNT_ADDER = (4, 20, 148, 2196, 67732)
_USX_UNI_BITS = (6, 12, 14, 16, 21)
_USX_UNI_ADDER = (0, 64, 4160, 20544, 86080)
_USX_HCODES = (0x00, 0x40, 0x80, 0xC0, 0xE0)
_USX_HLENS = (2, 2, 2, 3, 3)
_USX_FREQ = ('": "', '": ', "</", '="', '":"', "://")
_USX_TEMPLATES = ("tfff-of-tfTtf:rf:rf.fffZ", "tfff-of-tf", "(fff) fff-ffff", "tf:rf:rf")
_USX_MASKS = (0x80, 0xC0, 0xE0, 0xF0, 0xF8, 0xFC, 0xFE, 0xFF)


def _unishox2_decompress(data: bytes, *, limit: int = 8192) -> bytes | None:
    total = len(data) * 8

    def bit(at: int) -> int:
        return 1 if at < total and data[at >> 3] & (0x80 >> (at & 7)) else 0

    def read8(at: int) -> int:
        pos = at >> 3
        shift = at & 7
        code = (data[pos] << shift) & 0xFF if pos < len(data) else 0
        pos += 1
        if pos < len(data):
            code |= data[pos] >> (8 - shift) if shift else 0
        else:
            code |= (0xFF >> (8 - shift)) & 0xFF if shift else 0
        return code & 0xFF

    def vcode(at: int) -> tuple[int, int]:
        if at >= total:
            return 99, at
        code = read8(at)
        for i in range(5):
            if code <= _USX_VSECTIONS[i]:
                entry = _USX_VLOOKUP[
                    _USX_VSECTION_POS[i]
                    + ((code & _USX_VSECTION_MASK[i]) >> _USX_VSECTION_SHIFT[i])
                ]
                at += (entry >> 5) + 1
                if at > total:
                    return 99, at
                return entry & 0x1F, at
        return 99, at

    def hcode(at: int) -> tuple[int, int]:
        if not _USX_HLENS[0]:
            return 0, at
        if at >= total:
            return 99, at
        code = read8(at)
        for i, length in enumerate(_USX_HLENS):
            if length and (code & _USX_MASKS[length - 1]) == _USX_HCODES[i]:
                return i, at + length
        return 99, at

    def step(at: int, bound: int) -> tuple[int, int]:
        idx = 0
        while at < total and bit(at):
            idx += 1
            at += 1
            if idx == bound:
                return idx, at
        if at >= total:
            return 99, at
        return idx, at + 1

    def num(at: int, count: int) -> tuple[int, int]:
        if at + count > total:
            return -1, at
        value = 0
        for shift in range(count - 1, -1, -1):
            value |= bit(at) << shift
            at += 1
        return value, at

    def count(at: int) -> tuple[int, int]:
        idx, at = step(at, 4)
        if idx == 99 or at + _USX_COUNT_BITS[idx] - 1 >= total:
            return -1, at
        value, at = num(at, _USX_COUNT_BITS[idx])
        if value < 0:
            return -1, at
        return value + (_USX_COUNT_ADDER[idx - 1] if idx else 0), at

    def unicode(at: int) -> tuple[int, int]:
        idx, at = step(at, 5)
        if idx == 99:
            return 0x7FFFFF00 + 99, at
        if idx == 5:
            idx, at = step(at, 4)
            return 0x7FFFFF00 + idx, at
        sign = bit(at) if at < total else 0
        at += 1
        if at + _USX_UNI_BITS[idx] - 1 >= total:
            return 0x7FFFFF00 + 99, at
        value, at = num(at, _USX_UNI_BITS[idx])
        if value < 0:
            return 0x7FFFFF00 + 99, at
        value += _USX_UNI_ADDER[idx]
        return (-value if sign else value), at

    out = bytearray()

    def put(ch: int) -> bool:
        if len(out) >= limit:
            return False
        out.append(ch & 0xFF)
        return True

    def put_utf8(code: int) -> bool:
        if code < 1 << 11:
            seq = (0xC0 + (code >> 6), 0x80 + (code & 0x3F))
        elif code < 1 << 16:
            seq = (0xE0 + (code >> 12), 0x80 + ((code >> 6) & 0x3F), 0x80 + (code & 0x3F))
        else:
            seq = (
                0xF0 + (code >> 18),
                0x80 + ((code >> 12) & 0x3F),
                0x80 + ((code >> 6) & 0x3F),
                0x80 + (code & 0x3F),
            )
        return all(put(c) for c in seq)

    def hex_char(nibble: int, lower: bool) -> int:
        if 0 <= nibble <= 9:
            return ord("0") + nibble
        return (ord("a") if lower else ord("A")) + nibble - 10

    def repeat(at: int) -> tuple[int, int]:
        length, at = count(at)
        if length < 0:
            return -1, at
        length += 5
        dist, at = count(at)
        if dist < 0:
            return -1, at
        dist += 4
        if len(out) - dist < 0 or len(out) >= limit:
            return -1, at
        for _ in range(length):
            if not put(out[-dist]):
                return -1, at
        return len(out), at

    bit_no = 1
    dstate = h = 0
    is_all_upper = 0
    prev_uni = 0
    while bit_no < total:
        orig = bit_no
        if dstate == 4 or h == 4:
            if dstate != 4:
                h = dstate
            delta, bit_no = unicode(bit_no)
            if (delta >> 8) == 0x7FFFFF:
                spl = delta & 0xFF
                if spl == 99:
                    break
                if spl == 0:
                    if not put(32):
                        return None
                    continue
                if spl == 1:
                    h, bit_no = hcode(bit_no)
                    if h == 99:
                        bit_no = total
                        continue
                    if h in (4, 0):
                        dstate = h
                        continue
                    if h == 3:
                        res, bit_no = repeat(bit_no)
                        if res < 0:
                            break
                        h = dstate
                        continue
                elif spl == 2:
                    if not put(ord(",")):
                        return None
                    continue
                elif spl == 3:
                    if not put(ord(".")):
                        return None
                    continue
                elif spl == 4:
                    if not put(10):
                        return None
                    continue
            else:
                prev_uni += delta
                if not put_utf8(prev_uni):
                    return None
            if dstate == 4 and h == 4:
                continue
        else:
            h = dstate
        is_upper = is_all_upper
        v, bit_no = vcode(bit_no)
        if v == 99 or h == 99:
            bit_no = orig
            break
        c = 0
        if v == 0 and h != 1:
            if bit_no >= total:
                break
            if h != 2 or dstate != 4:
                h, bit_no = hcode(bit_no)
                if h == 99 or bit_no >= total:
                    bit_no = orig
                    break
            if h == 0:
                if dstate == 0:
                    if is_all_upper:
                        is_upper = is_all_upper = 0
                        continue
                    v, bit_no = vcode(bit_no)
                    if v == 99:
                        bit_no = orig
                        break
                    if v == 0:
                        h, bit_no = hcode(bit_no)
                        if h == 99:
                            bit_no = orig
                            break
                        if h == 0:
                            is_all_upper = 1
                            continue
                    is_upper = 1
                else:
                    dstate = 0
                    continue
            elif h == 3:
                res, bit_no = repeat(bit_no)
                if res < 0:
                    break
                continue
            elif h == 4:
                continue
            else:
                if h != 2 or dstate != 4:
                    v, bit_no = vcode(bit_no)
                if v == 99:
                    bit_no = orig
                    break
                if h == 2 and v == 0:
                    idx, bit_no = step(bit_no, 5)
                    if idx == 99:
                        break
                    if idx == 0:
                        idx, bit_no = step(bit_no, 4)
                        if idx >= 5:
                            break
                        rem, bit_no = count(bit_no)
                        if rem < 0 or idx >= len(_USX_TEMPLATES):
                            break
                        tpl = _USX_TEMPLATES[idx]
                        if rem > len(tpl):
                            break
                        rem = len(tpl) - rem
                        eof = False
                        for ch in tpl[:rem]:
                            if ch in "frtFo":
                                nib_len = (
                                    4
                                    if ch in "fF"
                                    else (3 if ch == "r" else (2 if ch == "t" else 1))
                                )
                                raw, bit_no = num(bit_no, nib_len)
                                if raw < 0:
                                    eof = True
                                    break
                                if not put(hex_char(raw, ch == "f")):
                                    return None
                            elif not put(ord(ch)):
                                return None
                        if eof:
                            break
                    elif idx == 5:
                        bin_count, bit_no = count(bit_no)
                        if bin_count is None or bin_count <= 0:
                            break
                        for _ in range(bin_count):
                            raw, bit_no = num(bit_no, 8)
                            if raw < 0:
                                break
                            if not put(raw):
                                return None
                        if raw < 0:
                            break
                    else:
                        if idx in (2, 4):
                            nibble_count = 32
                        else:
                            nibble_count, bit_no = count(bit_no)
                            if nibble_count is None or nibble_count <= 0:
                                break
                        raw = 0
                        for _ in range(nibble_count):
                            raw, bit_no = num(bit_no, 4)
                            if raw < 0:
                                break
                            if not put(hex_char(raw, idx < 3)):
                                return None
                            if (
                                idx in (2, 4)
                                and nibble_count in (25, 21, 17, 13)
                                and not put(ord("-"))
                            ):
                                return None
                        if raw < 0:
                            break
                    if dstate == 4:
                        h = 4
                    continue
        if is_upper and v == 1:
            h = dstate = 4
            continue
        if h < 3 and v < 28:
            c = _USX_SETS[h][v]
        if ord("a") <= c <= ord("z"):
            dstate = 0
            if is_upper:
                c -= 32
        else:
            if ord("0") <= c <= ord("9"):
                dstate = 2
            elif c == 0:
                if v == 8:
                    if not (put(13) and put(10)):
                        return None
                elif h == 2 and v == 26:
                    cnt, bit_no = count(bit_no)
                    if cnt < 0:
                        break
                    cnt += 4
                    if not out:
                        return None
                    for _ in range(cnt):
                        if not put(out[-1]):
                            return None
                elif h == 1 and v > 24:
                    seq = _USX_FREQ[v - 25]
                    if len(out) + len(seq) > limit:
                        return None
                    out.extend(seq.encode("ascii"))
                elif h == 2 and 22 < v < 26:
                    seq = _USX_FREQ[v - 20]
                    if len(out) + len(seq) > limit:
                        return None
                    out.extend(seq.encode("ascii"))
                else:
                    break
                if dstate == 4:
                    h = 4
                continue
        if dstate == 4:
            h = 4
        if not put(c):
            return None
    return bytes(out)


# Cayenne Low Power Payload (CayenneLPP) decoder for Meshtastic port 77.
_CAYENNE_TYPES = {
    0: ("digital_input", 1, "", "bool"),
    1: ("digital_output", 1, "", "bool"),
    2: ("analog_input", 2, "V", 0.01),
    3: ("analog_output", 2, "V", 0.01),
    100: ("generic_sensor", 4, "", 1),
    101: ("luminosity", 2, "lx", 1),
    102: ("presence", 1, "", "bool"),
    103: ("temperature", 2, "C", 0.1),
    104: ("relative_humidity", 1, "%", 0.5),
    113: ("accelerometer", 6, "G", 0.001),
    115: ("barometric_pressure", 2, "hPa", 0.1),
    116: ("voltage", 2, "V", 0.01),
    117: ("current", 2, "A", 0.001),
    118: ("frequency", 4, "Hz", 1),
    120: ("percentage", 1, "%", 1),
    121: ("altitude", 2, "m", 1),
    125: ("concentration", 2, "ppm", 1),
    128: ("power", 2, "W", 1),
    130: ("distance", 4, "m", 0.001),
    131: ("energy", 4, "kWh", 0.001),
    132: ("direction", 2, "deg", 1),
    133: ("unixtime", 4, "s", 1),
    134: ("gyrometer", 6, "deg/s", 0.01),
    135: ("colour", 3, "", 1),
    136: ("gps", 9, "", None),
    142: ("switch", 1, "", "bool"),
}


def _cayenne_lpp(payload: bytes) -> dict | None:
    """Decode CayenneLPP measurements and GPS fix from a verified port 77 payload."""
    pos = 0
    measurements: list[dict[str, object]] = []
    fix: dict[str, object] = {}
    while pos < len(payload):
        if pos + 2 > len(payload):
            return None
        channel, kind = payload[pos], payload[pos + 1]
        pos += 2
        spec = _CAYENNE_TYPES.get(kind)
        if spec is None:
            return None
        name, size, unit, scale = spec
        if pos + size > len(payload):
            return None
        raw = payload[pos : pos + size]
        pos += size
        prefix = f"{name}_{channel}"
        mult = float(scale) if isinstance(scale, (int, float)) else 1.0
        if kind in (0, 1, 102, 142):
            value = raw[0]
            measurements.append({"name": prefix, "value": value, "unit": ""})
        elif kind == 2 or kind == 3:
            value = int.from_bytes(raw, "big", signed=True) * mult
            measurements.append({"name": prefix, "value": round(value, 2), "unit": unit})
        elif kind in (100, 118, 133):
            measurements.append({"name": prefix, "value": int.from_bytes(raw, "big"), "unit": unit})
        elif kind in (101, 115, 116, 117, 121, 125, 128, 130, 131, 132):
            signed = kind == 121
            value = int.from_bytes(raw, "big", signed=signed) * mult
            measurements.append({"name": prefix, "value": round(value, 4), "unit": unit})
        elif kind == 103:
            value = int.from_bytes(raw, "big", signed=True) * mult
            measurements.append({"name": prefix, "value": round(value, 1), "unit": unit})
        elif kind == 104:
            measurements.append({"name": prefix, "value": raw[0] * 0.5, "unit": unit})
        elif kind == 120:
            measurements.append({"name": prefix, "value": raw[0], "unit": unit})
        elif kind in (113, 134):
            vals = [int.from_bytes(raw[i : i + 2], "big", signed=True) * mult for i in (0, 2, 4)]
            for axis, val in zip("xyz", vals, strict=True):
                measurements.append(
                    {"name": f"{name}_{axis}_{channel}", "value": round(val, 3), "unit": unit}
                )
        elif kind == 135:
            measurements.append({"name": prefix, "value": f"#{raw.hex()}", "unit": ""})
        elif kind == 136:
            lat = int.from_bytes(raw[0:3], "big", signed=True) / 10000
            lon = int.from_bytes(raw[3:6], "big", signed=True) / 10000
            alt = int.from_bytes(raw[6:9], "big", signed=True) / 100
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return None
            if lat or lon:
                fix.setdefault("position_format", "meshtastic")
                fix.setdefault("latitude", round(lat, 4))
                fix.setdefault("longitude", round(lon, 4))
            fix.setdefault("altitude_m", round(alt, 2))
    out: dict[str, object] = {}
    if measurements:
        out["measurements"] = measurements
    out.update(fix)
    return out or None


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
    5: "ROUTING_APP",
    7: "TEXT_MESSAGE_COMPRESSED_APP",
    8: "WAYPOINT_APP",
    10: "DETECTION_SENSOR_APP",
    34: "PAXCOUNTER_APP",
    65: "STORE_FORWARD_APP",
    66: "RANGE_TEST_APP",
    67: "TELEMETRY_APP",
    70: "TRACEROUTE_APP",
    71: "NEIGHBORINFO_APP",
    73: "MAP_REPORT_APP",
    77: "CAYENNE_APP",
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


def _telemetry_float_specs(
    sub: dict[int, Any],
    specs: tuple[tuple[int, str, str, tuple[float, float]], ...],
    measurements: list[dict[str, object]],
) -> bool:
    for num, name, unit, bounds in specs:
        if num not in sub:
            continue
        raw_items = sub[num] if isinstance(sub[num], list) else [sub[num]]
        for index, raw in enumerate(raw_items):
            val = _pb_float32(raw)
            if val is None:
                return False
            if bounds[0] <= val <= bounds[1]:
                entry_name = name if index == 0 else f"{name}_{index + 1}"
                measurements.append({"name": entry_name, "value": round(val, 4), "unit": unit})
    return True


def _telemetry_uint_specs(
    sub: dict[int, Any],
    specs: tuple[tuple[int, str, str, int], ...],
    measurements: list[dict[str, object]],
) -> bool:
    for num, name, unit, upper in specs:
        if num not in sub:
            continue
        val = _pb_uint32(sub[num])
        if val is None:
            return False
        if val <= upper:
            measurements.append({"name": name, "value": val, "unit": unit})
    return True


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
        if not _telemetry_float_specs(
            sub,
            (
                (2, "voltage", "V", (0.0, 100.0)),
                (3, "channel_utilization", "%", (0.0, 100.0)),
                (4, "air_util_tx", "%", (0.0, 100.0)),
            ),
            measurements,
        ):
            return None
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
            (8, "distance", "mm", (0.0, 1e6)),
            (9, "lux", "lx", (0.0, 1e6)),
            (10, "white_lux", "lx", (0.0, 1e6)),
            (11, "ir_lux", "lx", (0.0, 1e6)),
            (12, "uv_lux", "lx", (0.0, 1e6)),
            (14, "wind_speed", "m/s", (0.0, 200.0)),
            (15, "weight", "kg", (0.0, 1e5)),
            (16, "wind_gust", "m/s", (0.0, 200.0)),
            (17, "wind_lull", "m/s", (0.0, 200.0)),
            (18, "radiation", "uR/h", (0.0, 1e6)),
            (19, "rainfall_1h", "mm", (0.0, 1e4)),
            (20, "rainfall_24h", "mm", (0.0, 1e4)),
            (22, "soil_temperature", "C", (-100.0, 150.0)),
            (23, "one_wire_temperature", "C", (-100.0, 150.0)),
            *((24 + i, f"adc_voltage_ch{i}", "V", (0.0, 1000.0)) for i in range(8)),
            *((32 + i, f"one_wire_temperature_ch{i}", "C", (-100.0, 150.0)) for i in range(8)),
            (41, "lightning_distance_km", "km", (0.0, 1000.0)),
        )
        env_uint_specs = (
            (7, "iaq", "index", 500),
            (13, "wind_direction", "deg", 360),
            (21, "soil_moisture", "%", 100),
            (40, "lightning_strike_count_1h", "count", 0xFFFFFFFF),
        )
        if not _telemetry_float_specs(sub, env_float_specs, measurements):
            return None
        if not _telemetry_uint_specs(sub, env_uint_specs, measurements):
            return None
        checked_nums = {num for num, *_ in env_float_specs} | {num for num, *_ in env_uint_specs}
        if not measurements and sub.keys() <= checked_nums:
            return None
    elif variant == 4:
        sub = _pb_parse(raw, _AIR_QUALITY_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "air_quality_metrics"
        aq_uint_specs = (
            (1, "pm10_standard", "ug/m3", 0xFFFFFFFF),
            (2, "pm25_standard", "ug/m3", 0xFFFFFFFF),
            (3, "pm100_standard", "ug/m3", 0xFFFFFFFF),
            (4, "pm10_environmental", "ug/m3", 0xFFFFFFFF),
            (5, "pm25_environmental", "ug/m3", 0xFFFFFFFF),
            (6, "pm100_environmental", "ug/m3", 0xFFFFFFFF),
            (7, "particles_03um", "#/0.1L", 0xFFFFFFFF),
            (8, "particles_05um", "#/0.1L", 0xFFFFFFFF),
            (9, "particles_10um", "#/0.1L", 0xFFFFFFFF),
            (10, "particles_25um", "#/0.1L", 0xFFFFFFFF),
            (11, "particles_50um", "#/0.1L", 0xFFFFFFFF),
            (12, "particles_100um", "#/0.1L", 0xFFFFFFFF),
            (13, "co2", "ppm", 0xFFFFFFFF),
            (19, "pm40_standard", "ug/m3", 0xFFFFFFFF),
            (20, "particles_40um", "#/0.1L", 0xFFFFFFFF),
            (26, "pm_status_flags", "", 0xFFFFFFFF),
        )
        aq_float_specs = (
            (14, "co2_temperature", "C", (-100.0, 150.0)),
            (15, "co2_humidity", "%", (0.0, 100.0)),
            (16, "form_formaldehyde", "ppb", (0.0, 1e6)),
            (17, "form_humidity", "%", (0.0, 100.0)),
            (18, "form_temperature", "C", (-100.0, 150.0)),
            (21, "pm_temperature", "C", (-100.0, 150.0)),
            (22, "pm_humidity", "%", (0.0, 100.0)),
            (23, "pm_voc_idx", "index", (0.0, 1000.0)),
            (24, "pm_nox_idx", "index", (0.0, 1000.0)),
            (25, "particles_tps", "#/0.1L", (0.0, 1e9)),
        )
        if not _telemetry_uint_specs(sub, aq_uint_specs, measurements):
            return None
        if not _telemetry_float_specs(sub, aq_float_specs, measurements):
            return None
        if not measurements:
            return None
    elif variant == 5:
        sub = _pb_parse(raw, _POWER_METRICS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "power_metrics"
        specs = tuple(
            (
                num,
                f"ch{(num + 1) // 2}_{'voltage' if num % 2 else 'current'}",
                "V" if num % 2 else "mA",
                (0.0, 1000.0) if num % 2 else (-1e5, 1e5),
            )
            for num in range(1, 17)
        )
        if not _telemetry_float_specs(sub, specs, measurements) or not measurements:
            return None
    elif variant == 6:
        sub = _pb_parse(raw, _LOCAL_STATS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "local_stats"
        if not _telemetry_float_specs(
            sub,
            (
                (2, "channel_utilization", "%", (0.0, 100.0)),
                (3, "air_util_tx", "%", (0.0, 100.0)),
            ),
            measurements,
        ):
            return None
        local_uint_specs = (
            (1, "uptime_seconds", "s", 0xFFFFFFFF),
            (4, "num_packets_tx", "packets", 0xFFFFFFFF),
            (5, "num_packets_rx", "packets", 0xFFFFFFFF),
            (6, "num_packets_rx_bad", "packets", 0xFFFFFFFF),
            (7, "num_online_nodes", "nodes", 0xFFFFFFFF),
            (8, "num_total_nodes", "nodes", 0xFFFFFFFF),
            (9, "num_rx_dupe", "packets", 0xFFFFFFFF),
            (10, "num_tx_relay", "packets", 0xFFFFFFFF),
            (11, "num_tx_relay_canceled", "packets", 0xFFFFFFFF),
            (12, "heap_total_bytes", "bytes", 0xFFFFFFFF),
            (13, "heap_free_bytes", "bytes", 0xFFFFFFFF),
            (14, "num_tx_dropped", "packets", 0xFFFFFFFF),
        )
        if not _telemetry_uint_specs(sub, local_uint_specs, measurements):
            return None
        if 15 in sub:
            noise = _pb_int32(sub[15])
            if noise is None:
                return None
            measurements.append({"name": "noise_floor", "value": noise, "unit": "dBm"})
        if not measurements:
            return None
    elif variant == 7:
        sub = _pb_parse(raw, _HEALTH_METRICS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "health_metrics"
        if not _telemetry_uint_specs(
            sub,
            (
                (1, "heart_bpm", "bpm", 0xFFFFFFFF),
                (2, "spO2", "%", 0xFFFFFFFF),
            ),
            measurements,
        ):
            return None
        if not _telemetry_float_specs(
            sub, ((3, "temperature", "C", (-100.0, 150.0)),), measurements
        ):
            return None
        if not measurements:
            return None
    elif variant == 8:
        sub = _pb_parse(raw, _HOST_METRICS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "host_metrics"
        host_specs = (
            (1, "uptime_seconds", "s", 0xFFFFFFFF),
            (2, "freemem_bytes", "bytes", 1 << 64),
            (3, "diskfree1_bytes", "bytes", 1 << 64),
            (4, "diskfree2_bytes", "bytes", 1 << 64),
            (5, "diskfree3_bytes", "bytes", 1 << 64),
            (6, "load1", "", 0xFFFFFFFF),
            (7, "load5", "", 0xFFFFFFFF),
            (8, "load15", "", 0xFFFFFFFF),
        )
        for num, name, unit, upper in host_specs:
            if num not in sub:
                continue
            val = int(sub[num])
            if not 0 <= val < upper:
                return None
            measurements.append({"name": name, "value": val, "unit": unit})
        if 9 in sub:
            text = _clean_utf8(sub[9], allow_empty=True)
            if text is None:
                return None
            if text:
                out["user_string"] = text
        if not measurements and "user_string" not in out:
            return None
    elif variant == 9:
        sub = _pb_parse(raw, _TRAFFIC_STATS_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "traffic_management_stats"
        traffic_specs = (
            (1, "packets_inspected", "packets", 0xFFFFFFFF),
            (2, "position_dedup_drops", "packets", 0xFFFFFFFF),
            (3, "nodeinfo_cache_hits", "packets", 0xFFFFFFFF),
            (4, "rate_limit_drops", "packets", 0xFFFFFFFF),
            (5, "unknown_packet_drops", "packets", 0xFFFFFFFF),
            (6, "hop_exhausted_packets", "packets", 0xFFFFFFFF),
            (7, "router_hops_preserved", "hops", 0xFFFFFFFF),
        )
        if not _telemetry_uint_specs(sub, traffic_specs, measurements) or not measurements:
            return None
    elif variant == 11:
        sub = _pb_parse(raw, _SOIL_WATER_SCHEMA)
        if not sub:
            return None
        out["telemetry_variant"] = "soil_water_metrics"
        soil_specs = (
            (1, "soil_ph", "pH", (0.0, 14.0)),
            (2, "ph", "pH", (0.0, 14.0)),
            (3, "electrical_conductivity", "mS/cm", (0.0, 1e6)),
            (4, "salinity", "mg/L", (0.0, 1e6)),
            (5, "nitrogen", "mg/kg", (0.0, 1e6)),
            (6, "phosphorus", "mg/kg", (0.0, 1e6)),
            (7, "potassium", "mg/kg", (0.0, 1e6)),
            (8, "dissolved_oxygen", "mg/L", (0.0, 1e6)),
            (9, "orp", "mV", (-1e6, 1e6)),
            (10, "chemical_oxygen_demand", "mg/L", (0.0, 1e6)),
            (11, "turbidity", "NTU", (0.0, 1e6)),
            (12, "nitrate", "ppm", (0.0, 1e6)),
            (13, "ammonium", "ppm", (0.0, 1e6)),
            (14, "biochemical_oxygen_demand", "mg/L", (0.0, 1e6)),
            (15, "solar_irradiance", "W/m2", (0.0, 1e6)),
        )
        if not _telemetry_float_specs(sub, soil_specs, measurements) or not measurements:
            return None
    else:
        return None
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


_ROUTING_SCHEMA = {1: 2, 2: 2, 3: 0, 4: 2}
_WAYPOINT_SCHEMA = {
    1: 0,
    2: 5,
    3: 5,
    4: 0,
    5: 0,
    6: 2,
    7: 2,
    8: 5,
    9: 0,
    10: 2,
    11: 0,
    12: 0,
    13: 0,
    14: 0,
    15: 0,
}
_BOUNDING_BOX_SCHEMA = {1: 5, 2: 5, 3: 5, 4: 5}
_PAXCOUNT_SCHEMA = {1: 0, 2: 0, 3: 0}
_NEIGHBORINFO_SCHEMA = {1: 0, 2: 0, 3: 0, 4: 2}
_NEIGHBOR_SCHEMA = {1: 0, 2: 5, 3: 5, 4: 0}
_MAP_REPORT_SCHEMA = {
    1: 2,
    2: 2,
    3: 0,
    4: 0,
    5: 2,
    6: 0,
    7: 0,
    8: 0,
    9: 5,
    10: 5,
    11: 0,
    12: 0,
    13: 0,
    14: 0,
}
_ROUTING_ERRORS = {
    0: "NONE",
    1: "NO_ROUTE",
    2: "GOT_NAK",
    3: "TIMEOUT",
    4: "NO_INTERFACE",
    5: "MAX_RETRANSMIT",
    6: "NO_CHANNEL",
    7: "TOO_LARGE",
    8: "NO_RESPONSE",
    9: "DUTY_CYCLE_LIMIT",
    32: "BAD_REQUEST",
    33: "NOT_AUTHORIZED",
    34: "PKI_FAILED",
    35: "PKI_UNKNOWN_PUBKEY",
    36: "ADMIN_BAD_SESSION_KEY",
    37: "ADMIN_PUBLIC_KEY_UNAUTHORIZED",
    38: "RATE_LIMIT_EXCEEDED",
    39: "PKI_SEND_FAIL_PUBLIC_KEY",
}


def _pb_route_discovery(data: bytes) -> dict[str, list[int]] | None:
    fields: dict[str, list[int]] = {
        "route": [],
        "snr_towards": [],
        "route_back": [],
        "snr_back": [],
    }
    names = {1: "route", 2: "snr_towards", 3: "route_back", 4: "snr_back"}
    pos = 0
    end = len(data)
    while pos < end:
        read = _pb_varint(data, pos)
        if read is None:
            return None
        tag, pos = read
        num, wire = tag >> 3, tag & 7
        if num == 0:
            return None
        if num not in names:
            pos = _pb_skip(data, pos, wire)
            if pos is None:
                return None
            continue
        target = fields[names[num]]
        if num in (1, 3):
            if wire == 5:
                if pos + 4 > end:
                    return None
                target.append(int.from_bytes(data[pos : pos + 4], "little"))
                pos += 4
            elif wire == 2:
                read_len = _pb_varint(data, pos)
                if read_len is None:
                    return None
                length, pos = read_len
                if pos + length > end or length % 4:
                    return None
                for off in range(pos, pos + length, 4):
                    target.append(int.from_bytes(data[off : off + 4], "little"))
                pos += length
            else:
                return None
        else:
            if wire == 0:
                read_val = _pb_varint(data, pos)
                if read_val is None:
                    return None
                raw, pos = read_val
                val = _pb_int32(raw)
                if val is None:
                    return None
                target.append(val)
            elif wire == 2:
                read_len = _pb_varint(data, pos)
                if read_len is None:
                    return None
                length, pos = read_len
                stop = pos + length
                if stop > end:
                    return None
                while pos < stop:
                    read_val = _pb_varint(data, pos)
                    if read_val is None:
                        return None
                    raw, pos = read_val
                    val = _pb_int32(raw)
                    if val is None:
                        return None
                    target.append(val)
                if pos != stop:
                    return None
            else:
                return None
    return fields


def _meshtastic_routing(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _ROUTING_SCHEMA)
    if not pb:
        return None
    out: dict[str, object] = {}
    for num, key in ((1, "route_request"), (2, "route_reply")):
        if num in pb:
            parsed = _pb_route_discovery(pb[num])
            if parsed is None:
                return None
            out[key] = parsed
    if 3 in pb:
        error = _pb_uint32(pb[3])
        if error is None:
            return None
        out["error_reason"] = error
        out["error_name"] = _ROUTING_ERRORS.get(error, f"UNKNOWN_{error}")
    if 4 in pb:
        out["ack_proof"] = pb[4].hex()
    return out or None


def _meshtastic_waypoint(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _WAYPOINT_SCHEMA)
    if not pb:
        return None
    out: dict[str, object] = {}
    if 1 in pb:
        val = _pb_uint32(pb[1])
        if val is None:
            return None
        out["waypoint_id"] = val
        out["id"] = val
    if 2 in pb or 3 in pb:
        if 2 not in pb or 3 not in pb:
            return None
        lat_i = int.from_bytes(pb[2], "little", signed=True)
        lon_i = int.from_bytes(pb[3], "little", signed=True)
        lat, lon = lat_i / 1e7, lon_i / 1e7
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        if lat_i != 0 or lon_i != 0:
            out.update(
                position_format="meshtastic", latitude=round(lat, 7), longitude=round(lon, 7)
            )
    for num, key in (
        (4, "expire"),
        (5, "locked_to"),
        (9, "geofence_radius"),
        (15, "inside_position_precision"),
    ):
        if num in pb:
            val = _pb_uint32(pb[num])
            if val is None:
                return None
            out[key] = val
    for num, key in ((6, "name"), (7, "description")):
        if num in pb:
            text = _clean_utf8(pb[num], allow_empty=True)
            if text is None:
                return None
            if text:
                out[key] = text
    if 8 in pb:
        out["icon"] = int.from_bytes(pb[8], "little")
    if 10 in pb:
        box = _pb_parse(pb[10], _BOUNDING_BOX_SCHEMA)
        if box is None:
            return None
        out["bounding_box"] = {
            key: int.from_bytes(box[num], "little", signed=True)
            for num, key in (
                (1, "longitude_west_i"),
                (2, "latitude_south_i"),
                (3, "longitude_east_i"),
                (4, "latitude_north_i"),
            )
            if num in box
        }
    for num, key in (
        (11, "notify_on_enter"),
        (12, "notify_on_exit"),
        (13, "notify_favorites_only"),
        (14, "local_only"),
    ):
        if num in pb:
            val = _pb_bool(pb[num])
            if val is None:
                return None
            out[key] = val
    return out or None


def _meshtastic_paxcount(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _PAXCOUNT_SCHEMA)
    if not pb:
        return None
    out: dict[str, object] = {}
    for num, key in ((1, "wifi"), (2, "ble"), (3, "uptime")):
        if num in pb:
            val = _pb_uint32(pb[num])
            if val is None:
                return None
            out[key] = val
    return out or None


def _meshtastic_traceroute(payload: bytes) -> dict | None:
    parsed = _pb_route_discovery(payload)
    if parsed is None or not any(parsed.values()):
        return None
    return parsed


def _meshtastic_neighborinfo(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _NEIGHBORINFO_SCHEMA, repeated=frozenset({4}))
    if not pb:
        return None
    out: dict[str, object] = {}
    for num, key in (
        (1, "node_id"),
        (2, "last_sent_by_id"),
        (3, "node_broadcast_interval_secs"),
    ):
        if num in pb:
            val = _pb_uint32(pb[num])
            if val is None:
                return None
            out[key] = val
    if 4 in pb:
        neighbors = []
        for raw in pb[4]:
            sub = _pb_parse(raw, _NEIGHBOR_SCHEMA)
            if not sub:
                return None
            entry: dict[str, object] = {}
            if 1 in sub:
                val = _pb_uint32(sub[1])
                if val is None:
                    return None
                entry["node_id"] = val
            if 2 in sub:
                val = _pb_float32(sub[2])
                if val is None:
                    return None
                entry["snr"] = round(val, 4)
            if 3 in sub:
                entry["last_rx_time"] = int.from_bytes(sub[3], "little")
            if 4 in sub:
                val = _pb_uint32(sub[4])
                if val is None:
                    return None
                entry["node_broadcast_interval_secs"] = val
            neighbors.append(entry)
        out["neighbors"] = neighbors
    return out or None


def _meshtastic_map_report(payload: bytes) -> dict | None:
    pb = _pb_parse(payload, _MAP_REPORT_SCHEMA)
    if not pb:
        return None
    out: dict[str, object] = {}
    for num, key in ((1, "long_name"), (2, "short_name"), (5, "firmware_version")):
        if num in pb:
            text = _clean_utf8(pb[num], allow_empty=True)
            if text is None:
                return None
            if text:
                out[key] = text
    for num, key in (
        (3, "role"),
        (4, "hw_model"),
        (6, "region"),
        (7, "modem_preset"),
        (12, "position_precision"),
        (13, "num_online_local_nodes"),
    ):
        if num in pb:
            val = _pb_uint32(pb[num])
            if val is None:
                return None
            out[key] = val
    for num, key in ((8, "has_default_channel"), (14, "has_opted_report_location")):
        if num in pb:
            val = _pb_bool(pb[num])
            if val is None:
                return None
            out[key] = val
    if 9 in pb or 10 in pb:
        if 9 not in pb or 10 not in pb:
            return None
        lat_i = int.from_bytes(pb[9], "little", signed=True)
        lon_i = int.from_bytes(pb[10], "little", signed=True)
        lat, lon = lat_i / 1e7, lon_i / 1e7
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        if lat_i != 0 or lon_i != 0:
            out.update(
                position_format="meshtastic", latitude=round(lat, 7), longitude=round(lon, 7)
            )
    if 11 in pb:
        alt = _pb_int32(pb[11])
        if alt is None or not (-10_000 <= alt <= 100_000):
            return None
        out["altitude_m"] = alt
    return out or None


def _meshtastic_app_payload(portnum: int, payload: bytes) -> dict | None:
    if portnum == 1:
        text = _clean_utf8(payload)
        return None if text is None else {"text": text}
    if portnum == 3:
        return _meshtastic_position(payload)
    if portnum == 4:
        return _meshtastic_nodeinfo(payload)
    if portnum == 5:
        return _meshtastic_routing(payload)
    if portnum == 7:
        if not payload:
            return None
        # Unishox2 output always starts with its magic bit set; accept plain
        # UTF-8 too when a sender did not compress the payload.
        raw = _unishox2_decompress(payload) if payload[0] & 0x80 else payload
        if raw is None:
            return None
        text = _clean_utf8(raw)
        return None if text is None else {"text": text}
    if portnum == 8:
        return _meshtastic_waypoint(payload)
    if portnum == 10:
        text = _clean_utf8(payload)
        return None if text is None else {"text": text}
    if portnum == 34:
        return _meshtastic_paxcount(payload)
    if portnum == 65:
        return _meshtastic_store_forward(payload)
    if portnum == 66:
        text = _clean_utf8(payload)
        return None if text is None else {"text": text}
    if portnum == 67:
        return _meshtastic_telemetry(payload)
    if portnum == 70:
        return _meshtastic_traceroute(payload)
    if portnum == 71:
        return _meshtastic_neighborinfo(payload)
    if portnum == 73:
        return _meshtastic_map_report(payload)
    if portnum == 77:
        return _cayenne_lpp(payload)
    return None


def _meshtastic_default_app(
    data: bytes, source: int, packet_id: int, channel_hash: int
) -> dict | None:
    candidates = _MESHTASTIC_CHANNEL_CANDIDATES.get(channel_hash)
    if not candidates or len(data) <= 16:
        return None
    nonce12 = packet_id.to_bytes(4, "little") + bytes(4) + source.to_bytes(4, "little")
    for channel, key in candidates:
        plain = data[16:] if key is None else _aes128_ctr(key, nonce12, data[16:])
        outer = _pb_parse(plain, _DATA_SCHEMA)
        if not outer or 1 not in outer or 2 not in outer:
            continue
        portnum = outer[1]
        port_name = _MESHTASTIC_PORTS.get(portnum)
        if port_name is None:
            continue
        payload = outer[2]
        if not isinstance(payload, bytes) or not payload:
            continue
        if 3 in outer and _pb_bool(outer[3]) is None:
            continue
        if 9 in outer and _pb_uint32(outer[9]) is None:
            continue
        app = _meshtastic_app_payload(portnum, payload)
        if app is None:
            continue
        app["channel"] = channel
        app["port"] = port_name
        app["portnum"] = int(portnum)
        app["frame_hex"] = data.hex()
        app["key_source"] = "default"
        if 3 in outer:
            app["want_response"] = bool(outer[3])
        for num, field in ((6, "request_id"), (7, "reply_id"), (8, "emoji")):
            if num in outer:
                app[field] = int.from_bytes(outer[num], "little")
        return app
    return None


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
_MESHCORE_NODE_TYPES = {0: "none", 1: "chat", 2: "repeater", 3: "room", 4: "sensor"}
# Public and common hashtag group channels (key = SHA256("#name")[:16]).
_MESHCORE_HASHTAG_NAMES = (
    "#test",
    "#general",
    "#random",
    "#meshcore",
    "#mesh",
    "#public",
    "#chat",
    "#lora",
    "#lorawan",
    "#radio",
    "#ham",
    "#emergency",
    "#community",
    "#local",
    "#news",
    "#info",
    "#help",
    "#tech",
    "#uk",
    "#eu",
    "#us",
    "#usa",
    "#europe",
    "#main",
    "#ops",
    "#dev",
    "#support",
    "#announcements",
    "#testing",
    "#demo",
    "#default",
    "#global",
    "#world",
    "#meshcore-public",
    "#meshcore-general",
    "#meshcore-test",
    "#sdr",
    "#scan",
    "#weather",
    "#traffic",
    "#events",
    "#club",
    "#group",
    "#team",
    "#friends",
    "#family",
    "#home",
    "#work",
    "#school",
    "#city",
    "#region",
    "#country",
    "#earth",
    "#space",
    "#satellite",
    "#balloon",
    "#drone",
    "#robot",
    "#iot",
    "#sensor",
    "#sensors",
    "#alert",
    "#alerts",
    "#fire",
    "#police",
    "#medical",
    "#transport",
    "#aviation",
    "#marine",
    "#rail",
    "#road",
    "#camping",
    "#hiking",
    "#prepper",
    "#preppers",
    "#survival",
    "#outdoors",
    "#bike",
    "#biking",
    "#cycling",
    "#race",
    "#racing",
    "#motorsport",
    "#airsoft",
    "#paintball",
    "#gaming",
    "#music",
    "#food",
    "#coffee",
    "#beer",
    "#fun",
    "#jokes",
    "#memes",
    "#links",
    "#files",
    "#bots",
    "#bot",
    "#api",
    "#code",
    "#coding",
    "#python",
    "#linux",
    "#windows",
    "#mac",
    "#android",
    "#ios",
    "#security",
    "#crypto",
    "#privacy",
    "#anonymity",
    "#freedom",
    "#politics",
    "#religion",
    "#philosophy",
    "#science",
    "#education",
    "#university",
    "#students",
    "#teachers",
    "#parents",
    "#kids",
    "#youth",
    "#scouts",
    "#church",
    "#charity",
    "#volunteers",
    "#volunteer",
    "#health",
    "#fitness",
    "#running",
    "#walking",
    "#dog",
    "#dogs",
    "#cat",
    "#cats",
    "#pets",
    "#garden",
    "#gardening",
    "#diy",
    "#homeassistant",
    "#automation",
    "#energy",
    "#solar",
    "#battery",
    "#ev",
    "#electric",
    "#water",
    "#air",
    "#climate",
    "#environment",
    "#nature",
    "#wildlife",
    "#fishing",
    "#hunting",
    "#farming",
    "#agriculture",
    "#market",
    "#trading",
    "#finance",
    "#business",
    "#jobs",
    "#hiring",
    "#freelance",
    "#startup",
    "#marketing",
    "#design",
    "#art",
    "#photography",
    "#video",
    "#audio",
    "#film",
    "#books",
    "#reading",
    "#writing",
    "#language",
    "#english",
    "#french",
    "#german",
    "#spanish",
    "#italian",
    "#portuguese",
    "#dutch",
    "#polish",
    "#czech",
    "#slovak",
    "#hungarian",
    "#romanian",
    "#bulgarian",
    "#greek",
    "#turkish",
    "#russian",
    "#ukrainian",
    "#arabic",
    "#hebrew",
    "#hindi",
    "#chinese",
    "#japanese",
    "#korean",
    "#vietnamese",
    "#thai",
    "#indonesian",
    "#malay",
    "#tagalog",
    "#swahili",
    "#afrikaans",
    "#nordic",
    "#scandinavia",
    "#finland",
    "#sweden",
    "#norway",
    "#denmark",
    "#iceland",
    "#ireland",
    "#scotland",
    "#wales",
    "#england",
    "#britain",
    "#australia",
    "#canada",
    "#mexico",
    "#brazil",
    "#argentina",
    "#chile",
    "#peru",
    "#colombia",
    "#venezuela",
    "#africa",
    "#asia",
    "#india",
    "#china",
    "#japan",
    "#korea",
    "#taiwan",
    "#singapore",
    "#malaysia",
    "#thailand",
    "#vietnam",
    "#philippines",
    "#newzealand",
    "#pacific",
    "#atlantic",
    "#america",
    "#asia",
    "#hashtag",
    "#example",
    "#hello",
    "#channel",
    "#test1",
    "#test2",
    "#meshcore-eu",
    "#meshcore-uk",
    "#meshcore-us",
    "#meshcore-usa",
    "#meshcore-au",
)
_MESHCORE_HASHTAG_NAMES = tuple(
    dict.fromkeys(
        name
        for base in _MESHCORE_HASHTAG_NAMES
        for name in (base, base[:2] + base[2:3].upper() + base[3:], base.upper())
    )
)
_MESHCORE_CHANNELS: dict[int, list[tuple[str, bytes]]] = {}
for _mc_name in _MESHCORE_HASHTAG_NAMES:
    _mc_key = hashlib.sha256(_mc_name.encode("utf-8")).digest()[:16]
    _mc_hash = hashlib.sha256(_mc_key).digest()[0]
    _MESHCORE_CHANNELS.setdefault(_mc_hash, []).append((_mc_name, _mc_key))
_MESHCORE_CHANNELS.setdefault(_MESHCORE_PUBLIC_HASH, []).insert(0, ("Public", _MESHCORE_PUBLIC_KEY))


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
        out["advert_flags"] = flags
        out["flags"] = flags
        out["node_type_id"] = node_type
        out["node_type"] = _MESHCORE_NODE_TYPES[node_type]
        out["advert_type"] = out["node_type"]
        out["has_location"] = bool(flags & 0x10)
        out["has_feature1"] = bool(flags & 0x20)
        out["has_feature2"] = bool(flags & 0x40)
        out["has_name"] = bool(flags & 0x80)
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
            feature1 = int.from_bytes(appdata[pos : pos + 2], "little")
            out["feature1"] = feature1
            out["feat1"] = feature1
            out["extra1"] = feature1
            pos += 2
        if flags & 0x40:
            if pos + 2 > len(appdata):
                return None
            feature2 = int.from_bytes(appdata[pos : pos + 2], "little")
            out["feature2"] = feature2
            out["feat2"] = feature2
            out["extra2"] = feature2
            pos += 2
        if flags & 0x80:
            name = _clean_utf8(appdata[pos:])
            if name is None:
                return None
            out["node_name"] = name
        elif pos != len(appdata):
            return None
    return out


def _meshcore_group_plain(payload: bytes, key: bytes, *, min_len: int = 19) -> bytes | None:
    if len(payload) < min_len:
        return None
    if payload[0] != hashlib.sha256(key).digest()[0]:
        return None
    mac = payload[1:3]
    ciphertext = payload[3:]
    if not ciphertext or len(ciphertext) % 16:
        return None
    # Firmware passes a 32-byte secret buffer (zero-padded for 16-byte keys);
    # older captures and test vectors used the raw 16-byte key. Accept both
    # published-key MACs before decrypting.
    for hmac_key in (key, key + bytes(32 - len(key))):
        expected = hmac.new(hmac_key, ciphertext, hashlib.sha256).digest()[:2]
        if hmac.compare_digest(mac, expected):
            return _aes128_ecb_decrypt(key, ciphertext)
    return None


def _meshcore_group_text(payload: bytes, channel: str, key: bytes) -> dict | None:
    plain = _meshcore_group_plain(payload, key)
    if plain is None:
        return None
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
    return {"channel": channel, "timestamp": timestamp, "text": text}


def _meshcore_group_data(payload: bytes, channel: str, key: bytes) -> dict | None:
    plain = _meshcore_group_plain(payload, key)
    if plain is None or len(plain) < 3:
        return None
    data_type = int.from_bytes(plain[:2], "little")
    data_len = plain[2]
    if data_len > len(plain) - 3:
        return None
    blob = plain[3 : 3 + data_len]
    padding = plain[3 + data_len :]
    if any(padding):
        return None
    return {
        "channel": channel,
        "data_type": data_type,
        "data_len": data_len,
        "data_hex": blob.hex(),
    }


def _meshcore_public_text(payload: bytes) -> dict | None:
    return _meshcore_group_text(payload, "Public", _MESHCORE_PUBLIC_KEY)


def _meshcore_trace(payload: bytes, path: bytes) -> dict | None:
    if len(payload) < 9:
        return None
    tag = int.from_bytes(payload[:4], "little")
    auth_code = int.from_bytes(payload[4:8], "little")
    flags = payload[8]
    hash_size = 1 << (flags & 3)
    out: dict[str, object] = {
        "trace_tag": tag,
        "tag": tag,
        "auth_code": auth_code,
        "trace_flags": flags,
        "flags": flags,
        "trace_path_hash_size": hash_size,
        "trace_hash_size": hash_size,
        "trace_path_hex": payload[9:].hex(),
        "trace_path": payload[9:].hex(),
    }
    if path:
        out["trace_snrs"] = [
            round(int.from_bytes(bytes([byte]), "little", signed=True) / 4, 2) for byte in path
        ]
    return out


def _meshcore_control(payload: bytes) -> dict | None:
    if not payload:
        return None
    flags = payload[0]
    subtype = flags & 0xF0
    out: dict[str, object] = {
        "flags": flags,
        "control_flags": flags,
        "control_subtype": subtype,
        "subtype": subtype,
    }
    if subtype == 0x80:
        out["control_type"] = "NODE_DISCOVER_REQ"
        if len(payload) < 6:
            return out
        out["prefix_only"] = bool(flags & 1)
        out["type_filter"] = payload[1]
        out["tag"] = int.from_bytes(payload[2:6], "little")
        if len(payload) >= 10:
            out["since"] = int.from_bytes(payload[6:10], "little")
    elif subtype == 0x90:
        out["control_type"] = "NODE_DISCOVER_RESP"
        if len(payload) < 6:
            return out
        node_type = flags & 0x0F
        out["node_type_id"] = node_type
        out["node_type"] = _MESHCORE_NODE_TYPES.get(node_type, str(node_type))
        out["snr_db"] = round(int.from_bytes(payload[1:2], "little", signed=True) / 4, 2)
        out["snr"] = out["snr_db"]
        out["tag"] = int.from_bytes(payload[2:6], "little")
        if len(payload) > 6:
            key_bytes = payload[6:]
            out["public_key"] = key_bytes.hex()
            out["pubkey"] = key_bytes.hex()
            if len(key_bytes) < 32:
                out["public_key_prefix"] = key_bytes.hex()
                out["pubkey_prefix"] = key_bytes.hex()
    else:
        out["control_type"] = f"0x{subtype:02x}"
    return out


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
    elif payload_type in ("grp_txt", "grp_data") and version == 1:
        item["channel_hash"] = payload[0]
        for channel, key in _MESHCORE_CHANNELS.get(payload[0], ()):
            if payload_type == "grp_txt":
                decoded = _meshcore_group_text(payload, channel, key)
            else:
                decoded = _meshcore_group_data(payload, channel, key)
            if decoded is not None:
                item.update(decoded)
                item["frame_hex"] = data.hex()
                item["key_source"] = "default"
                break
    elif payload_type == "trace":
        item["frame_hex"] = data.hex()
        if parsed := _meshcore_trace(payload, path):
            item.update(parsed)
    elif payload_type == "control":
        item["frame_hex"] = data.hex()
        if parsed := _meshcore_control(payload):
            item.update(parsed)
    elif payload_type == "ack":
        item["frame_hex"] = data.hex()
        if len(payload) >= 4:
            checksum = int.from_bytes(payload[:4], "little")
            item["ack_checksum"] = checksum
            item["checksum"] = checksum
            item["ack_crc"] = checksum
    elif payload_type == "path":
        item["frame_hex"] = data.hex()
        if len(payload) >= 4:
            item["destination_hash"] = f"{payload[0]:02x}"
            item["source_hash"] = f"{payload[1]:02x}"
            item["cipher_mac"] = payload[2:4].hex()
    elif payload_type == "multipart":
        item["frame_hex"] = data.hex()
        if payload:
            mp_type = payload[0] & 0x0F
            item["multipart_remaining"] = payload[0] >> 4
            item["multipart_type"] = _MESHCORE_TYPES.get(mp_type, f"0x{mp_type:x}")
            item["multipart_type_id"] = mp_type
            if mp_type == 3 and len(payload) >= 5:
                checksum = int.from_bytes(payload[1:5], "little")
                item["ack_checksum"] = checksum
                item["checksum"] = checksum
                item["ack_crc"] = checksum
    elif payload_type == "raw_custom":
        item["frame_hex"] = data.hex()
        item["custom_hex"] = payload.hex()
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
        for key in ("altitude_m", "speed_kmh", "course_deg", "speed_knots", "course"):
            if key in report:
                item[key] = report[key]
    return item


def _superlink_header(data: bytes) -> dict:
    """Parse the clear SuperLink 0xE0 header and six-byte address on SF5 frames."""
    address = data[2:8].hex()
    header = {
        "mctrl": data[0],
        "dctrl": data[1],
        "address": address,
        "seq_hi": data[8],
        "seq_lo": data[9],
    }
    return {
        "network": "superlink",
        **header,
        "source": address,
        "mac": address,
        "mac_address": address,
        "sequence": (data[8] << 8) | data[9],
        "sequence_hi": data[8],
        "sequence_lo": data[9],
        "header": header,
        "parties": [{"scheme": "mac", "value": address, "role": "sender"}],
        "frame_hex": data.hex(),
    }


def public(data, sync, *, profile=None, factor=None):
    """Parse open headers, published default public channels and checked clear LoRa frames."""
    if sync in (None, 0x12) and data.startswith(b"<\xff\x01") and (item := _aprs(data)):
        return item
    if (
        data.startswith(b"\xe0")
        and len(data) >= 10
        and (
            factor == 5
            or (
                factor is None
                and sync not in (lora.MESHTASTIC_SYNC, lora.LORAWAN_SYNC)
                and profile != "meshcore"
            )
        )
    ):
        return _superlink_header(data)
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
        return lorawan.public(data, mac_version="1.0.4")
    if profile == "meshcore":
        return _meshcore(data)
    if sync != lora.MESHTASTIC_SYNC:
        return {"frame_hex": data.hex()}
    return {}
