"""Private VHF ACARS blocks (ARINC 618), with a subset of ARINC 620 reports.

The sweep reader flattens control characters and drops offsets. Keep those here:
NAK, STX and ETB distinguish acknowledgements, text and unfinished reports.
"""

import re

import numpy as np
from scipy import ndimage, signal

from airsweeper.detectors import aviation as air
from airsweeper.listen_metadata import partial_packet

NAME = "listen_acars"
VERSION = 7
MODES = ("acars",)
COUNTED_MODES = frozenset(MODES)
CHECK = "ARINC 618 odd parity and CRC-16/KERMIT"

# Only recognise an explicit POS prefix and degrees and decimal minutes. Other
# airline layouts stay as text, as do coordinates mentioned in free prose.
_POS = re.compile(r"(?:#M1B)?POS([NS])(\d{2})(\d{2}\.\d{1,3})([EW])(\d{3})(\d{2}\.\d{1,3})(?:,|$)")


def _report(label: str, text: str) -> dict:
    if label == "Q1" and re.fullmatch(r"[A-Z]{4}\d{16}[A-Z]{4}", text):
        times = [text[i : i + 4] for i in range(4, 20, 4)]
        if all(t[:2] < "24" and t[2:] < "60" for t in times):
            return {"oooi": dict(zip(("out", "off", "on", "in"), times, strict=True))}
    if label not in ("16", "H1") or not (match := _POS.match(text)):
        return {}
    ns, lat, lm, ew, lon, om = match.groups()
    latitude = int(lat) + float(lm) / 60
    longitude = int(lon) + float(om) / 60
    if float(lm) >= 60 or float(om) >= 60 or latitude > 90 or longitude > 180:
        return {}
    return {
        "position_format": "acars",
        "latitude": -latitude if ns == "S" else latitude,
        "longitude": -longitude if ew == "W" else longitude,
    }


def fields(frame: bytes, *, partials=False) -> dict | None:
    """Check a block from mode through both BCS octets before exposing private fields."""
    return _fields(frame, None, partials=partials)


def _fields(frame, counts, *, partials=False):
    block = frame[:-2]
    if not air.ACARS_SHORTEST <= len(block) <= air.ACARS_LONGEST + 1:
        return None
    parity = all(c.bit_count() % 2 for c in block)
    failed = not parity or air._reflected_crc(frame, 0) != 0
    if counts is not None:
        counts[int(failed)] += 1
    if failed and (not partials or not parity):
        return None
    data = bytes(c & 127 for c in block).decode("ascii")
    if data[-1] not in "\x03\x17" or (len(data) > 13 and data[12] != "\x02"):
        return None
    mode, address, ack, label, bid = data[0], data[1:8], data[8], data[9:11], data[11]
    if label == "SQ":
        # ARINC 618 ground station squitter: no addressed aircraft or block
        # number. Check the ARINC 620 version, provider and station fields,
        # but do not keep the station identity or position, even as raw bytes.
        if (
            failed
            or mode != "2"
            or address not in (".......", "\0" * 7)
            or ack != "\x15"
            or bid != "\0"
            or not re.fullmatch(r"\x020[0-9]X[A-Z][A-Z0-9]{7}[ -~]*\x03", data[12:])
        ):
            return None
        return {
            "mode": mode,
            "label": label,
            "direction": "uplink",
            "ack": "NAK",
            "more": False,
            "parties": [],
        }
    if not mode.isalnum() or not bid.isalnum() or not (ack.isalnum() or ack == "\x15"):
        return None
    tail = address.lstrip(".")
    if not re.fullmatch(r"[A-Z0-9-]+", tail) or not (label.isprintable() or label == "_\x7f"):
        return None
    down = bid.isdigit()
    if failed:
        # Only recognise defined clear downlink layouts with complete framing.
        # Odd parity corroborates the header; a bad BCS cannot certify any text,
        # registration, location or embedded application.
        content = data[13:-1]
        if not down or data[-1] != "\x03" or not re.match(r"[A-Z0-9]{4}[A-Z0-9 ]{6}", content):
            return None
        body = content[10:]
        if (label in ("16", "H1") and _POS.match(body)) or (
            label == "Q1" and re.fullmatch(r"[A-Z]{4}\d{16}[A-Z]{4}", body)
        ):
            return partial_packet({"label": label, "direction": "downlink"}, "check_failed")
        return None
    role = "sender" if down else "receiver"
    parties = [{"role": role, "scheme": "registration", "value": tail}]
    result: dict = {
        "frame_hex": frame.hex(),
        "layout": "ARINC 618 mode through BCS, including parity",
        "mode": mode,
        "registration": tail,
        "direction": "downlink" if down else "uplink",
        "ack": "NAK" if ack == "\x15" else ack,
        "label": label,
        "block_id": bid,
        "more": data[-1] == "\x17",
        "parties": parties,
    }
    text = data[13:-1]
    if down and re.match(r"[A-Z0-9]{4}[A-Z0-9 ]{6}", text):
        result["message_number"] = text[:4]
        flight = text[4:10].strip()
        if flight:
            result["flight_id"] = flight
            parties.append({"role": role, "scheme": "flight", "value": flight})
        text = text[10:]
        if not result["more"]:
            result.update(_report(label, text))
    if text:
        result["text"] = text.replace("\0", "\ufffd")
    return result


def enrich(item, check, mode):
    """Attach checked application fields without relying on the optional helper."""
    from airsweeper import listen_acars_apps

    # The enclosing AVLC bytes can carry the same opaque text as the
    # inner block. Keep only the checked link metadata even without a helper.
    hint = listen_acars_apps.application_hint(item) if mode == "vdl2" else None
    app, opaque = listen_acars_apps.packet_application(item)
    if (
        (mode == "vdl2" and item.get("more"))
        or hint in ("ohma", "miam")
        or opaque
        or (app and app["application"] in ("ohma", "miam"))
    ):
        for key in ("text", "frame_hex", "layout"):
            item.pop(key, None)
    elif hint == "arinc622" and app is None:
        item.pop("frame_hex", None)
    if app is None:
        return check
    item.update(app)
    if app["application"] == "adsc" and (fix := listen_acars_apps.adsc_fix(app["arinc622"])):
        item.update(fix, position_format=mode)
    return check + " and ARINC 622 CRC" if "arinc622" in app else check


def _block(base, phase, known):
    # As in the sweep demodulator, sample the half-sine matched filter a
    # quarter turn further round each bit and track residual phase in groups.
    sps = air.ACARS_SPS
    wave = np.cos(np.pi * np.arange(-sps, sps + 1) / (2 * sps))
    soft = np.convolve(base, wave, mode="same")[2 * sps :: sps]
    soft *= np.exp(-1j * (phase + np.pi / 2 * (known + np.arange(soft.size))))
    for start in range(0, soft.size, 24):
        part = soft[start : start + 24]
        soft[start:] *= np.exp(-1j * np.angle(np.sum(part * np.sign(part.real))))
    raw = np.packbits(soft.real[: soft.size // 8 * 8] > 0, bitorder="little").tobytes()
    for i, byte in enumerate(raw):
        if byte in air.ACARS_ENDS:
            return raw[: i + 3] if len(raw) >= i + 3 else None
    return None


def _window(iq, rate):
    ref, known = air._acars_reference()
    fs, sps = air.ACARS_RATE, air.ACARS_SPS
    if len(iq) * fs < 2 * len(ref) * rate:
        return
    audio = signal.resample_poly(np.abs(iq), *air._ratio(fs, rate))
    audio -= ndimage.uniform_filter1d(audio, fs // 100)
    mixed = audio * np.exp(-2j * np.pi * (1800 / fs * np.arange(audio.size) % 1))
    base = signal.oaconvolve(mixed, signal.firwin(65, 1700, fs=fs), mode="same")
    match = signal.oaconvolve(base, ref[::-1].conj(), mode="valid")
    power = signal.oaconvolve(np.abs(base) ** 2, np.ones(len(ref)), mode="valid")
    floor = 1e-3 * np.mean(np.abs(base) ** 2) * len(ref) + 1e-20
    score = np.abs(match) / np.sqrt(np.maximum(power, floor) * len(ref))
    for place in air._peaks(score, air.Acars.TRY, fs // 20, len(score)):
        first = place + (known - 2) * sps
        stop = first + (8 * (air.ACARS_LONGEST + 3) + 2) * sps
        frame = _block(base[first:stop], np.angle(match[place]), known)
        if frame is not None:
            yield place / fs, frame


def read(iq, rate, mode, *, applications=True, partials=False):
    """Yield checked events at the sweep synchroniser's pre-key offset in seconds."""
    yield from _events(iq, rate, mode, None, applications=applications, partials=partials)


def read_counted(iq, rate, mode, **options):
    """Count one parity and BCS verdict per complete owned block, before field checks."""
    counts = [0, 0]
    rows = list(_events(iq, rate, mode, counts, **options))
    return rows, (counts[0], counts[1])


def _events(iq, rate, mode, counts, *, applications=True, partials=False):
    if mode not in MODES or rate < 12000 or iq.ndim != 1:
        raise ValueError("expected one ACARS channel at 12 kS/s or above")
    # One second covers even the longest block. Own each pre-key once.
    for start in range(0, len(iq), 4 * rate):
        left = max(0, start - rate // 4)
        for delay, frame in _window(iq[left : start + 5 * rate], rate):
            offset = left / rate + delay
            if start / rate <= offset < start / rate + 4:
                item = _fields(frame, counts, partials=partials)
                if item is not None:
                    check = (
                        None
                        if "partial_decode" in item
                        else (enrich(item, CHECK, mode) if applications else CHECK)
                    )
                    yield offset, check, item
