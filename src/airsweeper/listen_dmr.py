"""Checked DMR data. ETSI TS 102 361-1 clauses 8, 9 and annex B, parts 2 to 4.

ETSI TS 102 361-1 V2.6.1 clauses 9.3.2 and 6 define the Reverse Channel indication.
Sync and the slot code locate a burst. Neither validates its content.
"""

import binascii
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cache, lru_cache, partial

import numpy as np
from scipy import signal

from airsweeper import dmr_keyring
from airsweeper import listen_dmr_data as applications
from airsweeper.detectors import fourfsk as radio

NAME = "dmr-data"
VERSION = 17
RATE = 48_000
SPS = 10  # 4800 symbols/s
DATA_LOOKAHEAD = 8.25  # At most 127 blocks, each up to 64 ms from the last, plus the burst tail.
REPEAT_SECONDS = 15  # A sender's own retries follow within a few seconds.
IDLE_SECONDS = 1.0  # Shorter idling is only the edge of a call or a packet.
IDLE_GAP = 0.5  # Idle bursts come every 30 ms. Weak ones fail, and control bursts replace some.
DATA_EDGE = 0.06  # One slot cycle, enough for the full burst and CACH at a cut.
_PACKET_BLOCKS = (7, 8, 10)
SYNCS = {
    "base station voice": 0x755FD7DF75F7,
    "base station data": 0xDFF57D75DF5D,
    "mobile voice": 0x7F7D5DD57DFD,
    "mobile data": 0xD5D7F77FD757,
    "direct slot 1 voice": 0x5D577F7757FF,
    "direct slot 1 data": 0xF7FDD5DDFD55,
    "direct slot 2 voice": 0x7DFFD5F55D5F,
    "direct slot 2 data": 0xD7557F5FF7F5,
}


def _symbols(word):
    return np.array(
        [{0: 1, 1: 3, 2: -1, 3: -3}[word >> (46 - 2 * i) & 3] for i in range(24)], np.float64
    )


@cache
def _receive_filter():
    # Noise outside the signal breaks the phase steps of a weak one before any later filter helps.
    return signal.firwin(201, 5000, fs=RATE).astype(np.float32)


@cache
def _symbol_filter():
    # Part 1, clause 10.2.2: the receiver holds the other half of the Nyquist filter.
    return radio._taps(replace(radio.DMR, sps=SPS))


@lru_cache(maxsize=4)
def _rate_filter(scale):
    # Match resample_poly's default filter for the reduced ratio. Short
    # guard reads on either side of a cut use the same taps as the main read.
    taps = signal.firwin(20 * scale + 1, 1 / scale, window=("kaiser", 5.0)).astype("f4")
    taps.flags.writeable = False
    return taps


def resample_iq(iq, up, down):
    """Apply a reduced voice-rate ratio to I and Q with identical real taps."""
    x = np.ascontiguousarray(iq, dtype=np.complex64)
    if up == down:
        return x
    columns = x.view(np.float32).reshape(-1, 2)
    y = signal.resample_poly(columns, up, down, axis=0, window=_rate_filter(max(up, down)))
    return y.view(np.complex64).ravel()


def _discriminator(iq, fs):
    x = np.asarray(iq, np.complex64)
    if fs != RATE:
        r = Fraction(RATE / fs).limit_denominator(5000)
        x = resample_iq(x, r.numerator, r.denominator)
    x = signal.oaconvolve(x, _receive_filter(), mode="same")
    fm = np.angle(x[1:] * np.conj(x[:-1])) * (RATE / (2 * np.pi))
    return signal.oaconvolve(fm, _symbol_filter(), mode="same")


@cache
def _sync_templates():
    symbols = np.array([_symbols(v) for v in SYNCS.values()], dtype="f4")
    centred = symbols - symbols.mean(1, keepdims=True)
    denom = np.linalg.norm(centred, axis=1)
    unit = centred / denom[:, None]
    # Each data sync is the negative of the preceding voice sync.
    return symbols, centred, denom, unit.T, unit[::2].copy()


def _hits(fm):
    """Screen centred correlations at half-symbol fractions before fine timing."""
    if len(fm) < 240:
        return []
    # Convert each screening sample once, not once per overlapping sync word.
    coarse = fm[::2].astype("f4", copy=False)
    w = np.lib.stride_tricks.sliding_window_view(coarse, 116)[:, ::5]
    fine = np.lib.stride_tricks.sliding_window_view(fm, 231)[:, ::10]
    symbols, centred, denom, unit, voice = _sync_templates()

    def candidates():
        # Screen both polarities together, with adjacent samples contiguous
        # for each tap. Recheck possible hits in the original reduction order.
        for base in range(0, len(w), 16384):
            block = w[base : base + 16384]
            taps = block.T.copy()
            taps -= taps.mean(axis=0)
            norm = np.sqrt(np.einsum("ij,ij->j", taps, taps))
            # The FM samples are bounded by 24 kHz. Allow a full Hz for
            # float32 rounding over 24 taps. This pass can only reject.
            possible = np.flatnonzero((np.abs(voice @ taps) > 0.83 * norm - 1).any(axis=0))
            if not possible.size:
                continue
            x = block[possible]
            x -= x.mean(1, keepdims=True)
            norm = np.sqrt(np.maximum(np.einsum("ij,ij->i", x, x), 1e-4))
            idx, kind = np.nonzero(x @ unit > 0.83 * norm[:, None])
            yield from zip(possible[idx] + base, kind, strict=True)

    found = []
    last = {}
    for at, k in candidates():
        if at * 2 - last.get(k, -999) < 20:
            continue
        p = symbols[k]
        start = max(0, at * 2 - 1)
        m = fine[start : start + 11]
        means = m.mean(1)
        dev = m - means[:, None]
        dot = dev @ centred[k]
        scores = dot / np.maximum(np.linalg.norm(dev, axis=1) * denom[k], 1e-5)
        best = scores.argmax()
        gain = dot[best] / denom[k] ** 2
        if scores[best] < 0.85 or not 450 < gain < 850:
            continue
        j = int(start + best)
        last[k] = j
        off = float(means[best] - gain * p.mean())
        sliced = np.clip(np.rint(((m[best] - off) / gain + 3) / 2) * 2 - 3, -3, 3)
        found.append((j, list(SYNCS)[k], int((sliced != p).sum()), off, float(gain)))
    return sorted(found)


def _embedded(dibits):
    """Require B through E in order, four matching EMB codes and valid LC.

    ETSI TS 102 361-1 V2.6.1 clauses 9.3.2 and 6: PI set with LCSS 0
    in F signals the Reverse Channel, not privacy on the preceding link.
    An exact PI fragment is only an indication until another superframe
    corroborates it. A complete checked LC takes precedence over that bit.
    """
    parts: list[radio.Ints] = []
    colour = None
    corrected = False
    indication = None
    for step, lcss in enumerate((1, 3, 3, 2, 0), 1):
        middle = dibits(288 * step, 24)
        if len(middle) != 24:
            break
        bits = np.unpackbits(middle[:, None], axis=1)[:, -2:].ravel()
        word, distance = radio.residue_16_7().nearest(int(radio.number(np.r_[bits[:8], bits[40:]])))
        if not distance and word & 4 and word & 3 == lcss:
            if step == 5:  # Single-fragment Reverse Channel. Keep the B to E link.
                continue
            indication = word >> 3, None, step
        # QR(16,7,6) uniquely corrects two bits. A zero PI bit alone says
        # nothing about voice privacy. Require the full checked service options.
        if step == 5 or distance > 2 or word & 7 != lcss or colour not in (None, word >> 3):
            # Keep looking for privacy even after a damaged fragment.
            continue
        colour = word >> 3
        corrected |= distance > 0
        parts.append(bits[8:40])
    if len(parts) == 4:
        lc = radio._embedded_control(parts)
        if (
            lc is not None
            and not lc[0] & 192
            and (not lc[1] or tuple(lc[:2]) in _VENDOR_LINKS)
            and (not corrected or radio._is_private(lc) is not None)
        ):
            return colour, bytes(lc.astype(np.uint8)), 0
    return indication


def _corroborated_embedded(rows):
    """Keep one indication per run of matching superframes on one slot and colour.

    Corroboration uses the owning A-sync time, which repeats every 0.36 s
    superframe, while the returned row keeps the EMB fragment time for call
    assignment. The row also carries every fragment time in its run so calls
    sharing that run keep their own local evidence.
    """
    groups = defaultdict(list)
    for row in rows:
        at, fields = row[0], row[1]
        owner = row[2] if len(row) > 2 else at
        if fields.get("slot") in (1, 2) and fields.get("colour") is not None:
            groups[fields["slot"], fields["colour"]].append((owner, at, fields))
    output = []
    for group in groups.values():
        group.sort(key=lambda item: (item[0], item[1]))
        start = None
        for i in range(1, len(group) + 1):
            linked = i < len(group) and 0.30 <= group[i][0] - group[i - 1][0] <= 0.75
            if linked:
                if start is None:
                    start = i - 1
            elif start is not None:
                # A time gap ends one run. Keep every fragment time in the run
                # so call assignment can still scope evidence to each call.
                members = group[start:i]
                _, at, fields = members[0]
                if len(members) > 1:
                    fields = {**fields, "_run": tuple(item[1] for item in members)}
                output.append((at, fields))
                start = None
    return sorted(output, key=lambda row: row[0])


def _alias(frames):
    first = frames[0]
    encoding = first[2] >> 6
    length = first[2] >> 1 & 31
    data = first[3:] + b"".join(part[2:] for part in frames[1:])
    unit = (7, 8, 8, 16)[encoding]
    if not length or length * unit > len(data) * 8 + (encoding == 0):
        return None
    if not encoding:
        return bytes(list(_bits(first[2:3] + data, [7] + [7] * length))[1:]).decode("ascii")
    try:
        return data[: length * (unit // 8)].decode(
            ("ascii", "latin1", "utf-8", "utf-16-be")[encoding]
        )
    except UnicodeError:
        return None


_VENDOR_LINKS = {(4, 16), (9, 104), (0, 0x68)}
# Motorola's own group and unit calls, (0, 16) and (3, 16), keep the standard layout.
_LINKS = {(0, 0), (3, 0), (48, 0), (0, 16), (3, 16), *_VENDOR_LINKS}


def _link(t, key, raw, calls, aliases):
    """Associate only consecutive superframes from this slot and colour."""
    op = raw[0]
    if (op, raw[1]) == (9, 104):
        return {
            "type": "channel grant",
            "variant": "Hytera XPT",
            "channel": raw[2] >> 4,
            "free_repeater": raw[3] >> 4,
            "handshake": raw[3] & 15,
            "source": int.from_bytes(raw[7:]),
            "destination": int.from_bytes(raw[4:6]),
        }
    if (op, raw[1]) == (48, 0):
        # TS 102 361-1 clause 7.1.1 and 9.3: the end of a data transmission names its radios.
        return {
            "type": "data terminator",
            "destination": int.from_bytes(raw[2:5]),
            "source": int.from_bytes(raw[5:8]),
            "group": bool(raw[8] & 128),
            "response": bool(raw[8] & 64),
            "full": bool(raw[8] & 32),
            "resync": bool(raw[8] & 8),
            "sequence": raw[8] & 7,
        }
    wide_area = (op, raw[1]) == (4, 16)
    if op in (0, 3) or wide_area:
        aliases.pop(key, None)
        details = {
            "source": int.from_bytes(raw[6:]),
            "destination": int.from_bytes(raw[3:6]),
            "group": op == 0,
            "service_options": raw[2],
            "protected": bool(raw[2] & 64),
        }
        if wide_area:
            details.update(
                variant="Linked Capacity Plus",
                group=True,
                rest_slot=raw[6] & 31,
                source=int.from_bytes(raw[7:]),
                destination=raw[5],
            )
        calls[key] = (t, details)
        return {"type": "voice link header", **details}
    last, details = calls.get(key, (-10, {}))
    if t - last > 0.37:
        return None
    calls[key] = (t, details)
    if op == 8 and raw[2] < 16:
        lon = int.from_bytes(raw[2:6]) & 0x1FFFFFF
        return {
            **details,
            "protected": False,
            "type": "embedded GPS",
            "position_format": "dmr-gps",
            "error_code": raw[2] >> 1,
            "longitude": ((lon ^ 0x1000000) - 0x1000000) * 360 / 2**25,
            "latitude": int.from_bytes(raw[6:], signed=True) * 180 / 2**24,
        }
    if op not in (4, 5, 6, 7):
        return None
    previous, frames = aliases.pop(key, (t, []))
    if op == 4:
        frames = []
    elif len(frames) != op - 4 or abs(t - previous - 0.36) > 0.004:
        return None
    frames.append(raw)
    if (text := _alias(frames)) is None:
        aliases[key] = t, frames
        return None
    return {
        **details,
        "protected": False,
        "type": "talker alias",
        "text": text,
        "alias_format": frames[0][2] >> 6,
        "alias_length": frames[0][2] >> 1 & 31,
        "blocks_hex": [frame.hex() for frame in frames],
    }


def _other_link(raw):
    """A checked full link control that no published layout here explains."""
    known = {"type": "link control", "opcode": raw[0] & 63, "feature_set": raw[1]}
    return {**known, "undecoded": "link control format"}


def _system(code):
    """Fourteen transmitted MODEL, NET and SITE bits, TS 102 361-4 table 6.5."""
    model = code >> 12
    width = (3, 5, 8, 10)[model]
    return {
        "model": ("tiny", "small", "large", "huge")[model],
        "network": (code & 4095) >> width,
        "site": code & ((1 << width) - 1),
    }


def _short_fields(value):
    """TS 102 361-4 tables 7.33 and 7.34 and published vendor short link formats."""
    op = value >> 24
    data = {"type": "short link control", "short_opcode": op}
    if op in (2, 3):
        data.update(
            variant="Tier III", **_system(value >> 10 & 16383), common_slot_counter=value & 511
        )
        if op == 2:
            data.update(service="control channel", registration_required=bool(value & 512))
        else:
            data.update(service="payload channel", composite_control=bool(value & 512))
    elif op in (9, 10):
        data.update(
            variant="Connect Plus",
            service="control channel" if op == 10 else "traffic channel",
            network=value >> 12 & 4095,
            site=value >> 4 & 255,
        )
    elif op == 15 and value >> 16 & 255 == 16:
        data.update(
            variant="Capacity Plus",
            service="rest channel",
            rest_slot=value >> 8 & 31,
            site=value >> 3 & 31,
        )
    elif op == 8 and value >> 16 & 255 in (0, 104):
        data.update(
            variant="Hytera XPT",
            service="repeater status",
            free_repeater=value >> 12 & 15,
            priority_repeater=value >> 8 & 15,
            priority_hash=value & 255,
        )
    else:
        return None
    return data


def _short_word(dibits, first_slot):
    """Check four consecutive CACH fragments. Zero is a valid Null Message."""
    parts = []
    for k, expected in enumerate((1, 3, 3, 2)):
        piece = dibits(k * 144 - 66, 12)
        if len(piece) != 12:
            return None
        bits = np.unpackbits(piece[:, None], axis=1)[:, -2:].ravel()
        a, b, c, d, p, q, r = map(int, bits[[0, 4, 8, 12, 14, 18, 22]])
        if (
            b != (first_slot ^ (k & 1))
            or 2 * c + d != expected
            or (p, q, r) != (a ^ b ^ c, b ^ c ^ d, a ^ b ^ d)
        ):
            return None
        parts.append(bits[[1, 2, 3, 5, 6, 7, 9, 10, 11, 13, 15, 16, 17, 19, 20, 21, 23]])
    # TS 102 361-1 BPTC(68,36), table B.13 and clause B.3.7.
    matrix = np.concatenate(parts).reshape(17, 4).T
    if np.bitwise_xor.reduce(matrix, axis=0).any():
        return None
    checks = np.array([27, 31, 29, 28, 14, 7, 17, 26, 13, 20, 10, 5], dtype=np.uint8)
    info = matrix[:3, :12]
    if np.any(np.bitwise_xor.reduce(info * checks, axis=1) != radio.number(matrix[:3, 12:])):
        return None
    word = int(radio.number(info.ravel()))
    remainder = word
    for shift in range(27, -1, -1):
        if remainder & (256 << shift):
            remainder ^= 0x107 << shift
    return None if remainder else word


def _short_link(dibits, first_slot):
    word = _short_word(dibits, first_slot)
    if word is None:
        return None
    fields = _short_fields(word >> 8)
    if fields is not None:
        fields.update(
            frame_hex=(word << 4).to_bytes(5).hex(), layout="28 short LC bits, CRC-8, four pad bits"
        )
    return fields


_CLEAR_RETRY = (1, 2, 3, 6)  # Voice header, terminator, CSBK and data header


def _decide(levels, threshold):
    return (levels < 0).astype("u1") * 2 + (abs(levels) > threshold)


def _slot_code(symbols):
    code = 0
    for v in symbols:
        code = code * 4 + int(v)
    word, distance = radio.golay_20_8().nearest(code)
    # Allow repair only where the payload must pass its own CRC or RS check.
    if distance <= _REPAIR.get(word & 15, 0):
        return word, distance
    return None


def _nominal_clear(levels, expected=None, measured=None):
    """One nominal decision at the same timing and centre, for clear signalling only."""
    slot_levels, payload = levels
    slot = _slot_code(_decide(slot_levels, 2 * 648))
    if slot is None or (expected is not None and slot[0] != expected):
        return None
    kind = slot[0] & 15
    if kind not in _CLEAR_RETRY:
        return None
    bits = _decide(payload, 2 * 648)
    if measured is not None and np.array_equal(bits, measured):
        return None
    rows = _header_rows(bits, kind)
    if rows is None or rows[:3].any():
        return None
    if kind in (1, 2):
        control = radio._header_control(rows[3:])
        if control is None or control[0] not in (0, 3) or radio._is_private(control) is not False:
            return None
        return slot, bits, control
    raw = np.packbits(rows[3:]).tobytes()
    if not _crc_passes(raw[:10], raw, kind) or _fields(raw, kind).get("protected"):
        return None
    return slot, bits, raw


def announcement_candidates(iq, rate):
    """Analyse one channel for corroborated unverified data announcements at 48 kHz."""
    from .listen_announcement import PublicBurst, partials

    if rate <= 0:
        raise ValueError("expected positive sample rate")
    return partials(
        [
            PublicBurst(
                j,
                0,
                a.get("slot"),
                a["colour"],
                a["slot_type"],
                a["slot_check"],
                a["sync_errors"],
                d,
            )
            for j, a, d in _bursts(iq, rate, announcements_only=True)
        ]
    )


def _bursts(x, fs, voice_sync=None, *, announcements_only=False):
    if len(x) < 0.030 * fs:
        return
    fm = _discriminator(x, fs)
    hits = _hits(fm)
    # Use exact sample positions for the two halves of slot type around data sync.
    times = np.array([v[0] for v in hits])
    for j, name, errors, offset, gain in hits:
        if errors:
            d = abs(times - j)
            if errors > 3 or not np.any(
                (d > 720) & (d < 48000) & (abs(d - np.rint(d / 1440) * 1440) < 48)
            ):
                continue
        attrs = {"kind": "voice" if "voice" in name else "data", "sync_errors": errors}
        if announcements_only and attrs["kind"] != "data":
            continue
        if "slot" in name:
            attrs["slot"] = int(name.split()[2])

        # BS CACH TACT. Accept only an exact Hamming(7,4) word.
        def dibits(i, n, j=j, offset=offset, threshold=2 * gain):
            # Halfway between the inner and outer levels measured from this burst's sync.
            a = fm[j + i * 10 : j + (i + n) * 10 : 10] - offset
            return _decide(a, threshold)

        short = None
        if name.startswith("base") and j >= 660:
            bits = np.unpackbits(dibits(-66, 12)[:, None], axis=1)[:, -2:].ravel()
            a, b, c, d, p, q, r = map(int, bits[[0, 4, 8, 12, 14, 18, 22]])
            if (p, q, r) == (a ^ b ^ c, b ^ c ^ d, a ^ b ^ d):
                attrs["slot"] = 1 + b
                if not announcements_only and (c, d) == (0, 1):
                    short = _short_link(dibits, b)
                    if short is None:
                        # One noisy sync sets the threshold for all four fragments.
                        # Retry only Short LC at nominal TS 102 361-1 deviation,
                        # retaining the measured centre and all four fragment checks.
                        short = _short_link(partial(dibits, threshold=2 * 648), b)
        if (
            voice_sync is not None
            and attrs["kind"] == "voice"
            and ("slot" in attrs or name == "mobile voice")
        ):
            voice_sync(j, attrs.get("slot"))
        if attrs["kind"] == "voice" and (embedded := _embedded(dibits)):
            attrs.update(colour=embedded[0], slot_type=None)
            if embedded[2]:
                attrs["privacy_step"] = embedded[2]
            yield j, attrs, embedded[1]
        if attrs["kind"] == "data" and j >= 50 and j + 290 < len(fm):
            slot_levels = fm[j + _SLOT_TYPE * SPS] - offset
            slot = _slot_code(_decide(slot_levels, 2 * gain))
            if announcements_only and (slot is None or (slot[0] & 15) not in (3, 6)):
                continue
            if slot:
                attrs["colour"] = slot[0] >> 4  # Keep the original colour for Short LC.
            if j >= 540 and j + 780 < len(fm):
                payload = fm[j + _PAYLOAD * SPS] - offset
                if slot is not None:
                    bits = _decide(payload, 2 * gain)
                    if (slot[0] & 15) in _CLEAR_RETRY:
                        # Keep the original symbols until all measured checks have run.
                        attrs["_levels"] = slot_levels, payload
                elif retry := _nominal_clear((slot_levels, payload)):
                    # A new slot must already have a complete, clear check.
                    slot, bits, _ = retry
                if slot is not None:
                    word, distance = slot
                    check = "corrected" if distance else "pass"
                    yield (
                        j,
                        {**attrs, "colour": word >> 4, "slot_check": check, "slot_type": word & 15},
                        bits,
                    )
        if short is not None:
            yield j, {"kind": "CACH", "slot_type": -1, "colour": attrs.get("colour")}, short


# Clause 7.3 and table D.2 of part 1: what a base station sends when it has nothing to say.
IDLE = bytes.fromhex("ff83df1732094ed1e7cd8a91")


def _idle(dibits):
    """Whether a burst holds the fixed idle message, once its product code has passed."""
    info = radio.block_decode(np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel())
    return info is not None and np.packbits(info).tobytes() == IDLE


_MASKS = {0: 0x6969, 3: 0xA5A5, 4: 0xAAAA, 6: 0xCCCC, 11: 0x3333}
_REPAIR = {0: 3, 1: 3, 2: 3, 3: 2, 4: 2, 6: 2, 11: 2}  # wrong slot code bits by slot type
# Shared with detectors/fourfsk.py; here the owner's keyring can also supply a site word.
_ACCESS_WORD = radio.DMR_ACCESS_WORD
_RESTRICTED = list(radio.DMR_RESTRICTED)
_RESTRICTED_KINDS = (0, 3, 6)  # privacy header, CSBK and data header
_access_data = radio.dmr_access_data
_restricted_control = radio.dmr_restricted_control


def _crc_passes(data, raw, kind):
    return radio.dmr_crc_passes(data, raw, _MASKS[kind])


def _header_rows(dibits, kind):
    """The rows of a voice header or terminator, with the terminator's mask taken off."""
    rows = radio.block_rows(np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel())
    if rows is not None and kind == 2:
        rows[75:] ^= np.tile(np.unpackbits(np.array([15], dtype="u1")), 3)
    return rows


def _reads(dibits):
    """The direct and the corrected read of a block, as rows."""
    air = np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel()
    v = air[np.arange(196) * 181 % 196]
    direct = np.r_[v[1:12], v[16:136].reshape(8, 15)[:, :11].ravel()]
    return [rows for rows in (direct, radio.block_rows(air)) if rows is not None]


def _zero_error(dibits):
    """The 12-byte block of a zero-error BPTC block carrying the RAS mark, else None."""
    air = np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel()
    return radio.dmr_zero_error_restricted(air)


def _checked(dibits, kind, word=None):
    """Keep the systematic read even if parity symbols were damaged."""
    reads = []
    for rows in _reads(dibits):
        raw = np.packbits(rows[3:]).tobytes()
        if _crc_passes(raw[:10], raw, kind):
            return raw
        reads.append((rows[:3].tolist(), raw))
    # Only after the standard check failed on both reads.
    for access in (_ACCESS_WORD, word):
        for mark, raw in reads:
            marked = access and mark == _RESTRICTED and kind in _RESTRICTED_KINDS
            if marked and _crc_passes(_access_data(raw[:10], access), raw, kind):
                return raw
    return None


# A wrong word passes a 16-bit check once in 65,536 blocks. Three different messages, and a tenth
# of the blocks that the default did not explain, keep a long recording from adding up to a match.
_MESSAGES, _SHARE = 3, 10


def _bind(entries, chunks):
    """Which of the owner's entries each colour code on this channel uses."""
    marked = Counter()
    passed = defaultdict(list)  # (colour, entry number): the message and the network it names
    networks = defaultdict(set)  # colour: from the short link control, which needs no word
    for bursts in chunks:
        for _, attrs, dibits in bursts:
            kind, colour = attrs["slot_type"], attrs["colour"]
            if kind == -1:
                if dibits.get("variant") == "Tier III":
                    networks[colour].add(dibits["network"])
            elif kind in (1, 2):
                rows = _header_rows(dibits, kind)
                if rows is None or rows[:3].tolist() != _RESTRICTED:
                    continue
                if radio._header_control(rows[3:]) is not None:
                    continue
                if _restricted_control(rows, _ACCESS_WORD) is not None:
                    continue
                marked[colour] += 1
                for number, entry in enumerate(entries):
                    control = _restricted_control(rows, entry.value)
                    if control is not None:
                        message = bytes(control.astype(np.uint8))
                        passed[colour, number].append((message, None))
            elif kind in _RESTRICTED_KINDS:
                if not any(rows[:3].tolist() == _RESTRICTED for rows in _reads(dibits)):
                    continue
                if _checked(dibits, kind) is not None:
                    continue
                marked[colour] += 1
                for number, entry in enumerate(entries):
                    if (raw := _checked(dibits, kind, entry.value)) is not None:
                        network = _fields(raw, kind).get("network")
                        passed[colour, number].append((raw[:10], network))
    bound = {}
    for (colour, number), found in sorted(
        passed.items(), key=lambda item: (-len(item[1]), item[0][1])
    ):
        entry = entries[number]
        if len({message for message, _ in found}) < _MESSAGES:
            continue
        if len(found) * _SHARE < marked[colour]:
            continue
        if entry.network is not None:
            named = {network for _, network in found if network is not None}
            named |= networks[colour] | networks[None]
            if named != {entry.network}:
                continue
        bound.setdefault(colour, entry)
    return bound


def _header(b):
    fmt = b[0] & 15
    if fmt == 15:
        info = {
            "type": "proprietary header",
            "sap": b[0] >> 4,
            "manufacturer": b[1],
            "packet_format": fmt,
        }
        if hidden := applications.privacy(b):
            info.update(hidden)
            if applications.weak_privacy(hidden):
                info.update(protected=False, encrypted=False)
            else:
                info.update(protected=True, encrypted=True)
        return info
    info = {
        "type": "packet header",
        "packet_format": fmt,
        "group": bool(b[0] & 128),
        "response": bool(b[0] & 64),
        "destination": int.from_bytes(b[2:5]),
        "source": int.from_bytes(b[5:8]),
        "sap": b[1] >> 4,
    }
    if fmt in (2, 3):
        info.update(
            blocks=b[8] & 127,
            full=bool(b[8] & 128),
            padding_bits=((b[0] & 16) | (b[1] & 15)) * 8,
            fragment=b[9] & 15,
        )
        if fmt == 3:
            info.update(resync=bool(b[9] & 128), sequence=b[9] >> 4 & 7)
    elif fmt == 1:
        info.update(
            type="response",
            blocks=b[8] & 127,
            response_class=b[9] >> 6,
            response_type=b[9] >> 3 & 7,
            status=b[9] & 7,
        )
    elif fmt in (13, 14):
        count = (b[0] & 48) | (b[1] & 15)
        info.update(blocks=count)
        if fmt == 14:
            info.update(source_port=b[8] >> 5, destination_port=b[8] >> 2 & 7)
            if not count:
                return dict(info, type="status or precoded", status=int.from_bytes(b[8:10]) & 1023)
        else:
            info.update(defined_format=b[8] >> 2)
        info.update(
            type="defined short data" if fmt == 13 else "raw short data",
            resync=bool(b[8] & 2),
            full=bool(b[8] & 1),
            padding_bits=b[9],
        )
    elif fmt == 0:
        info.update(
            type="UDT",
            udt_format=b[1] & 15,
            blocks=(b[8] & 3) + 1,
            padding_bits=(b[8] >> 3) * 4,
            supplementary=bool(b[9] & 128),
            protected=bool(b[9] & 64),
            opcode=b[9] & 63,
        )
    return info


def _vendor(raw, info):
    """Motorola CSBK layouts as documented by SDRTrunk and DSD-FME."""
    op = info["opcode"]
    if raw[1] == 6:
        service = {
            1: "neighbours",
            3: "voice grant",
            6: "data grant",
            12: "termination",
            17: "registration request",
            18: "registration response",
            24: "affiliation",
        }.get(op)
        if not service:
            return info
        info.update(variant="Connect Plus", service=service)
        first = int.from_bytes(raw[2:5])
        if op == 1:
            info.update(neighbours=[b & 63 for b in raw[2:7] if b & 63])
        elif op in (6, 12):
            info.update(destination=first)
        else:
            info.update(
                source=first, destination=int.from_bytes(raw[5:8]), group=op == 24, options=raw[9]
            )
        if op in (3, 6):
            grant = raw[8 if op == 3 else 5]
            info.update(channel=grant >> 4, grant_slot=1 + (grant >> 3 & 1))
            if op == 3:
                info.update(group={2: True, 3: False}.get(raw[9]))
    elif raw[1] == 16 and op in (31, 32, 59, 61, 62):
        info.update(variant="Capacity Plus")
        if op in (31, 32, 61):
            info.update(
                service={31: "call alert", 32: "call alert acknowledgement", 61: "preamble"}[op],
                destination=int.from_bytes(raw[4:7]),
                source=int.from_bytes(raw[7:10]),
                group=op == 61 and bool(raw[2] & 64),
            )
            if op == 61:
                info.update(blocks=raw[3], data_follows=bool(raw[2] & 128))
        else:
            info.update(segment=raw[2] >> 6, rest_slot=raw[2] & 31)
            if op == 59:
                info.update(
                    service="neighbours",
                    asynchronous=bool(raw[3] & 128),
                    neighbour_count=raw[3] & 7,
                    site=raw[3] >> 3 & 15,
                    neighbours=[
                        {"site": v >> 4, "rest_slot": v & 15}
                        for v in raw[4 : 4 + min(raw[3] & 7, 6)]
                        if v >> 4
                    ],
                )
                if info["neighbours"]:
                    info["linked_sites"] = True
            else:
                info.update(service="site status")
                if info["segment"] == 3:
                    info.update(_activity(raw[3:10]))
    return info


def _activity(data):
    active = []
    it = iter(data)
    try:
        for size in (1, 2):
            for bank in (0, 8):
                if size == 2 and not next(it):
                    continue
                mask = next(it)
                for i in range(8):
                    if mask & (128 >> i):
                        dest = next(it)
                        if size == 2:
                            dest = dest * 256 + next(it)
                        active.append(
                            {"logical_slot": bank + i + 1, "destination": dest, "group": size == 1}
                        )
    except StopIteration:
        return {"partial_activity": active}
    return {"activity": active}


def _fields(raw, kind):
    if kind == 0:
        # PI destination group occupies bits 56 to 79.
        info = {
            "type": "privacy header",
            "protected": True,
            "destination": int.from_bytes(raw[7:10]) or None,
            "group": True,
        }
        if hidden := applications.voice_privacy(raw):
            info.update(hidden)
            if applications.weak_privacy(hidden):
                info.update(protected=False, encrypted=False)
            else:
                info.update(protected=True, encrypted=True)
        return info
    if kind == 11:
        return _lip(raw[:10])
    if kind == 6:
        return _header(raw)
    op = raw[0] & 63
    info = {
        "type": "CSBK" if kind == 3 else "MBC header",
        "opcode": op,
        "feature_set": raw[1],
        "last": bool(raw[0] & 128),
        # LB and PF do not provide evidence of an unknown secret key.
        "protected": False,
    }
    if kind == 3 and raw[1] == 104 and op in (10, 11):
        # XPT uses a sequence number in place of LB and PF. Slot addresses
        # are only eight-bit hashes and must never become radio identities.
        sequence = raw[0] >> 6
        info.pop("last")
        info.update(variant="Hytera XPT", protected=False, sequence=sequence)
        if op == 10:
            info.update(
                service="site state",
                free_repeater=raw[2] >> 4,
                states=[raw[2] & 15, raw[3] >> 4, raw[3] & 15],
                slot_hashes=list(raw[4:10]),
                slot_states=[
                    {
                        "logical_slot": sequence * 6 + i + 1,
                        "state": int.from_bytes(raw[2:4]) >> (10 - 2 * i) & 3,
                        "target_hash": raw[4 + i],
                    }
                    for i in range(6)
                ]
                if sequence < 3
                else [],
            )
        else:
            info.update(
                service="adjacent sites",
                neighbours=[
                    {"site": raw[i] >> 3, "free_repeater": raw[i + 1] >> 4}
                    for i in range(2, 10, 2)
                    if raw[i] >> 3
                ],
            )
        return info
    if info["protected"]:
        return info
    # Hytera Aloha and announcement CSBKs and Motorola's Aloha retain the standard system fields.
    hytera = kind == 3 and (raw[1], op) in ((104, 25), (104, 40), (8, 40))
    capacity_max = kind == 3 and (raw[1], op) == (16, 25)
    if raw[1] and not hytera and not capacity_max:
        return _vendor(raw, info) if kind == 3 else info
    target = int.from_bytes(raw[4:7])
    source = int.from_bytes(raw[7:10])
    if 48 <= op <= 56:
        info.update(
            channel=int.from_bytes(raw[2:4]) >> 4,
            grant_slot=1 + (raw[3] >> 3 & 1),
            destination=target,
            source=source,
            group=op in (49, 50, 52, 56),
            grant_flags=raw[3] & 7,
            emergency=bool(raw[3] & 2),
            offset=bool(raw[3] & 1),
        )
    elif op == 57:
        info.update(
            mask=raw[3] >> 2 & 31,
            registration_required=bool(raw[4] & 16),
            backoff=raw[4] & 15,
            channel=int.from_bytes(raw[5:7]) & 4095,
            destination=source,
            group=False,
        )
    elif op == 61:
        info.update(
            data_follows=bool(raw[2] & 128),
            group=bool(raw[2] & 64),
            blocks=raw[3],
            destination=target,
            source=source,
        )
    elif op == 25:
        info.update(
            synchronised=bool(raw[2] & 32),
            version=raw[2] >> 2 & 7,
            offset=bool(raw[2] & 2),
            connected=bool(raw[2] & 1),
            mask=raw[3] >> 3,
            service_function=raw[3] >> 1 & 3,
            random_wait=(raw[3] & 1) * 8 + (raw[4] >> 5),
            registration_required=bool(raw[4] & 16),
            backoff=raw[4] & 15,
            system=int.from_bytes(raw[5:7]),
            target=source,
        )
    elif op == 40:
        info.update(
            announcement=raw[2] >> 3,
            broadcast_parameters_1=int.from_bytes(raw[2:5]) >> 5 & 16383,
            registration_required=bool(raw[4] & 16),
            backoff=raw[4] & 15,
            system=int.from_bytes(raw[5:7]),
            broadcast_parameters_2=source,
        )
        if info["announcement"] == 6:
            info.update(
                service="adjacent site",
                neighbour={
                    **_system(info["broadcast_parameters_1"]),
                    "connected": bool(raw[7] & 64) if raw[7] & 128 else None,
                    "confirmed_priority": raw[7] >> 3 & 7,
                    "adjacent_priority": raw[7] & 7,
                    "channel": int.from_bytes(raw[8:10]) & 4095,
                },
            )
    elif op in (28, 31):
        service = raw[3] & 15
        options = raw[2] >> 1
        info.update(
            service_options=options,
            service_kind=service,
            service_flag=bool(raw[2] & 1),
            service_detail=raw[3] >> 4,
            target=target,
        )
        if op == 31 or service < 13:
            info.update(source=source)
        if service < 6 or op == 28:
            info.update(
                destination=target, group=bool(raw[3] & 64) if op == 28 else bool(service & 1)
            )
        if op == 31 and service == 14:
            info.update(
                service="registration",
                register=bool(options & 1),
                ip_inform=bool(options & 16),
                power_save=options >> 1 & 7,
            )
        elif op == 28 and service < 4:
            info.update(service="radio check", ambient_listening=bool(raw[3] & 128))
        elif service == 7:
            info.update(service="status", status=(options & 31) * 4 + (raw[3] >> 4 & 3))
    elif op in (32, 33, 34, 35):
        info.update(
            response_info=raw[2] >> 1,
            reason=int.from_bytes(raw[2:4]) >> 1 & 255,
            destination=target,
            additional_info=source,
            group=False,
        )
    if "system" in info:
        info.update(
            variant="Hytera Tier III" if hytera else "Capacity Max" if capacity_max else "Tier III",
            **_system(info["system"] >> 2),
            partition=info["system"] & 3,
        )
    return info


class _Rows(list):
    """Keep sync observations beside checked rows, never in the message stream."""

    def __init__(self):
        super().__init__()
        self.voice_sync = {1: [], 2: [], None: []}  # mobile sync carries no slot


def _timed_bursts(iq, rate, data_before, data_after, voice_sync):
    # A sync timestamp lies 11.25 ms after the burst starts; the CACH starts
    # earlier still. Only recover data bursts clipped by an outer cut here.
    edge = round(rate * DATA_EDGE)
    end = len(iq) / rate
    supplement = []
    if data_before is not None and len(data_before):
        head = data_before[-edge:]
        for j, attrs, bits in _bursts(np.concatenate([head, iq[:edge]]), rate):
            t = j / RATE - len(head) / rate
            if 0 <= t < 0.02 and attrs["slot_type"] == 6:
                supplement.append((t, attrs, bits))
    if data_after is not None and len(data_after):
        tail = iq[-edge:]
        for j, attrs, bits in _bursts(np.concatenate([tail, data_after[:edge]]), rate):
            t = (len(iq) - len(tail)) / rate + j / RATE
            if end - 0.02 <= t < end and attrs["slot_type"] in (6, *_PACKET_BLOCKS):
                supplement.append((t, {**attrs, "_after_edge": True}, bits))
    for start in range(0, len(iq), 4 * rate):
        pad = min(start, rate // 16)
        part = iq[start - pad : start + 4 * rate + rate // 3]

        def remember(j, slot, start=start, pad=pad):
            delay = j / RATE - pad / rate
            if 0 <= delay < 4:
                voice_sync[slot].append(round((start / rate + delay) * RATE))

        bursts = (
            (start / rate + delay, attrs, bits)
            for j, attrs, bits in _bursts(part, rate, remember)
            if 0 <= (delay := j / RATE - pad / rate) < 4
        )
        local = [hit for hit in supplement if start / rate <= hit[0] < start / rate + 4]
        if not local:
            yield bursts
            continue
        normal = list(bursts)
        for t, attrs, bits in local:
            if not any(
                b["slot_type"] == attrs["slot_type"] and abs(at - t) < 0.001 for at, b, _ in normal
            ):
                normal.append((t, attrs, bits))
        yield sorted(normal, key=lambda hit: hit[0])


@dataclass
class _Packet:
    """One announced data transmission. Its header fixes the place of every later burst."""

    at: float
    colour: int
    header: dict
    bursts: dict = field(default_factory=dict)
    word: bytes | None = field(default=None, repr=False)  # the owner's, for later headers

    def place(self, t, colour):
        index = round((t - self.at) / 0.06)
        near = abs(t - self.at - index * 0.06) < 0.004
        return index if near and colour == self.colour and self.last >= index > 0 else 0

    @property
    def last(self):
        return self.header["blocks"]

    @property
    def end(self):
        return self.at + self.last * 0.06


def _placed(packets, t, colour):
    """The slot grid identifies the packet, even where the slot number was damaged."""
    for packet in reversed(packets[-8:]):
        if index := packet.place(t, colour):
            return packet, index
    return None


def _record(packets, t, colour, kind, dibits):
    """Note what was at an expected place. A damaged header there is left to be read again."""
    if not (place := _placed(packets, t, colour)):
        return
    packet, index = place
    if kind == 6:
        raw = _checked(dibits, kind, packet.word)
        if raw is None:
            return
        dibits = raw[:10] if raw[0] & 15 == 15 else None
    elif kind not in _PACKET_BLOCKS:
        dibits = None
    packet.bursts[index] = kind, dibits


def _finish_data(iq, rate, after, packets):
    end = len(iq) / rate
    packets = [packet for packet in packets if packet.end > end - 0.02]
    if not packets or after is None or not len(after):
        return
    need = min(DATA_LOOKAHEAD, max(packet.end for packet in packets) + 4 * DATA_EDGE - end)
    if need <= 0:
        return
    tail = iq[-round(rate * DATA_EDGE) :]
    origin = (len(iq) - len(tail)) / rate
    for j, attrs, bits in _bursts(np.concatenate([tail, after[: round(rate * need)]]), rate):
        t = origin + j / RATE
        if t >= end and attrs["slot_type"] != -1 and attrs.get("slot_check") != "corrected":
            _record(packets, t, attrs["colour"], attrs["slot_type"], bits)


_DATA_SYNCS = np.array([_symbols(v) for k, v in SYNCS.items() if k.endswith("data")])
_PAYLOAD = np.r_[-54:-5, 29:78]
_SLOT_TYPE = np.r_[-5:0, 24:29]


def _read_again(iq, rate, after, t):
    """Slice a burst where the slot grid puts it, for a sync or slot code too damaged to find.

    Nothing here counts as a check. Return 98 symbol levels and the nearest slot type."""
    first, stop = round((t - 0.018) * rate), round((t + 0.022) * rate)
    part = iq[max(first, 0) : stop]
    if stop > len(iq) and after is not None:
        part = np.concatenate([part, after[max(first - len(iq), 0) : stop - len(iq)]])
    if first < 0 or len(part) < stop - first:
        return None
    fm = _discriminator(part, rate)
    middle = round((t - first / rate) * RATE)
    starts = np.arange(middle - 8, middle + 9)
    seen = fm[starts[:, None] + np.arange(24) * SPS]
    seen = seen - seen.mean(1, keepdims=True)
    wanted = _DATA_SYNCS - _DATA_SYNCS.mean(1, keepdims=True)
    score = seen @ wanted.T / np.maximum(np.linalg.norm(seen, axis=1), 1e-5)[:, None]
    row, kind = np.unravel_index(score.argmax(), score.shape)
    at = starts[row]
    # Medians, so that a few wrong sync symbols do not move the slicing levels.
    raw, sync = fm[at + np.arange(24) * SPS], _DATA_SYNCS[kind]
    offset, gain = 0.0, 648.0
    for _ in range(4):
        offset = float(np.median(raw - gain * sync))
        gain = float(np.median((raw - offset) / sync))
    if not 400 < gain < 900:
        return None
    levels = (fm[at + _PAYLOAD * SPS] - offset) / gain
    code = _hard((fm[at + _SLOT_TYPE * SPS] - offset) / gain)
    word, distance = radio.golay_20_8().nearest(int("".join(f"{v:02b}" for v in code), 2))
    return levels, (word & 15 if distance <= 3 else None)


def _hard(levels):
    return (levels < 0).astype("u1") * 2 + (abs(levels) > 2)


def _chunk(dibits, levels, kind, confirmed):
    """One block and its place in the message, or None. Confirmed blocks carry their own check."""
    for source in (dibits, levels):
        if source is None:
            continue
        soft = source is levels
        if soft and kind == 8:
            chunk = _trellis(levels)
        else:
            chunk = _block(_hard(levels) if soft else dibits, kind)
        if chunk is not None and (not confirmed or _confirmed(chunk, kind, chunk[0] >> 1)):
            return chunk
    return None


def _extended_headers(packet, again):
    """Headers between the first one and its blocks, TS 102 361-1 clause 9.2.9."""
    found = []
    for index in range(1, packet.last + 1):
        kind, raw = packet.bursts.get(index, (None, None))
        if kind == 6 and raw:
            found.append(raw)
            continue
        if index == 1 and packet.header["sap"] == 9:
            if kind is None and (heard := again(packet.at + 0.06)):
                raw = _checked(_hard(heard[0]), 6, packet.word)
                if raw and raw[0] & 15 == 15:
                    found.append(raw[:10])
                    continue
            return None
        break
    return found


def _hide(header):
    """Raw bytes stay only with clear packets, as for every other protected row."""
    for name in ("frame_hex", "layout", "extended_hex"):
        header.pop(name, None)


def _assemble(packet, again, earlier):
    header = packet.header
    fmt = header["packet_format"]
    extended = _extended_headers(packet, again)
    if extended is None:
        header.update(payload_state="incomplete", payload_reason="extended header not read")
        return
    if extended:
        header.update(extended_sap=extended[-1][0] >> 4, manufacturer=extended[-1][1])
        for raw in extended:
            if hidden := applications.privacy(raw):
                header.update(hidden)
                if applications.weak_privacy(hidden):
                    header.update(protected=False, encrypted=False)
                    continue
                header.update(protected=True, encrypted=True, payload_state="encrypted")
                _hide(header)
                return
        header["extended_hex"] = [raw.hex() for raw in extended]
    confirmed = fmt == 3 or (fmt in (13, 14) and header["response"])
    places = range(len(extended) + 1, packet.last + 1)
    kinds = [k for k, _ in packet.bursts.values() if k in _PACKET_BLOCKS]
    usual = 7 if fmt == 0 else max(kinds, key=kinds.count) if kinds else None
    chunks: dict = {}
    reasons = []
    for index in places:
        kind, dibits = packet.bursts.get(index, (None, None))
        if index in packet.bursts and kind not in _PACKET_BLOCKS:
            reasons.append("transmission stopped")
            continue
        chunk = None if kind is None else _chunk(dibits, None, kind, confirmed)
        if chunk is None:
            heard = again(packet.at + index * 0.06)
            if heard is None:
                reasons.append("block outside the recording or too weak")
                continue
            levels, slot_type = heard
            kind = kind or (slot_type if slot_type in _PACKET_BLOCKS else usual)
            chunk = None if kind is None else _chunk(None, levels, kind, confirmed)
        if chunk is None:
            reasons.append("damaged block")
            continue
        if confirmed and header.get("full", True) and chunk[0] >> 1 != index - places[0]:
            # Only a retry may start anywhere but at the first block.
            reasons.append("block out of order")
            continue
        chunks[chunk[0] >> 1 if confirmed else index - places[0]] = kind, chunk
    header["blocks_received"] = len(chunks)
    need = len(places)
    key = (
        packet.colour,
        header["source"],
        header["destination"],
        header.get("sequence"),
        extended[-1:] and extended[-1],
    )
    key = (*key[:4], bytes(key[4]) if extended else b"")
    old = earlier.get(key) if confirmed else None
    if old and packet.at - old[0] < REPEAT_SECONDS:
        # A sender repeats only the blocks its receiver missed. CRC-9 covers each place.
        if not header.get("full", True):
            need = old[1]
        if len(chunks) < need:
            chunks = {**old[2], **chunks}
            header["blocks_joined"] = len(chunks) - header["blocks_received"]
    else:
        old = None
    ordered = [chunks[i] for i in range(need) if i in chunks]
    if confirmed:
        earlier[key] = packet.at, need, chunks
    payload = None
    if len(ordered) == need and need and len({kind for kind, _ in ordered}) == 1:
        body = b"".join(part[2:] if confirmed else part for _, part in ordered)
        lead = extended[-1] if extended and extended[-1][:2] == b"\x1f\x10" else b""
        payload = _payload(header, lead + body, extended[-1] if extended else None)
        reasons.append("message check failed")
    if payload is None:
        header.update(
            payload_state="incomplete",
            payload_reason=reasons[0] if reasons else "blocks of different rates",
        )
        if confirmed and chunks:
            # Each of these passed its own CRC-9, so a later read can still use them.
            header["checked_blocks"] = [[i, chunks[i][1].hex()] for i in sorted(chunks)]
        return
    header["payload_state"] = "encrypted" if payload.get("protected") else "complete"
    if payload.get("protected"):
        _hide(header)
    else:
        header["blocks_hex"] = [part.hex() for _, part in ordered]
        header["block_check"] = "CRC-9 and serial" if confirmed else "message only"
        if old and len(old) > 3 and old[3] == body:
            # The first copy may belong to another window, so this one keeps its content.
            header["repeat"] = True
    if confirmed:
        earlier[key] = packet.at, need, chunks, body
    header.update(payload)
    header["data_rate"] = {7: "1/2", 8: "3/4", 10: "1"}[ordered[0][0]]


def _both_idle(times):
    """First and last burst of each stretch in which neither slot stops idling for long."""
    times = np.asarray(times)
    # The slots take turns every 30 ms, so the count of turns tells them apart.
    slots = np.cumsum(np.round(np.diff(times, prepend=times[0]) / 0.03)) % 2
    spans = []
    for own in (times[slots == 0], times[slots == 1]):
        parts = np.split(own, np.flatnonzero(np.diff(own) > IDLE_GAP) + 1)
        spans.append([(part[0], part[-1]) for part in parts if part.size])
    for a, b in spans[0]:
        for c, d in spans[1]:
            # Keep the other slot's burst just before the start and just after the end.
            inside = times[(times > max(a, c) - 0.045) & (times < min(b, d) + 0.045)]
            if max(a, c) < min(b, d):
                yield float(inside[0]), float(inside[-1])


def _idle_rows(iq, rate, idle):
    """One row for each stretch in which both slots idle. The carrier has no gaps in it."""
    check = "slot Golay, BPTC and fixed idle message"
    for colour, times in idle.items():
        for start, end in _both_idle(times):
            # The sync that gives the time lies 11.25 ms into a burst of 27.5 ms.
            first, last = start - 0.01125, end + 0.01625
            if last - first < IDLE_SECONDS:
                continue
            power = float(
                np.mean(np.abs(iq[max(0, round(first * rate)) : round(last * rate)]) ** 2)
            )
            fields = {
                "type": "idle",
                "kind": "data",
                "slot_type": 9,
                "slot_check": "pass",
                "colour": colour,
                "integrity": check,
                "decoder": NAME,
                "decoder_version": VERSION,
                "width_hz": 12500,
                "duration_s": round(last - first, 4),
                "level_db": round(10 * np.log10(max(power, 1e-15)), 2),
            }
            yield start, check, fields


def read(
    iq,
    rate,
    mode="dmr",
    *,
    hz=None,
    privacy=None,
    data_before=None,
    data_after=None,
    data_owned=0.0,
    partial_announcements=True,
    partials=None,
    partial_blocks=None,
):
    """Return sync-timed rows and CRC totals. Optional guards belong only to packet data.

    Corroborated unverified data announcements are emitted in the partial
    packet envelope with check=None and never alter checked rows or CRC counts.

    The channel's frequency lets the keyring's entries with a range be tried."""
    if mode not in ("dmr", NAME) or rate <= 0:
        raise ValueError("expected DMR mode and positive sample rate")
    from airsweeper.listen_announcement import PublicBurst
    from airsweeper.listen_announcement import partials as announcement_partials

    want_partials = partial_announcements if partials is None else partials
    want_blocks = (partials is True) if partial_blocks is None else partial_blocks
    rows = _Rows()
    good = bad = 0
    packets = []
    controls = {}
    calls, aliases, activity = {}, {}, {}
    idle = {}
    announcement_bursts: list[PublicBurst] = []
    indications = []
    chunks = _timed_bursts(iq, rate, data_before, data_after, rows.voice_sync)
    bound = {}
    if entries := [entry for entry in dmr_keyring.load().entries if entry.covers(hz)]:
        chunks = [list(bursts) for bursts in chunks]
        bound = _bind(entries, chunks)
    for bursts in chunks:
        for t, attrs, dibits in bursts:
            kind = attrs["slot_type"]
            levels = attrs.pop("_levels", None)
            after_edge = attrs.pop("_after_edge", False)
            if kind == -1:
                check = "four TACT, BPTC(68,36) and CRC-8"
                first = max(0, round((t - 66 * SPS / RATE) * rate))
                power = float(np.mean(np.abs(iq[first : first + round(0.12 * rate)]) ** 2))
                dibits.update(
                    level_db=round(10 * np.log10(max(power, 1e-15)), 2),
                    kind="CACH",
                    colour=attrs["colour"],
                    slot=None,
                    integrity=check,
                    decoder=NAME,
                    decoder_version=VERSION,
                    width_hz=12500,
                )
                rows.append((t, check, dibits))
                good += 1
                continue
            key = attrs.get("slot"), attrs["colour"]
            access, keyed = bound.get(attrs["colour"]), None
            if kind is None and dibits is None:
                if privacy is not None:
                    # The A sync owns this chunk, but EMB is on B through F.
                    at = t + attrs["privacy_step"] * 288 * SPS / RATE
                    indications.append(
                        (
                            at,
                            {
                                "type": "privacy header",
                                "kind": "voice",
                                "protected": True,
                                "slot": key[0],
                                "colour": key[1],
                            },
                            t,
                        )
                    )
                continue
            # A repaired slot is only a candidate until its payload checks
            # out. It must not break a packet or a control block in progress.
            repaired = attrs.get("slot_check") == "corrected"
            if not repaired:
                _record(packets, t, key[1], kind, dibits)
            previous_control = None if repaired else controls.pop(key, None)
            if kind == 5 and previous_control:
                previous, header, blocks = previous_control
                if abs(t - previous - 0.06) > 0.004 or len(blocks) >= 3:
                    continue
                block = _block(dibits, kind)
                if block is None:
                    continue
                blocks.append(block)
                if not block[0] & 128:
                    controls[key] = (t, header, blocks)
                    continue
                message = b"".join(blocks)
                if binascii.crc_hqx(message[:-2], 0) ^ 65535 != int.from_bytes(message[-2:]):
                    continue
                if len(blocks) == 1 and header["opcode"] in (*range(48, 58), 40):
                    if block[0] & 127 != header["opcode"]:
                        continue
                    header.update(grant_colour=block[1] & 15, definition_type=block[2] >> 4)
                    if not header["definition_type"]:
                        _, channel, tx, tx_part, rx, rx_part = _bits(
                            block, [22, 12, 10, 13, 10, 13]
                        )
                        if max(tx_part, rx_part) < 8000:
                            header.update(
                                absolute_channel=channel,
                                tx_hz=tx * 1000000 + tx_part * 125,
                                rx_hz=rx * 1000000 + rx_part * 125,
                            )
                            header["measurements"] = [
                                {"name": k, "value": header[k], "unit": "Hz"}
                                for k in ("tx_hz", "rx_hz")
                            ]
                header.update(blocks_hex=[v.hex() for v in blocks], message_check="CRC-16")
                continue
            if kind in _PACKET_BLOCKS:
                continue
            if kind == 9:
                if t >= data_owned and _idle(dibits):
                    idle.setdefault(key[1], []).append(t)
                continue
            if kind == 6 and t < data_owned:
                if want_partials:
                    checked = _checked(dibits, kind, access and access.value)
                    retry = (
                        _nominal_clear(levels, key[1] << 4 | kind, dibits)
                        if checked is None and levels is not None
                        else None
                    )
                    if not after_edge or checked is not None or retry is not None:
                        announcement_bursts.append(
                            PublicBurst(
                                round(t * RATE),
                                0,
                                attrs.get("slot"),
                                attrs["colour"],
                                kind,
                                attrs["slot_check"],
                                attrs["sync_errors"],
                                retry[1] if retry is not None else dibits,
                            )
                        )
                continue
            if kind in (None, 1, 2):
                check = "EMB, BPTC and LC sum"
                restricted = False
                if kind is None:
                    raw = dibits
                else:
                    if kind == 2 and not repaired:
                        calls.pop(key, None)
                        aliases.pop(key, None)
                    rows_read = _header_rows(dibits, kind)
                    control = None
                    if rows_read is not None:
                        control = radio._header_control(rows_read[3:])
                        if control is None and rows_read[:3].tolist() == _RESTRICTED:
                            control = _restricted_control(rows_read, _ACCESS_WORD)
                            if control is None and access:
                                control = _restricted_control(rows_read, access.value)
                                keyed = access if control is not None else None
                            restricted = control is not None
                            if control is None and (zero := _zero_error(dibits)) is not None:
                                control = np.frombuffer(zero[:9], np.uint8)
                                restricted = True
                    if control is None and levels is not None:
                        retry = _nominal_clear(levels, key[1] << 4 | kind, dibits)
                        if retry is not None:
                            control = retry[2]
                    if control is None or (repaired and radio._is_private(control) is None):
                        continue
                    raw = bytes(control.astype(np.uint8))
                    check = "slot Golay, BPTC and RS(12,9)"
                    if restricted:
                        check = "slot Golay, BPTC and restricted access RS(16,13)"
                if kind is None or tuple(raw[:2]) in _LINKS:
                    fields = _link(t, key, raw, calls, aliases)
                else:
                    fields = _other_link(raw)
                if fields is None:
                    continue
                if kind == 2 and fields["type"] == "voice link header":
                    fields["type"] = "voice link terminator"
                    calls.pop(key, None)
                if not fields.get("protected"):
                    fields.update(frame_hex=raw.hex(), layout="72 link control bits")
            else:
                if kind not in _MASKS:
                    continue
                raw = _checked(dibits, kind, access and access.value)
                retry = None
                if raw is None and levels is not None:
                    retry = _nominal_clear(levels, key[1] << 4 | kind, dibits)
                    if retry is not None:
                        raw = retry[2]
                if raw is None and kind == 3:
                    # A non-default RAS CSBK is verified by its zero-error BPTC block.
                    # A data preamble stays an announcement candidate, not a checked row.
                    zero = _zero_error(dibits)
                    if zero is not None and zero[:2] != b"\xbd\x00":
                        raw = zero
                if want_partials and kind in (3, 6) and (not after_edge or raw is not None):
                    announcement_bursts.append(
                        PublicBurst(
                            round(t * RATE),
                            0,
                            attrs.get("slot"),
                            attrs["colour"],
                            kind,
                            attrs["slot_check"],
                            attrs["sync_errors"],
                            retry[1] if retry is not None else dibits,
                        )
                    )
                if raw is None:
                    bad += not repaired
                    if want_blocks and kind in _MASKS and kind not in (3, 6):
                        reads = _reads(dibits)
                        if reads:
                            fallback = np.packbits(reads[0][3:]).tobytes()
                            fields = _fields(fallback, kind)
                            fields.pop("parties", None)
                            if not fields.get("protected") and not fields.get("encrypted"):
                                fields.update(
                                    frame_hex=fallback.hex(),
                                    bytes=list(fallback),
                                    bytes_hex=fallback.hex(),
                                )
                                rows.append(
                                    (
                                        t,
                                        None,
                                        {
                                            "passed": False,
                                            "partial_decode": {
                                                "reason": "check_failed",
                                                "corrected": 0,
                                                "fields": list(fields),
                                            },
                                            "decoded": fields,
                                        },
                                    )
                                )
                    continue
                good += 1
                standard = _crc_passes(raw[:10], raw, kind)
                restricted = not standard
                check = "DMR slot Golay and CRC-16"
                if restricted:
                    default_ras = _crc_passes(_access_data(raw[:10], _ACCESS_WORD), raw, kind)
                    keyed_ras = access is not None and _crc_passes(
                        _access_data(raw[:10], access.value), raw, kind
                    )
                    check = (
                        "DMR slot Golay and restricted access CRC-16"
                        if default_ras or keyed_ras
                        else "DMR slot Golay, BPTC and restricted access mark"
                    )
                    if keyed_ras:
                        keyed = access
                fields = _fields(raw, kind)
                kept = raw
                if kind == 0:
                    calls.pop(key, None)
                    aliases.pop(key, None)
                if fields.get("service") == "site status":
                    segment = fields["segment"]
                    previous, blocks = activity.pop(key, (-1, []))
                    if segment == 2:
                        activity[key] = (t, [kept])
                    elif (
                        segment in (0, 1)
                        and blocks
                        and len(blocks) < 8
                        and abs(t - previous - 0.06) < 0.004
                        and blocks[0][2] & 31 == raw[2] & 31
                    ):
                        blocks.append(kept)
                        if segment == 1:
                            fields.update(_activity(b"".join(block[3:10] for block in blocks)))
                            fields["blocks_hex"] = [block.hex() for block in blocks]
                        else:
                            activity[key] = (t, blocks)
                if not fields.get("protected"):
                    if (fields.get("feature_set") and "variant" not in fields) or (
                        kind == 11 and "elapsed_code" not in fields
                    ):
                        fields["undecoded"] = "manufacturer or service format"
                    fields.update(
                        frame_hex=kept.hex(),
                        layout="80 information bits and masked CRC-16",
                    )
            if restricted:
                fields["access_restricted"] = True
            if keyed:
                fields["access_label"] = keyed.label
            begin = max(0, round((t - 0.01125) * rate))
            power = float(np.mean(np.abs(iq[begin : begin + round(rate * 0.0275)]) ** 2))
            fields.update(
                attrs,
                integrity=check,
                decoder=NAME,
                decoder_version=VERSION,
                width_hz=12500,
                level_db=round(10 * np.log10(max(power, 1e-15)), 2),
            )
            if (
                kind == 4
                and not fields["last"]
                and not fields["protected"]
                and not fields["feature_set"]
            ):
                controls[key] = (t, fields, [])
            if kind in _MASKS:
                fields["crc"] = "pass"
            rows.append((t, check, fields))
            if kind == 6 and fields["packet_format"] == 15:
                if place := _placed(packets, t, key[1]):
                    # The first header names both radios, this one does not.
                    fields.update(
                        {k: place[0].header[k] for k in ("source", "destination", "group")}
                    )
            elif (
                kind == 6
                and fields.get("blocks")
                and not fields.get("protected")
                and fields["packet_format"] in (0, 1, 2, 3, 13, 14)
            ):
                packets.append(_Packet(t, key[1], fields, word=access and access.value))
    rows.extend(_idle_rows(iq, rate, idle))
    _finish_data(iq, rate, data_after, packets)
    earlier = {}
    for packet in packets:
        try:
            _assemble(packet, lambda t: _read_again(iq, rate, data_after, t), earlier)
        except (ArithmeticError, LookupError, TypeError, ValueError) as error:
            # The air decides every length here. One odd packet must not cost the whole cut.
            packet.header.update(
                payload_state="incomplete", payload_reason=f"reader error: {type(error).__name__}"
            )
    for _, _, fields in rows:
        if "partial_decode" in fields:
            continue
        for key in ("slot", "source", "destination", "group"):
            fields.setdefault(key, None)
        parties = []
        for key, scheme, role in (
            ("source", "dmr-radio", "sender"),
            (
                "destination",
                "dmr-group" if fields["group"] else "dmr-radio",
                "group" if fields["group"] else "receiver",
            ),
            ("ip_source", "ip", "sender"),
            ("ip_destination", "ip", "receiver"),
        ):
            if fields.get(key) is not None and not (
                key == "destination" and fields["group"] is None
            ):
                parties.append({"scheme": scheme, "role": role, "value": str(fields[key])})
        for active in fields.get("activity", []):
            if active["group"]:
                parties.append(
                    {"scheme": "dmr-group", "role": "group", "value": str(active["destination"])}
                )
        fields["parties"] = parties
    if want_partials and announcement_bursts:
        # Keep unverified announcements out of checked projections and the packet assembler.
        words = {colour: entry.value for colour, entry in bound.items()}
        owned_sample = round(data_owned * RATE)
        for candidate in announcement_partials(
            announcement_bursts, words=words, owned=owned_sample
        ):
            delay = max(data_owned, candidate.pop("sample_offset") / RATE)
            rows.append((delay, None, candidate))
    if privacy is not None:
        privacy.extend(_corroborated_embedded(indications))
    return rows, (good, bad)


# ETSI TS 102 361-1 tables B.7 to B.9. Constellation points encoded as two dibits.
_POINTS = (2, 10, 7, 15, 14, 6, 11, 3, 13, 5, 8, 0, 1, 9, 4, 12)
_TRANSITIONS = (0, 8, 4, 12, 2, 10, 6, 14)
_ORDER = [i for col in range(4) for i in range(col, 49, 4)]


def _block(dibits, kind):
    if kind == 8:
        points = np.empty(49, np.uint8)
        points[_ORDER] = dibits[::2] * 4 + dibits[1::2]
        state = 0
        value = 0
        for pair in points:
            point = _POINTS.index(int(pair))
            if point % 2 != ((state >> 1) ^ (state >> 2)) & 1:
                return None
            state = (_TRANSITIONS.index(point & 14) - 2 * (state & 1) - (state & 4)) % 8
            value = value << 3 | state
        return None if state else (value >> 3).to_bytes(18)
    air = np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel()
    if kind == 10:
        return np.packbits(np.r_[air[:96], air[100:]]).tobytes()
    info = radio.block_decode(air)
    return None if info is None else np.packbits(info).tobytes()


def _trellis(levels):
    """The likeliest path through the rate 3/4 code. The caller still checks the block."""
    pairs = np.empty((49, 2))
    pairs[_ORDER] = levels.reshape(49, 2)
    dibit = np.array([1, 3, -1, -3])
    near = (pairs[:, :, None] - dibit) ** 2
    states = np.arange(8)
    point = np.array(
        [
            [
                _TRANSITIONS[(new + 2 * (old & 1) + (old & 4)) % 8] | ((old >> 1) ^ (old >> 2)) & 1
                for new in states
            ]
            for old in states
        ]
    )
    pair = np.array(_POINTS)[point]
    cost = np.where(states, np.inf, 0.0)
    came = []
    for first, second in near:
        total = cost[:, None] + first[pair >> 2] + second[pair & 3]
        came.append(total.argmin(0))
        cost = total.min(0)
    state = 0
    value = 0
    for step in range(48, 0, -1):
        state = int(came[step][state])
        value |= state << 3 * (48 - step)
    return value.to_bytes(18)


def _confirmed(block, kind, index):
    if block[0] >> 1 != index:
        return False
    reg = 0
    for byte, width in [*((v, 8) for v in block[2:]), (index, 7)]:
        reg ^= byte << (9 - width)
        for _ in range(width):
            reg = ((reg << 1) ^ (0x59 if reg & 256 else 0)) & 511
    return (reg ^ 511 ^ {7: 0xF0, 8: 0x1FF, 10: 0x10F}[kind]) == (int.from_bytes(block[:2]) & 511)


def _bits(data, widths):
    n = len(data) * 8
    value = int.from_bytes(data)
    for width in widths:
        n -= width
        yield value >> n & ((1 << width) - 1)


def _nmea(data):
    if len(data) not in (10, 22) or data[0] & 128:
        return {}
    widths = [1, 1, 1, 7, 7, 6, 14, 8, 6, 14, 5, 6, 3 if len(data) == 10 else 6]
    _, n, e, valid, speed, lat, m1, f1, lon, m2, f2, hour, minute, second = _bits(
        data, [1, *widths]
    )
    if len(data) == 10:
        second *= 10
    if (
        not valid
        or lat >= 90
        or lon >= 180
        or max(m1, m2, minute, second) >= 60
        or max(f1, f2) >= 10000
        or hour >= 24
    ):
        return {}
    result = {
        "position_format": "dmr-udt",
        "latitude": (lat + (m1 + f1 / 10000) / 60) * (1 if n else -1),
        "longitude": (lon + (m2 + f2 / 10000) / 60) * (1 if e else -1),
        "fix_time": f"{hour:02}:{minute:02}:{second:02}",
    }
    if speed < 127:
        result["speed_kmh"] = speed * 1.852
        result["measurements"] = [{"name": "speed", "value": speed, "unit": "kn"}]
    if len(data) == 22:
        course = int.from_bytes(data[12:14]) & 511
        if course < 360:
            result["course_deg"] = course
    return result


def _lip(data):
    service, elapsed, lon, lat, error, speed, direction, reason, address = _bits(
        data, [4, 2, 25, 24, 3, 7, 4, 3, 8]
    )
    result = {"type": "single block", "service_type": service}
    if service or reason:
        return result
    result.update(
        elapsed_code=elapsed,
        error_code=error,
        velocity_code=speed,
        direction_code=direction,
        source_hash=address,
        **applications.lip_motion(speed, direction),
    )
    if error != 7:
        result.update(
            position_format="dmr-lip",
            latitude=((lat ^ 0x800000) - 0x800000) * 180 / 2**24,
            longitude=((lon ^ 0x1000000) - 0x1000000) * 360 / 2**25,
        )
    return result


def _text(data, nbits, fmt):
    if fmt in (1, 2):
        size = 4 if fmt == 1 else 7
        if nbits % size:
            return {}
        codes = bytes(_bits(data, [size] * (nbits // size)))
        if fmt == 1:
            if any(v > 9 for v in codes):
                return {}
            return {"text": "".join(map(str, codes))}
        return {"text": codes.decode("ascii")}
    if nbits % 8 or not 3 <= fmt <= 24:
        return {}
    if fmt < 18:
        codec = f"iso8859-{fmt - 2 if fmt < 14 else fmt - 1}"
    else:
        codec = ("utf-8", "utf-16", "utf-16-be", "utf-16-le", "utf-32", "utf-32-be", "utf-32-le")[
            fmt - 18
        ]
    try:
        return {"text": data[: nbits // 8].decode(codec)}
    except UnicodeError:
        return {}


def _compressed(data):
    """ETSI TS 102 361-3 table 7.14. Network indices need local configuration."""
    if len(data) < 5:
        return {}
    result = {
        "ip_id": int.from_bytes(data[:2]),
        "source_network": data[2] >> 4,
        "destination_network": data[2] & 15,
        "compression": (data[3] >> 7) * 2 + (data[4] >> 7),
    }
    if result["compression"]:
        return {**result, "undecoded": "header compression"}
    offset = 5
    for name, index in (("source", data[3]), ("destination", data[4])):
        result[name + "_port_id"] = index
        if not index:
            if len(data) < offset + 2:
                return {**result, "undecoded": "UDP length"}
            result[name + "_port"] = int.from_bytes(data[offset : offset + 2])
            offset += 2
        elif index in (1, 2):
            result[name + "_port"] = 5015 + index
        elif name == "destination":
            result["undecoded"] = f"UDP port identifier {index}"
    if "undecoded" not in result:
        result.update(
            applications.udp(result["destination_port"], data[offset:], result.get("source_port"))
        )
    return result


def _payload(header, pdu, extended=None):
    from airsweeper.listen.positions import packet_crc

    fmt = header["packet_format"]
    padding = header.get("padding_bits", 0)
    sap = extended[0] >> 4 if extended else header["sap"]
    motorola = bool(extended) and extended[:1] == b"\x1f" and extended[1] == 16
    if fmt == 0:
        if binascii.crc_hqx(pdu[:-2], 0) ^ 65535 != int.from_bytes(pdu[-2:]):
            return None
        data = pdu[:-2]
    else:
        if motorola:
            # Measured on air: the sum starts at octet 3 of the extended header. That is seven
            # octets there and an even number after it, so the last octet has no pair and is
            # left out. It must be fill, or have passed the CRC-9 of a confirmed block.
            if not packet_crc(pdu[3:-5] + pdu[-4:]) or not (padding >= 8 or fmt == 3):
                return None
        elif not packet_crc(pdu):
            return None
        data = pdu[:-4]
    if fmt == 1:
        # The response packet clause of TS 102 361-1: one flag for each block being answered.
        return {"message_check": "CRC-32", "block_flags_hex": data.hex()}
    nbits = len(data) * 8 - padding
    if nbits < (80 if motorola else 0):
        return None
    data = data[: (nbits + 7) // 8]
    if motorola:
        # The header is part of the message but not of its padding count.
        nbits -= 80
    result = {"message_check": "CRC-16" if fmt == 0 else "CRC-32", "payload_bits": nbits}
    if fmt == 0:
        kind = header["udt_format"]
        if kind == 5:
            if data[0] & 128:
                return {"protected": True}
            result.update(_nmea(data) or {"undecoded": "no valid position"})
        elif kind == 11:
            result.update(applications.lip(data))
        elif kind not in (1, 2, 3, 4, 6, 7, 10):
            result["undecoded"] = f"UDT format {kind}"
        elif kind in (2, 3, 4, 7):
            # UDT counts only whole padding nibbles (part 4 table B.4).
            if kind == 3:
                nbits -= nbits % 7
                result["payload_bits"] = nbits
            result.update(_text(data, nbits, {2: 1, 3: 2, 4: 3, 7: 20}[kind]))
        elif kind == 6 and len(data) in (10, 22):
            from ipaddress import ip_address

            result["ip_address"] = str(ip_address(data[:-6]))
        elif kind in (1, 10) and nbits >= 32:
            result["one_key"] = bool(data[0] & 1)
            count = 1 if kind == 10 else (nbits - 8) // 24
            result["addresses"] = [addr for addr in _bits(data[1:], [24] * count) if addr]
            if kind == 10:
                result.update(_text(data[4:], nbits - 32, 20))
    elif motorola:
        result.update(applications.mnis(data[:10], data[10:]))
    elif fmt == 13:
        found = _text(data, nbits, header["defined_format"])
        found = found or applications.short_data(data)
        result.update(found or {"undecoded": f"short data format {header['defined_format']}"})
    elif extended and extended[1] in (8, 104):
        result["undecoded"] = f"Hytera extended service {sap}"
    elif fmt in (2, 3) and sap == 3:
        result.update(_compressed(data))
    elif fmt in (2, 3) and sap == 4 and len(data) >= 20 and data[0] >> 4 == 4:
        from ipaddress import IPv4Address

        ihl = (data[0] & 15) * 4
        total = int.from_bytes(data[2:4])
        result["undecoded"] = "IP length"
        if 20 <= ihl <= total <= len(data):
            result["undecoded"] = f"IP protocol {data[9]}"
            if int.from_bytes(data[6:8]) & 0x3FFF:
                result["undecoded"] = "IP fragment"
            if data[9] == 50:
                # ESP hides its payload, not the clear outer IPv4 header.
                result["protected"] = True
            result.update(
                ip_protocol=data[9],
                ip_header_bytes=ihl,
                ip_service=data[1],
                ip_id=int.from_bytes(data[4:6]),
                ip_flags=data[6] >> 5,
                ip_fragment_offset=int.from_bytes(data[6:8]) & 8191,
                ip_ttl=data[8],
                ip_checksum=int.from_bytes(data[10:12]),
                ip_options_hex=data[20:ihl].hex(),
                ip_source=str(IPv4Address(data[12:16])),
                ip_destination=str(IPv4Address(data[16:20])),
                ip_length=total,
            )
            if data[9] in (6, 17) and total >= ihl + 8 and int.from_bytes(data[6:8]) & 0x3FFF == 0:
                result.update(
                    source_port=int.from_bytes(data[ihl : ihl + 2]),
                    destination_port=int.from_bytes(data[ihl + 2 : ihl + 4]),
                )
                if data[9] == 6:
                    result["undecoded"] = f"TCP port {result['destination_port']}"
                if data[9] == 6 and total >= ihl + 20:
                    tcp = data[ihl:total]
                    size = (tcp[12] >> 4) * 4
                    if 20 <= size <= len(tcp):
                        result.update(
                            tcp_sequence=int.from_bytes(tcp[4:8]),
                            tcp_acknowledgement=int.from_bytes(tcp[8:12]),
                            tcp_header_bytes=size,
                            tcp_flags=int.from_bytes(tcp[12:14]) & 511,
                            tcp_window=int.from_bytes(tcp[14:16]),
                            tcp_checksum=int.from_bytes(tcp[16:18]),
                            tcp_urgent=int.from_bytes(tcp[18:20]),
                            tcp_options_hex=tcp[20:size].hex(),
                        )
                if data[9] == 17:
                    length = int.from_bytes(data[ihl + 4 : ihl + 6])
                    if not 8 <= length == total - ihl:
                        return {**result, "undecoded": "UDP length"}
                    del result["undecoded"]
                    result.update(
                        udp_length=length, udp_checksum=int.from_bytes(data[ihl + 6 : ihl + 8])
                    )
                    result.update(
                        applications.udp(
                            result["destination_port"],
                            data[ihl + 8 : total],
                            result["source_port"],
                        )
                    )
    else:
        result["undecoded"] = f"service {sap}"
    return result


def _voice_runs(syncs, rows, slot):
    # One A sync per six 60 ms cycles (ETSI TS 102 361-1). A checked
    # header can precede A, or be carried by the same superframe.
    links = defaultdict(list)
    ends = []
    for delay, check, link in rows:
        if not check or link.get("slot") != slot:
            continue
        sample = round(delay * RATE)
        if link.get("type") == "voice link terminator":
            ends.append(sample)
        if link.get("type") != "voice link header":
            continue
        i = bisect_left(syncs, sample - round(0.004 * RATE))
        if i < len(syncs) and syncs[i] - sample <= round(0.184 * RATE):
            links[syncs[i]].append(link)
    runs = []
    for sample in syncs:
        if not runs or abs(sample - runs[-1][-1] - round(0.36 * RATE)) > round(0.004 * RATE):
            runs.append([])
        runs[-1].append(sample)
    # One or two missed A syncs do not establish a call boundary. Keep
    # their capacity separate from the count of observed superframes.
    result = []
    previous = None
    for run in runs:
        missed = 0
        if previous is not None:
            delta = run[0] - previous
            period = round(0.36 * RATE)
            steps = round(delta / period)
            if (
                steps in (2, 3)
                and abs(delta - steps * period) <= round(0.004 * RATE)
                and not any(previous < end < run[0] for end in ends)
            ):
                missed = steps - 1
        result.append((run[0], len(run), [link for s in run for link in links[s]], missed))
        previous = run[-1]
    return result


def corroborate(call, rows, *, timed=False, origin=0):
    """Resolve a late-entry zero only from checked links naming the file on its slot.

    Zero is also a real colour. Conflicting observations give no candidate,
    not permission to choose the first colour or to match by slot alone.
    """
    if (
        call.code not in ("CC 0", "CC 00")
        or call.slot not in (1, 2)
        or call.source in ("", "0")
        or call.talkgroup in ("", "0")
        or call.basis == "range"
    ):
        return call
    colours = {
        link["colour"]
        for delay, check, link in rows
        if check
        and link.get("type") in ("voice link header", "voice link terminator")
        and link.get("slot") == call.slot
        and str(link.get("source")) == call.source
        and str(link.get("destination")) == call.talkgroup
        and link.get("colour") is not None
        and (not timed or _near(call, origin + round(delay * RATE)))
    }
    if len(colours) > 1:
        return None
    if not colours or 0 in colours:
        return call
    return replace(call, code=f"CC {colours.pop():02d}", reported_zero=True)


def _placements(call, runs, first):
    # A file may join consecutive runs across silence. Count the audio,
    # not the gaps. The last superframe may end after just one cycle.
    for start, (sync, _, _, follows) in enumerate(runs):
        if follows:
            continue
        sample = first + sync - 54 * SPS  # sync is 11.25 ms into burst A
        if sample < first:
            continue
        if call.basis == "link" and not -0.2 * RATE <= call.sample - sample <= 0.36 * RATE:
            continue
        frames = missed = 0
        for end in range(start, len(runs)):
            _, count, links, gap = runs[end]
            missed += gap
            if not all(matches_identity(call, link) for link in links):
                break
            frames += count
            difference = round((frames * 0.36 - call.seconds) * RATE)
            if difference > round(0.30 * RATE):
                break
            if end + 1 < len(runs) and runs[end + 1][3]:
                continue
            for used in range(missed + 1):
                delta = difference + used * round(0.36 * RATE)
                if delta > round(0.30 * RATE):
                    break
                if delta >= -round(0.06 * RATE):
                    yield start, end + 1, sample, used


def _voice_spans(call, runs, rows, tx, used):
    # A link may precede burst A. Count audio from the burst, not the link.
    spans = []
    for sync, count, _, gap in runs:
        at = tx.first + sync - 54 * SPS
        stop = min(tx.stop, at + round(count * 0.36 * RATE))
        if used and gap:
            spans[-1] = (spans[-1][0], stop)
        else:
            spans.append((at, stop))
    audio = round(call.seconds * RATE)
    if len(spans) == 1:
        [(at, stop)] = spans
        return ((at, min(stop, at + audio)),)

    # Any joined run could have ended early. Only shorten one when a
    # checked terminator on its slot and cycle names this call. Never
    # subtract a gap or guess which run accounts for missing audio.
    if sum(stop - at for at, stop in spans) <= audio:
        return tuple(spans)
    ends = [
        tx.first + round(delay * RATE) - 54 * SPS
        for delay, check, link in rows
        if check
        and link.get("type") == "voice link terminator"
        and link.get("slot") == call.slot
        and link.get("source")
        and str(link["source"]) == call.source
        and link.get("destination")
        and str(link["destination"]) == call.talkgroup
        and matches_identity(call, link)
    ]
    bounded = []
    cycle = round(0.06 * RATE)
    for at, stop in spans:
        end = stop
        for observed in ends:
            boundary = at + round((observed - at) / cycle) * cycle
            if at < boundary < end and abs(boundary - observed) <= round(0.004 * RATE):
                end = boundary
        bounded.append((at, end))
    if sum(end - at for at, end in bounded) < audio:
        return tuple(spans)  # inconsistent evidence: retain every upper bound
    return tuple(bounded)


def locate_voice(calls, rows, tx):
    """Move only WAVs with one possible start in every ordered placement on their slot."""
    if not isinstance(rows, _Rows):
        return calls
    clocks = rows.voice_sync
    mobile = clocks[None]
    if mobile:
        # A mobile sync cannot choose a slot or distinguish a second clock.
        slots = {c.slot for c in calls if c.basis != "range"}
        if clocks[1] or clocks[2] or slots not in ({1}, {2}):
            return calls
        clocks = {slots.pop(): mobile}
    for slot, syncs in clocks.items():
        # The decoder can already have withheld a file. Its place in the
        # sequence still belongs to that call, never to its neighbour.
        indices = [i for i, c in enumerate(calls) if c.basis != "range" and c.slot == slot]
        if not indices or not syncs:
            continue
        runs = _voice_runs(syncs, rows, None if mobile else slot)
        # Earliest possible end of the prefix and latest start of the suffix
        # bound all solutions. Unmatched runs need not have produced a file.
        choices = []
        earliest = 0
        for i in indices:
            candidate = corroborate(calls[i], rows)
            if candidate is None:
                continue
            options = list(_placements(candidate, runs, tx.first))
            if not options:
                continue  # no placement at all: this file cannot bound its neighbours
            options = [p for p in options if p[0] >= earliest]
            if not options:
                break  # individually possible, but file order contradicts the clock
            earliest = min(p[1] for p in options)
            choices.append((i, candidate, options))
        else:
            latest = len(runs)
            for i, call, options in reversed(choices):
                possible = [p for p in options if p[1] <= latest]
                latest = max(p[0] for p in possible)
                if len(possible) != 1:
                    continue
                start, end, sample, used = possible[0]
                if used and used != sum(run[3] for run in runs[start:end]):
                    continue  # the missing audio cannot be located within the gaps
                if call.basis in ("elapsed", "onset"):
                    call = replace(call, sample=sample, basis="frame")
                placed = replace(
                    call, voice_runs=_voice_spans(call, runs[start:end], rows, tx, used)
                )
                if call.reported_zero and not calls[i].reported_zero:
                    # A different file of the same pair can be far away on
                    # this transmission. It cannot supply this file's colour.
                    original = replace(placed, code=calls[i].code, reported_zero=False)
                    local = corroborate(original, rows, timed=True, origin=tx.first)
                    if local is None or not local.reported_zero:
                        continue
                calls[i] = placed
    return calls


def _intervals(call):
    return call.voice_runs or ((call.sample, call.sample + round(call.seconds * RATE)),)


def _near(call, sample):
    # Allow two slot cycles for the vocoder's estimated WAV onset and end.
    margin = round(0.12 * RATE)
    # Privacy can be signalled anywhere in the headers before the voice.
    if call.signalled is not None and call.signalled - margin <= sample <= call.sample:
        return True
    return (call.basis == "link" and sample == call.sample) or any(
        start - margin <= sample <= end + margin for start, end in _intervals(call)
    )


def _weak_protection(link):
    """The tier-two protection of a decoded link, or None for clear or unknown-key rows."""
    if link.get("protection") in ("obfuscated", "scrambled"):
        return link["protection"]
    if link.get("key_source") in ("default", "published") or link.get("default_key") is True:
        return link.get("protection") or "obfuscated"
    return None


def _hidden_link(link):
    return (link["type"] == "privacy header" or link.get("protected")) and (
        _weak_protection(link) is None
    )


def _strong_link(link):
    """An explicit unknown-key indication, not a generic protected service-options bit."""
    return link.get("protection") == "encrypted"


def _call_weak_protection(call):
    """Tier-two protection already identified by the decoder for this call, if any."""
    if call.protection in ("obfuscated", "scrambled"):
        return call.protection
    if call.key_source in ("default", "published"):
        return call.protection or "obfuscated"
    return None


def _can_take_link(call, sample, link):
    if not _near(call, sample):
        return False
    if (
        call.reported_zero
        and link.get("colour") == 0
        and (link["type"] == "privacy header" or link.get("protected"))
    ):
        # A corroborated colour must not discard an existing zero-colour veto.
        return matches_identity(replace(call, code="CC 00"), link)
    return matches_identity(call, link)


def matches_identity(call, link):
    """Check every known identifier, including when locating an untimed WAV."""
    slot = link.get("slot")
    if call.slot and slot and call.slot != slot:
        return False
    colour = call.code.removeprefix("CC ")
    if colour.isdecimal() and link.get("colour") is not None and int(colour) != link["colour"]:
        return False
    identified = True
    for name, value in (("source", call.source), ("destination", call.talkgroup)):
        if value in ("", "0") or not link.get(name):
            identified = False
        elif value != str(link[name]):
            return False
    return identified or bool(call.slot and slot)


def _privacy_evidence(link):
    if link["type"] == "privacy header":
        return "EMB indication" if link.get("kind") == "voice" else "PI header"
    if link["type"] == "voice link terminator":
        return "terminator LC"
    return "embedded LC" if link.get("kind") == "voice" else "voice LC header"


def _voice_metadata(call, links):
    from dataclasses import replace

    colour = call.code.removeprefix("CC ")
    extra = {"colour": int(colour) if colour.isdecimal() else None, "group": None}
    weak_link = next((link for link in links if _weak_protection(link) is not None), None)
    weak_call = _call_weak_protection(call)
    weak = weak_link is not None or weak_call is not None
    hidden = [link for link in links if _hidden_link(link)]
    if weak:
        # A recognised weak PI or decoder weak indication overrides a generic protected
        # LC or EMB indication on the same call, but never an explicit strong link.
        hidden = [link for link in hidden if _strong_link(link)]
    protected = hidden[0] if hidden else None
    if weak and protected is None and not call.encrypted:
        extra["protection"] = _weak_protection(weak_link) if weak_link is not None else weak_call
        if weak_link is not None:
            for name in ("key_source", "default_key", "access_restricted", "algorithm", "key_id"):
                if name in weak_link:
                    extra[name] = weak_link[name]
        elif call.key_source in ("default", "published"):
            extra["key_source"] = call.key_source
        extra["privacy_evidence"] = (
            _privacy_evidence(weak_link) if weak_link is not None else "decoder event"
        )
        call = replace(call, encrypted=False)
    if call.encrypted or protected:
        extra["privacy_evidence"] = _privacy_evidence(protected) if protected else "decoder event"
        for name in ("protection", "key_source", "default_key"):
            extra.pop(name, None)
        call = replace(call, encrypted=True, wav=None, protection=None, key_source=None)
    matches = {
        (
            call.slot or link["slot"],
            link["colour"],
            link["source"],
            link["destination"],
            link["group"],
        ): link
        for link in links
        if link["type"] != "privacy header"
    }
    if not matches and links:
        codes = {link["colour"] for link in links if link.get("colour") is not None}
        if len(codes) == 1:
            extra["colour"] = codes.pop()
            call = replace(call, code=call.code or f"CC {extra['colour']:02d}")
        groups = {link["destination"]: link for link in links if link.get("destination")}
        if len(groups) == 1:
            dst, header = groups.popitem()
            call = replace(call, talkgroup=str(dst))
            extra.update(group=header.get("group"), parties=header.get("parties", []))
    if len(matches) != 1:
        return call, extra
    link = next(iter(matches.values()))
    extra.update({k: link[k] for k in ("colour", "group", "parties")})
    if link.get("access_restricted") is True or any(
        one.get("access_restricted") is True for one in links
    ):
        extra["access_restricted"] = True
    if not call.encrypted and link.get("service_options") is not None and "protection" not in extra:
        extra["privacy_evidence"] = _privacy_evidence(link)
        call = replace(call, encrypted=False)
    return replace(
        call,
        source=str(link["source"]),
        talkgroup=str(link["destination"]),
        slot=call.slot or link["slot"],
        code=call.code or (f"CC {link['colour']:02d}" if link["colour"] is not None else ""),
    ), extra


def _repeat_key(link):
    # Embedded voice links also carry the header label. They are not repeats
    # of a data burst. Neither a privacy indication nor a terminator can join.
    if (
        link["type"] != "voice link header"
        or link.get("kind", "data") != "data"
        or link.get("slot_type", 1) != 1
        or link.get("slot") not in (1, 2)
        or link.get("colour") is None
        or link.get("group") is None
        or link.get("source") in (None, "", 0, "0")
        or link.get("destination") in (None, "", 0, "0")
    ):
        return None
    return (
        link["slot"],
        link["colour"],
        link["source"],
        link["destination"],
        link["group"],
        link.get("service_options"),
        link.get("frame_hex"),
    )


def _header_runs(timeline):
    run = []
    previous, last = None, 0
    for sample, entry in sorted(timeline.items()):
        if entry is None or entry[1] != previous or sample - last >= RATE:
            if len(run) > 1:
                yield run
            run = []
        if entry is not None:
            index, previous = entry
            last = sample
            run.append(index)
    if len(run) > 1:
        yield run


def _combine_headers(separate, timeline, defer):
    """Extend only metadata rows, never the intervals used to attribute audio."""
    from dataclasses import replace

    merged = set()
    for run in _header_runs(timeline):
        first, fields = separate[run[0]]
        last, _ = separate[run[-1]]
        seconds = (last.sample - first.sample + round(last.seconds * RATE)) / RATE
        if defer is not None:
            # Harvest still needs individual bursts for core ownership, audio
            # joins and observation coverage. Mark the run for its writer.
            for i in run:
                separate[i][1]["_link_run"] = (defer, first.sample, len(run), seconds)
        else:
            separate[run[0]] = replace(first, seconds=seconds), fields
            merged.update(run[1:])
    return [part for i, part in enumerate(separate) if i not in merged]


def summarise_headers(events, rate):
    """Summarise complete runs after audio, coverage and range selection are final."""
    runs = {}
    output = list(events)
    for i, (kind, row) in enumerate(output):
        if kind != "calls" or "_link_run" not in row:
            continue
        row = row.copy()
        marker = tuple(row.pop("_link_run"))
        output[i] = kind, row
        if row.get("time_basis") == "link" and row.get("encrypted") and not row.get("file"):
            runs.setdefault(marker, []).append(i)
    if not runs:
        return output
    merged = set()
    for (_, _, count, seconds), indices in runs.items():
        if len(indices) != count:
            continue
        indices.sort(key=lambda i: output[i][1]["sample_offset"])
        first = output[indices[0]][1]
        if "length_samples" in first:
            # Harvest has checked each burst in PCM ticks. Report the original
            # header span, not the distance between rounded audio endpoints.
            first.update(duration_s=seconds, length_samples=round(seconds * rate))
        first["seconds"] = seconds
        merged.update(indices[1:])
    return [event for i, event in enumerate(output) if i not in merged]


def voice_calls(decoded, rows, tx, privacy=(), *, defer_until_store=None):
    """Assign each checked indication to at most one call on the recording clock.

    Pass the cut's first sample to defer summaries until the writer has finished
    with individual burst timings. Otherwise return the call list directly.
    """
    from airsweeper.listen.decoder import Call

    # Direct callers can supply timed files without going through _locate.
    # A conflict must not turn a literal zero into positive clear evidence.
    resolved = [
        corroborate(
            call,
            (row for row in rows if tx.first <= round(row[0] * RATE) < tx.stop),
            timed=True,
        )
        for call in decoded
    ]
    decoded = [one or call for one, call in zip(resolved, decoded, strict=True)]
    assigned = [[] for _ in decoded]
    separate = []
    # Every checked link and decoded call boundary interrupts a run unless
    # there is exactly one unowned, fully identified header at that sample.
    timeline = {}
    for call in decoded:
        timeline[call.sample] = None
        for start, end in _intervals(call):
            timeline[start] = timeline[end] = None

    def assign(delay, link, candidates):
        sample = round(delay * RATE)
        if not tx.first <= sample < tx.stop:
            return
        owners = [
            i
            for i, call in enumerate(candidates)
            if call.basis != "range"
            and (resolved[i] is not None or link["type"] == "privacy header" or link["protected"])
            and _can_take_link(call, sample, link)
        ]
        unique = sample not in timeline
        timeline[sample] = None
        if len(owners) == 1:
            assigned[owners[0]].append(link)
        elif link["type"] == "privacy header" or link["protected"]:
            # Only the burst is timed. Do not give it the whole carrier's duration
            # or let this metadata row compete with the WAVs for later links.
            seconds = min(0.0275, (tx.stop - sample) / RATE)
            code = f"CC {link['colour']:02d}" if link.get("colour") is not None else ""
            event = Call(
                None,
                sample,
                seconds,
                link["slot"],
                code=code,
                encrypted=_hidden_link(link),
                basis="link",
                burst=True,
            )
            if unique and not owners and (key := _repeat_key(link)):
                timeline[sample] = len(separate), key
            separate.append(_voice_metadata(event, [link]))

    def assign_embedded(delay, link, candidates):
        members = link.get("_run")
        if not members:
            assign(delay, link, candidates)
            return
        clean = {key: value for key, value in link.items() if key != "_run"}
        first = None
        owners = set()
        for at in members:
            sample = round(at * RATE)
            if not tx.first <= sample < tx.stop:
                continue
            if first is None:
                first = sample
            timeline[sample] = None
            found = [
                i
                for i, call in enumerate(candidates)
                if call.basis != "range"
                and (
                    resolved[i] is not None
                    or clean["type"] == "privacy header"
                    or clean["protected"]
                )
                and _can_take_link(call, sample, clean)
            ]
            if len(found) == 1:
                owners.add(found[0])
        if first is None:
            return
        if owners:
            for i in sorted(owners):
                assigned[i].append(clean)
            return
        # No call owns a fragment; keep one separate burst event for the run.
        assign(first / RATE, clean, [])

    # A checked clear link can supply a missing colour or destination.
    # Use it before testing any encrypted indication, in either arrival order.
    protected = []
    for delay, check, link in rows:
        if not check or link["type"] not in (
            "voice link header",
            "voice link terminator",
            "privacy header",
        ):
            continue
        if _hidden_link(link):
            protected.append((delay, link))
        else:
            assign(delay, link, decoded)
    protected.extend(privacy)
    if protected:
        candidates = [
            _voice_metadata(call, links)[0] for call, links in zip(decoded, assigned, strict=True)
        ]
        for delay, link in protected:
            assign_embedded(delay, link, candidates)
    return [
        _voice_metadata(call, links) for call, links in zip(decoded, assigned, strict=True)
    ] + _combine_headers(separate, timeline, defer_until_store)
