"""MPT 1327 (1997), sections 3.2, 5 and 7. MPT 1343 (1997) section 11.5.5.4.5."""

import re
from collections.abc import Iterator

import numpy as np
from scipy import signal

from airsweeper.detectors.trunking import _mpt_passes

NAME = "mpt"
VERSION = 8
MODES = ("mpt",)
ALLI = 8191
IPFIXI = 8189
ALOHA = ("ALH", "ALHS", "ALHD", "ALHE", "ALHR", "ALHX", "ALHF", "reserved")
ACK = ("ACK", "ACKI", "ACKQ", "ACKX", "ACKV", "ACKE", "ACKT", "ACKB")
MISC = ("MARK", "MAINT", "CLEAR", "MOVE", "BCAST", "reserved", "reserved", "reserved")
REQUEST = ("RQS", "spare", "RQX", "RQT", "RQE", "RQR", "RQQ", "RQC")
AHOY = ("AHY", "spare", "AHYX", "reserved", "reserved", "AHYP", "AHYQ", "AHYC")


# MPT 1327 tables 7-1 and 7-2. Zero does not start a new access frame.
FRAME_SLOTS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 19, 25, 32)
WAIT_SLOTS = (0, 1, 2, 3, 4, 5, 10, 15)
INVITATIONS = (
    "any single word",
    "except standard data",
    "except simple calls",
    "emergency only",
    "registration or emergency",
    "except registration",
    "fall-back",
    "reserved",
)
BROADCASTS = (
    "announce control channel",
    "withdraw control channel",
    "call maintenance",
    "registration",
    "adjacent control channel",
    "vote now",
)
MAINTENANCE = (
    "pressel on",
    "pressel off",
    "periodic",
    "disconnect",
    "custom",
    "reserved",
    "clear invalid call label",
    "disable transmission",
)
# Section 5.3 groups jobs by transmitter. The two ambiguous pairs need direction.
JOBS = (
    "DACK+DAL",
    "DACK+DALG",
    "DACK+DALN",
    "DACK+GO",
    "DACKZ",
    "DACKD",
    "reserved",
    "spare",
    "DAHY",
    "reserved",
    "DRQG",
    "reserved",
    None,
    "reserved",
    None,
    "RLA",
)


def _broadcast(row: dict) -> None:
    """The named system need not be the transmitter. MPT 1343 reuses spare bits."""
    code = row["parameters"] >> 15
    args = row["arguments"]
    row.update(sysdef=code, broadcast_system=row["parameters"] & 32767)
    if code >= len(BROADCASTS):
        row["broadcast"] = "reserved" if code < 16 else "custom"
        return
    row["broadcast"] = BROADCASTS[code]
    if code == 2:
        periodic = not (args & (1 << 17))
        row.update(
            periodic_maintenance=periodic,
            pressel_on_required=not (args & (1 << 11)),
            individual_maintenance_address=bool(args & (1 << 10)),
            reserved=args >> 8 & 3,
            spare=args & 255,
        )
        if periodic:
            row["maintenance_interval_s"] = args >> 12 & 31
        limit = args & 255
        if limit in (0, 255):
            row["mpt1343"] = {"call_limit": "configured" if limit == 0 else "unlimited"}
        else:
            row["mpt1343"] = {"call_limit_s": 60 * (limit + 4) if limit < 10 else limit}
    elif code == 3:
        row.update(reserved=args >> 14, spare=args & 16383)
        row["mpt1343"] = {
            "registration_records": (args >> 12 & 3) or None,
            "registration_mode": "temporary" if args & (1 << 11) else "normal",
            "spare": args >> 6 & 31,
            "reserved": args & 63,
        }
    else:
        row.update(control_channel=args >> 8, spare=args >> 6 & 3)
        if code in (4, 5):
            row.update(adjacent_site=(args & 15) or None, reserved=args >> 4 & 3)
        else:
            row["reserved"] = args & 63
        if code != 1:
            row["mpt1343"] = {"time_sharing_possible": bool(args & 128)}


def _miscellaneous(row: dict, fn: int) -> None:
    row["message"] = MISC[fn]
    head, args = row["parameters"], row["arguments"]
    if fn == 0:
        row.update(
            channel_low=head >> 16, marker_a=head >> 15 & 1, system=head & 32767, marker_b=args
        )
    elif fn == 1:
        row.update(
            prefix=head >> 13,
            ident1=head & 8191,
            channel=args >> 8,
            operation=MAINTENANCE[args >> 5 & 7],
            reserved=args & 31,
        )
    elif fn == 2:
        row.update(
            channel=head >> 10,
            control_channel=head & 1023,
            reserved=args >> 14,
            spare=args >> 12 & 3,
            reversals=args & 4095,
        )
    elif fn == 3:
        row.update(
            prefix=head >> 13,
            ident1=head & 8191,
            control_channel=args >> 8,
            qualifier_bits=args >> 3 & 31,
            reserved=args >> 1 & 3,
            spare=args & 1,
        )
    elif fn == 4:
        _broadcast(row)


def _standard_data(row: dict) -> None:
    """Section 5.8. Retain the whole body even for a reserved job."""
    head, body = row["parameters"], row["body"]
    if row["kind"]:
        task = body >> 21
        row.update(
            task=task,
            message="SITH" if task else "SACK",
            transaction=head >> 10,
            item_number=body & 1,
        )
        if task:
            group = bool(body & (1 << 20))
            row.update(
                group_fragment=group,
                more=bool(body & (1 << 19)),
                last_bit=body >> 13 & 63,
                fragment_words=body >> 5 & 255 if group else body >> 7 & 63,
            )
        else:
            row["appended"] = bool(body & 2)
        return
    job = body >> 18
    row["job"] = job
    if job in (12, 14):
        row.update(
            outbound_message="DAHYZ" if job == 12 else "DAHYX",
            inbound_message="DRQZ" if job == 12 else "DRQX",
        )
    else:
        row["message"] = JOBS[job]
    if job <= 3:
        row.update(
            ack_transaction=head >> 10,
            reply_transaction=head & 1023,
            positive=bool(body & (1 << 14)),
            next_transmit_words=body >> 1 & 63,
            item_number=body & 1,
        )
        if job == 3:
            row["next_receive_words"] = body >> 7 & 63
        else:
            row.update(wait_frames=body >> 15 & 7, data_aloha=body >> 7 & 31)
    elif job in (4, 12):
        row.update(transaction=head >> 10, expedited_type=body >> 15 & 7, cause=body & 255)
    elif job in (5, 14):
        row["transaction"] = body & 1023
        row["reason" if job == 5 else "close_type"] = body >> 10 & 7
    elif job in (8, 10, 15):
        row["transaction"] = head >> 10


def _address(row: dict, d: int) -> None:
    category = row["category"]
    row["arguments"] = d & 0x7FFFFF
    if category not in (1, 2, 5):
        row["message"] = "spare" if category in (3, 4) else "reserved"
        return
    kind, body = d >> 22 & 1, d & 0x3FFFFF
    row.update(kind=kind, body=body)
    if category == 5:
        _standard_data(row)
    elif category == 1:
        if kind:
            row.update(
                message="HEAD",
                data_words=1 + (body >> 20),
                prefix=d >> 40 & 127,
                ident1=d >> 27 & 8191,
                prefix2=body >> 13 & 127,
                ident2=body & 8191,
            )
        else:
            row.update(outbound_message="SAMO", inbound_message="SAMIU" if body >> 21 else "SAMIS")
            if not body >> 21:
                row["inbound_descriptor"] = body >> 18 & 7
    else:
        row.update(prefix=d >> 40 & 127, ident1=d >> 27 & 8191)
        if kind:
            row.update(
                outbound_message="AHYD",
                inbound_message="RQD",
                port=body >> 19,
                ident2=body >> 5 & 8191,
                emergency=bool(body & 2),
            )
        else:
            row.update(
                outbound_message="GTT",
                inbound_message="DRUGI",
                transaction=body & 1023,
                outbound_channel=body >> 12,
                inbound_receive_words=body >> 16,
                inbound_transmit_words=body >> 10 & 63,
            )


def _user_ident(ident: int) -> bool:
    # Section 4: zero is dummy, and larger idents are reserved or special.
    return 1 <= ident <= 8100


def _party(prefix: int, ident: int, kind: str, role: str) -> dict:
    return {"scheme": f"mpt-{kind}", "role": role, "value": f"{prefix}/{ident}"}


def _caller(row: dict) -> list[dict]:
    if _user_ident(row["ident2"]):
        return [_party(row["prefix"], row["ident2"], "radio", "sender")]
    return []


def _diversion(row: dict, samples: np.ndarray) -> None:
    """Section 5.5.2: an interprefix ACKT extension distinguishes groups and radios."""
    parties = _caller(row)
    if samples.size == 64:
        word = int.from_bytes(np.packbits(samples), "big")
        data = word >> 16
        ident = data & 8191
        if data >> 21 == 0 and _user_ident(ident) and _mpt_passes(word):
            prefix = data >> 13 & 127
            group = bool(data >> 20 & 1)
            parties.append(
                _party(
                    prefix, ident, "group" if group else "radio", "group" if group else "receiver"
                )
            )
    if parties:
        row["parties"] = parties


def mpt_word(word: int, traffic: bool) -> dict | None:
    if not 0 <= word < 1 << 64 or not _mpt_passes(word):
        return None
    d = word >> 16
    row = {
        "frame_hex": word.to_bytes(8, "big").hex(),
        "layout": "48 information bits, BCH15 and even parity",
        "variant": "traffic" if traffic else "control",
    }
    if d >> 47 == 0:
        data = d & ((1 << 47) - 1)
        row.update(type="data", data=data, data_hex=data.to_bytes(6, "big").hex())
        # Section 5.1. The completion sequence makes the check bits double as sync.
        if word & 0xFFFFFFFF == (0xAAAA3B28 if traffic else 0xAAAAC4D7):
            row.update(message="DCSC" if traffic else "CCSC", system=word >> 48)
    elif d >> 26 & 1 == 0:
        row.update(
            type="GTC",
            prefix=d >> 40 & 127,
            ident1=d >> 27 & 8191,
            data_call=bool(d >> 25 & 1),
            channel=d >> 15 & 1023,
            ident2=d >> 2 & 8191,
            n=d & 3,
            frame_slots=(0, 1, 3, 6)[d & 3],
        )
        parties = _caller(row)
        # GTC has no bit to distinguish an ordinary called group from a radio.
        # Only the system-wide all-call is explicit, and it has no prefix.
        if row["ident1"] == ALLI:
            parties.append({"scheme": "mpt-group", "role": "group", "value": str(ALLI)})
        if parties:
            row["parties"] = parties
    else:
        category = d >> 23 & 7
        row.update(type="address", parameters=d >> 27 & 0xFFFFF, category=category)
        if category == 0:
            row.update(
                type=("aloha", "acknowledgement", "request or ahoy", "miscellaneous")[d >> 21 & 3],
                function=d >> 18 & 7,
                arguments=d & 0x3FFFF,
            )
            kind = d >> 21 & 3
            fn = d >> 18 & 7
            if kind in (0, 1, 2):
                row.update(prefix=d >> 40 & 127, ident1=d >> 27 & 8191)
            if kind == 0:
                row.update(
                    message=ALOHA[fn],
                    invitation=INVITATIONS[fn],
                    wait_slots=WAIT_SLOTS[d >> 11 & 7],
                    frame_slots=FRAME_SLOTS[d & 15],
                    channel_low=d >> 14 & 15,
                    wait=d >> 11 & 7,
                    reserved=d >> 9 & 3,
                    qualifier_bits=d >> 4 & 31,
                    n=d & 15,
                )
            elif kind == 1:
                row.update(message=ACK[fn], ident2=d >> 5 & 8191, qualifier=d >> 4 & 1, n=d & 15)
            elif kind == 2:
                # Direction is not part of a single isolated word.
                row.update(request=REQUEST[fn], ahoy=AHOY[fn])
            else:
                _miscellaneous(row, fn)
        else:
            _address(row, d)
    return row


def _appended(samples: np.ndarray, count: int, traffic: bool) -> list[int]:
    """Read the exact number of contiguous checked data words. Do not cross a sync."""
    if len(samples) != count * 64:
        return []
    payload = []
    for octets in np.packbits(samples).reshape(-1, 8):
        row = mpt_word(int.from_bytes(octets), traffic)
        if not row or row["type"] != "data" or "message" in row:
            return []
        payload.append(row["data"])
    return payload


def _short_text(words: list[int]) -> tuple[str, str] | None:
    """MPT 1343 short data in one to four words: ASCII (GFI 3) or BCD (GFI 1)."""
    # First word: STF (1), GFI (3), initial (1), one unused bit, then 41 data bits.
    # Subsequent words exclude the leading slot-access or segment-control bits.
    if not 1 <= len(words) <= 4:
        return None
    first = words[0]
    if first >> 46 & 1 != 1 or first >> 42 & 1 != 1 or first >> 41 & 1:
        return None
    gfi = first >> 43 & 7
    value = first & ((1 << 41) - 1)
    size = 41
    for word in words[1:]:
        value = value << 46 | (word & ((1 << 46) - 1))
        size += 46
    if gfi == 3:
        count = size // 7
        text = bytes(value >> (size - 7 * (i + 1)) & 127 for i in range(count)).rstrip(b"\0")
        if text and all(char in (9, 10, 13) or 32 <= char < 127 for char in text):
            return text.decode("ascii"), "mpt1343-ascii"
        return None
    if gfi == 1:
        count = size // 4
        table = "0123456789 *#"
        digits = []
        for i in range(count):
            nibble = value >> (size - 4 * (i + 1)) & 15
            digits.append(table[nibble] if nibble < len(table) else "?")
        text = "".join(digits).rstrip(" ")
        if text:
            return text, "mpt1343-bcd"
        return None
    return None


def _status_ahoy(row: dict, samples: np.ndarray) -> None:
    """MPT 1327 Status Ahoy, including the checked interprefix address."""
    row["status"] = row["arguments"] & 31
    caller = row["arguments"] >> 5 & 8191
    prefix = row["prefix"]
    parties = []
    if _user_ident(row["ident1"]):
        parties.append(_party(prefix, row["ident1"], "radio", "receiver"))
    if caller == IPFIXI:
        words = _appended(samples[:64], 1, False)
        if words and words[0] >> 20 == 0 and _user_ident(words[0] & 8191):
            prefix, caller = words[0] >> 13, words[0] & 8191
            row["assembled_words"] = 1
    if _user_ident(caller):
        parties.append(_party(prefix, caller, "radio", "sender"))
    if parties:
        row["parties"] = parties


def _sith_end(row: dict, samples: np.ndarray, traffic: bool) -> None:
    # MPT 1327 section 17. In the no-HADT form the tail is a marker bit
    # followed by zeros. Retain the checked fragment bytes and text.
    count, last = row["fragment_words"], row["last_bit"]
    if count == 0:
        if 12 <= last <= 20 and row["parameters"] & ((1 << (21 - last)) - 1) == 1 << (20 - last):
            row["assembled_words"] = 0
        return
    if count > 62 or not (words := _appended(samples[: count * 64], count, traffic)):
        return
    tail = words[-1]
    # If the last bit occupied the preceding data field, the marker spilled.
    spilled = ((last == 48 and count > 1) or (last == 21 and count == 1)) and tail == 1 << 46
    inline = 2 <= last <= 47 and tail & ((1 << (48 - last)) - 1) == 1 << (47 - last)
    if spilled or inline:
        row["assembled_words"] = count
        row["data_hex"] = "".join(word.to_bytes(6, "big").hex() for word in words)
        if spilled:
            cleaned = [*words[:-1], 0]
        else:
            cleaned = [*words[:-1], words[-1] & ~((1 << (48 - last)) - 1)]
        if decoded := _short_text(cleaned):
            row["text"], row["encoding"] = decoded


def _assemble(row: dict, samples: np.ndarray, traffic: bool) -> None:
    message = row.get("message")
    if message == "HEAD" and not traffic:
        if words := _appended(samples[: row["data_words"] * 64], row["data_words"], traffic):
            row["assembled_words"] = len(words)
            row["data_hex"] = "".join(word.to_bytes(6, "big").hex() for word in words)
            if decoded := _short_text(words):
                row["text"], row["encoding"] = decoded
    elif message == "SITH":
        _sith_end(row, samples, traffic)
    elif message == "AHYQ" and not traffic:
        _status_ahoy(row, samples)


def mpt(iq: np.ndarray, fs: int) -> Iterator[tuple[float, dict]]:
    if len(iq) < fs / 16:
        return
    z = signal.resample_poly(iq, 12000, fs)
    fm = np.angle(z[1:] * z[:-1].conj())
    fm -= fm.mean()
    t = np.arange(10) / 12000
    one, zero = [
        abs(np.convolve(fm, np.exp(2j * np.pi * f * t).astype("c8"), "same")) for f in (1200, 1800)
    ]
    hard = (one > zero).astype("u1")
    sync = np.unpackbits(np.array([0xC4, 0xD7], "u1"))
    hits = []
    for phase in range(10):
        bits = hard[phase::10].tobytes()
        for traffic, pat in ((False, sync), (True, 1 - sync)):
            for match in re.finditer(pat.tobytes(), bits):
                i = match.start() * 10 + phase
                if i + 790 >= len(hard):
                    continue
                word = int.from_bytes(np.packbits(hard[i + 160 : i + 800 : 10]), "big")
                row = mpt_word(word, traffic)
                if row:
                    if (
                        not traffic
                        and row.get("message") == "ACKT"
                        and row["qualifier"] == 0
                        and row["ident1"] == IPFIXI
                    ):
                        _diversion(row, hard[i + 800 : i + 1440 : 10])
                    if i >= 480:
                        previous = int.from_bytes(np.packbits(hard[i - 480 : i + 160 : 10]), "big")
                        system = mpt_word(previous, traffic)
                        if system and system.get("message") in ("CCSC", "DCSC"):
                            row["system_word"] = system["message"]
                            row["data_system" if traffic else "control_system"] = system["system"]
                            row["system_word_hex"] = f"{previous:016x}"
                            # A checked system word immediately before this address establishes
                            # the controller direction. A sync pattern alone cannot do that.
                            if "outbound_message" in row:
                                row["message"] = row["outbound_message"]
                            elif "ahoy" in row:
                                row["message"] = row["ahoy"]
                            elif row["type"] == "acknowledgement":
                                row["frame_slots"] = FRAME_SLOTS[row["n"]]
                    conf = float(np.mean(abs(one[i : i + 800 : 10] - zero[i : i + 800 : 10])))
                    hits.append((i, conf, row))
    hits.sort(key=lambda v: v[0])
    last = -10
    for j, (i, _, _) in enumerate(hits):
        if i - last < 10:
            continue
        last = i
        at, _, result = max((v for v in hits[j : j + 10] if v[0] < i + 10), key=lambda v: v[1])
        if result.get("system_word") and result.get("message") in ("HEAD", "SITH", "AHYQ"):
            _assemble(
                result, hard[at + 800 : at + 800 + 62 * 640 : 10], result["variant"] == "traffic"
            )
        yield at / 12000, result


def read(iq, rate, mode="mpt"):
    """One owning window per sync, with room for the longest standard-data fragment."""
    if mode not in MODES or rate <= 0:
        raise ValueError("expected mpt and positive sample rate")
    for start in range(0, len(iq), 4 * rate):
        before = min(start, rate // 2)
        for when, item in mpt(iq[start - before : start + 8 * rate], rate):
            if before / rate <= when < 4 + before / rate:
                yield when + (start - before) / rate, "MPT BCH and parity", item
