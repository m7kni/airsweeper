"""Private AX.25 frames from a single baseband channel, AX.25 v2.2 section 3."""

from bisect import bisect_left
from collections import defaultdict

import numpy as np
from scipy import signal

from airsweeper.detectors import hdlc
from airsweeper.listen_aprs import report
from airsweeper.listen_metadata import partial_packet

NAME = "ax25"
VERSION = 8
MODES = ("ax25",)
COUNTED_MODES = frozenset(MODES)


def fields(raw: bytes, speed: int) -> dict | None:
    """Decode the checked inner frame, excluding flags, bit stuffing and FCS."""
    packet = hdlc.parse_ax25(raw)
    if not packet:
        return None
    source, destination, *path = packet.path.split(">")
    ctrl = packet.control
    kind = "I" if not ctrl & 1 else "S" if ctrl & 3 == 1 else "UI" if ctrl & 0xEF == 3 else "U"
    result = {
        "frame_hex": raw.hex(),
        "layout": "AX.25 from destination to information, FCS removed",
        "type": kind,
        "speed": speed,
        "source": source,
        "destination": destination,
        "path": path,
        "repeated": [bool(raw[20 + 7 * i] & 128) for i in range(len(path))],
        "destination_c": bool(raw[6] & 128),
        "source_c": bool(raw[13] & 128),
        "control": ctrl,
        "pid": packet.pid,
        "poll_final": bool(ctrl & 16),
        "info_hex": packet.info.hex(),
        "aprs": packet.aprs,
    }
    parsed = report(packet.info, destination) if packet.aprs else None
    if parsed:
        result["report"] = parsed
        for key in ("altitude_m", "speed_kmh", "course_deg", "measurements"):
            if key in parsed:
                result[key] = parsed[key]
        # The AX.25 destination can encode a Mic-E position or a software ID.
        # Only an addressed APRS message supplies a recipient.
        parties = [("sender", source)]
        if receiver := parsed.get("receiver"):
            parties.append(("receiver", receiver))
        parties.extend(("relay", p) for p in path)
    elif not packet.aprs:
        parties = [("sender", source)]
        # A UI destination may be a broadcast label rather than a callsign.
        if kind != "UI":
            parties.append(("receiver", destination))
        parties.extend(("relay", p) for p in path)
    else:
        parties = []
    if parties:
        result["parties"] = [
            {"scheme": "callsign", "role": role, "value": value} for role, value in parties
        ]
    if kind in ("I", "S"):
        result["receive_sequence"] = ctrl >> 5
        if kind == "I":
            result["send_sequence"] = ctrl >> 1 & 7
        else:
            result["supervisory"] = ("RR", "RNR", "REJ", "SREJ")[ctrl >> 2 & 3]
    if packet.pid == 0xF0 and packet.info.isascii():
        result["text"] = packet.info.decode("ascii")
    return result


def blocks(iq, rate):
    """Four-second centres with enough overlap for the slowest FM frame."""
    if rate < 24000 or iq.ndim != 1:
        raise ValueError("expected one packet channel at 24 kS/s or more")
    taps = signal.firwin(81, 9500, fs=rate).astype("f4")
    for start in range(0, len(iq), 4 * rate):
        left = max(start - rate // 4, 0)
        part = iq[left : start + 8 * rate]
        if part.size < rate // 80:
            continue
        z = signal.oaconvolve(part, taps, mode="same")
        hz = np.angle(z[1:] * z[:-1].conj()) * (rate / (2 * np.pi))
        yield left, start, np.clip(hz, -10000, 10000)


def distinct(hits, rate):
    """Collapse alternative symbol timings, retaining repeated transmissions."""
    last = {}
    for sample, speed, raw in sorted(hits):
        if sample - last.get(raw, -rate) < rate * 0.004:
            continue
        decoded = fields(raw, speed)
        if decoded:
            last[raw] = sample
            yield sample / rate, decoded


def check_totals(attempts, rate):
    """One verdict per opening at a given baud. A passing phase wins."""
    passed = failed = 0
    previous = {}
    for sample, speed, ok in sorted(attempts):
        first, accepted = previous.get(speed, (-rate, False))
        if sample - first >= rate * 0.004:
            first, accepted = sample, False
            failed += 1
        if ok and not accepted:
            passed += 1
            failed -= 1
            accepted = True
        previous[speed] = first, accepted
    return passed, failed


_FLAG = bytes([0, 1, 1, 1, 1, 1, 1, 0])
_FIVE = bytes([1]) * 5


def _frames(levels):
    """Like hdlc.frames, but expose the FCS verdict for addressable AX.25 frames.

    The detector drops failures. Keep the same ISO/IEC 13239 flag, stuffing
    and whole-octet rules here, without mistaking arbitrary HDLC for AX.25.
    """
    stream = b"\0" + (1 - (levels[1:] ^ levels[:-1])).tobytes()
    opening = stream.find(_FLAG)
    while opening >= 0:
        start = opening + 8
        opening = stream.find(_FLAG, opening + 1)
        if not 17 * 8 <= opening - start <= 400 * 8 * 6 // 5:
            continue
        stuffed = stream[start:opening]
        if _FIVE + b"\1" in stuffed or stuffed.endswith(_FIVE):
            continue
        bits = stuffed.replace(_FIVE + b"\0", _FIVE)
        if len(bits) % 8 or not 17 * 8 <= len(bits) <= 400 * 8:
            continue
        data = np.packbits(np.frombuffer(bits, np.uint8), bitorder="little").tobytes()
        if hdlc.parse_ax25(data[:-2]) is not None:
            yield start, data


def _hf(iq, rate):
    """SSB centred between the 1600 and 1800 Hz tones. Allow 13 s for a stuffed frame."""
    if iq.size < rate * 0.45:
        return
    # The wanted IQ is within 300 Hz of centre. Reject images before
    # reducing the sample rate and translating it to real audio.
    common = np.gcd(rate, 6000)
    down = rate // common
    taps = signal.firwin(6 * down + 1, 0.5 / down).astype("f4")
    for start in range(0, iq.size, 30 * rate):
        left = max(0, start - rate // 4)
        part = iq[left : start + 43 * rate]
        base = signal.resample_poly(part, 6000 // common, down, window=taps)
        audio = (base * np.exp(2j * np.pi * 1700 / 6000 * np.arange(base.size))).real.astype("f4")
        for bits in hdlc.afsk(audio, 6000, 300, [(0, audio.size)]):
            for at, data in _frames(bits):
                sample = left + round(at * rate / 300)
                if start <= sample < start + 30 * rate:
                    yield sample, 300, data


def _candidates(iq, rate):
    for left, start, hz in blocks(iq, rate):
        for baud in (1200, 4800, 9600):
            step = rate / baud
            if baud == 1200:
                streams = hdlc.afsk(hz, rate, baud, [(0, hz.size)])
            else:
                # The 4 s lookahead covers 1200 baud. At higher rates a
                # maximally stuffed frame needs just under 4000 bits.
                end = start - left + 4 * rate + round(4000 * step)
                values = hdlc.direct(hz[:end], step)
                streams = map(
                    hdlc.Packet9600.unscramble, hdlc.slices(values, [(0, values.size)], step)
                )
            for bits in streams:
                for at, data in _frames(bits):
                    sample = left + round(at * step)
                    if start <= sample < start + 4 * rate:
                        yield sample, baud, data
    yield from _hf(iq, rate)


def _partial_ax25(raw: bytes, speed: int) -> dict:
    packet = hdlc.parse_ax25(raw)
    fields: dict = {"type": "UI", "speed": speed}
    if packet is not None:
        source, destination, *path = packet.path.split(">")
        fields.update(
            callsigns=[source, destination, *path],
            source=source,
            destination=destination,
            path=path,
            control=packet.control,
            pid=packet.pid,
            frame_hex=raw.hex(),
            bytes=list(raw),
            info_hex=packet.info.hex(),
        )
        if packet.pid == 0xF0 and packet.info.isascii():
            fields["text"] = packet.info.decode("ascii")
    return fields


def _near_misses(hits, misses, rate):
    checked = defaultdict(list)
    for sample, speed, _ in sorted(hits):
        checked[speed].append(sample)
    last = {}
    margin = rate * 0.004
    for sample, speed, raw in sorted(misses):
        accepted = checked[speed]
        i = bisect_left(accepted, sample - margin)
        if (i < len(accepted) and accepted[i] <= sample + margin) or sample - last.get(
            speed, -rate
        ) < margin:
            continue
        last[speed] = sample
        yield (
            sample / rate,
            None,
            partial_packet(_partial_ax25(raw, speed), "check_failed"),
        )


def read_counted(iq, rate, mode="ax25", *, partials=False):
    """Return rows and FCS totals for complete frames with valid AX.25 addressing."""
    if mode not in COUNTED_MODES:
        raise ValueError("expected ax25")
    hits = []
    attempts = []
    misses = []
    for sample, speed, data in _candidates(iq, rate):
        ok = hdlc.check_passes(data)
        attempts.append((sample, speed, ok))
        if ok:
            hits.append((sample, speed, data[:-2]))
        # Require a complete UI frame with plain ASCII and no layer-3 protocol.
        # Do not parse or keep any of the payload.
        elif (
            partials
            and (packet := hdlc.parse_ax25(data[:-2]))
            and packet.control & 0xEF == 3
            and packet.pid == 0xF0
            and packet.info
            and all(32 <= byte < 127 or byte in b"\r\n\t" for byte in packet.info)
        ):
            misses.append((sample, speed, data[:-2]))
    rows = [(delay, "AX.25 FCS and addresses", item) for delay, item in distinct(hits, rate)]
    rows.extend(_near_misses(hits, misses, rate))
    rows.sort(key=lambda row: row[0])
    return rows, check_totals(attempts, rate)


def read(iq, rate, mode="ax25", *, partials=False):
    rows, _ = read_counted(iq, rate, mode, partials=partials)
    yield from rows
