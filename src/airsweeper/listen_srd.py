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
            elif pair := _bidcos_ack(b, header):
                data.update(
                    type="BidCoS",
                    source=pair[0],
                    destination=pair[1],
                    parties=[{"scheme": "bidcos", "value": v, "role": "device"} for v in pair],
                )
        if start == 5:
            data.update(
                header_hex=b[:4].hex(), layout="four header octets, length, body, big-endian CRC"
            )
        yield delay, check, data
