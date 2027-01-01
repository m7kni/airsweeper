"""Explicit LoRa frames, including RP002 inverted downlinks without a payload CRC."""

from bisect import bisect_left

import numpy as np
from scipy import ndimage

from airsweeper import lora_body, lorawan
from airsweeper.channel import percentile
from airsweeper.detectors import lora

NAME = "listen_mesh"
VERSION = 8
MODES = ("lora", "lorawan", "meshtastic", "meshcore")
MIN_SYMBOLS = 20
MIN_CHIPS = MIN_SYMBOLS << min(lora.FACTORS)
MIN_LINE_SHARE = 0.025


def read(iq, rate, mode, *, owned=None, soft=None):
    """Use all the samples for power and packet tails, but only own onsets in [start, stop)."""
    if mode not in MODES:
        raise ValueError("unknown mesh profile")
    if len(iq) < rate * 0.002:
        return
    power = ndimage.uniform_filter1d(abs(iq) ** 2, max(3, rate // 3000))
    floor = float(percentile(power, 10))
    mask = power > max(2 * floor, float(power.max()) * 1e-4)
    edges = np.flatnonzero(np.diff(mask, prepend=False, append=False)).reshape(-1, 2)
    if not edges.size:
        edges = np.array([[0, len(iq)]])
    widest = next((bw for bw in lora.BANDWIDTHS if bw <= rate), None)
    if widest is None:
        return
    shortest = (MIN_CHIPS - 1) * rate // widest + 1
    edges = edges[edges[:, 1] - edges[:, 0] >= shortest]
    first, stop = owned or (0, len(iq))
    rows = []
    fallback = _meshcore_fallback() if mode == "meshcore" and soft is None else None
    burst_headers = {}
    margin = rate // 1000
    for a, b in edges:
        # Include the neighbouring burst across a cut: the power edge and
        # the first complete chirp need not fall on the same side of it.
        if b + margin <= first or a >= stop + margin:
            continue
        burst = iq[a:b]
        minimum = 0.4 * np.mean(abs(burst) ** 2)
        options = []
        for bw in lora.BANDWIDTHS:
            if bw > rate:
                continue
            count = (len(burst) * bw + rate - 1) // rate
            if count < MIN_CHIPS:
                break  # narrower channels have even fewer chips
            x = lora._chips(burst, rate, bw, lora.LOOK_CHIPS)
            if count == len(x) and np.mean(abs(x) ** 2) < minimum:
                continue
            matches = []
            for sf in lora.FACTORS:
                if len(x) < MIN_SYMBOLS << sf:
                    break
                part = x[: lora.LOOK_SYMBOLS * (1 << sf)]
                for samples in (part, part.conj()):
                    hit = lora._preamble(samples, bw, sf)
                    if hit and hit.header:
                        matches.append((hit, samples is not part))
            # On a long carrier only a matching header needs the full
            # in-band power check. Keep the same threshold over the whole burst.
            if (
                matches
                and count > len(x)
                and np.mean(abs(lora._chips(burst, rate, bw, count)) ** 2) < minimum
            ):
                continue
            options.extend(matches)
        if not options:
            continue
        best, inverted = max(options, key=lambda pair: pair[0].share)
        header = None
        if best.factor >= 10 and best.clock:
            header = a + round(best.clock[0] * rate / best.bandwidth_hz)
        # Only a neighbour whose preamble reaches this cut can duplicate a weak onset.
        if not first <= a < stop and (header is None or header < first):
            continue
        samples = iq[a : b + round(rate / best.bandwidth_hz * 4)]
        row = _frame(samples, rate, mode, best, inverted, a, soft=soft, fallback=fallback)
        if row:
            if first <= a < stop:
                rows.append(row)
            # Header clocks identify the same packet even when the power
            # rose well before its preamble. Other packets remain eligible.
            if header is not None:
                key = (best.bandwidth_hz, best.factor, inverted)
                burst_headers.setdefault(key, []).append(header)
    # A cut may own just one sample. Use the same scan grid on both sides of it.
    seen = set()
    for start, a, best, inverted in _weak(iq, rate, first, stop):
        if not first <= start < stop or start in seen:
            continue
        headers = burst_headers.get((best.bandwidth_hz, best.factor, inverted), [])
        header = a + round(best.clock[0] * rate / best.bandwidth_hz)
        pos = bisect_left(headers, header - margin)
        if pos < len(headers) and headers[pos] <= header + margin:
            continue
        row = _frame(iq[a:], rate, mode, best, inverted, a, start=start, soft=soft)
        if row and row[2]["type"] == "PHY frame":
            seen.add(start)
            rows.append(row)
    yield from sorted(rows, key=lambda row: row[0])


def _onset(chips, header, ref):
    """Count matching chirps back from the sync word, at most one search window."""
    size = ref.size
    # Two sync symbols and a 2.25-symbol delimiter separate the repeated
    # chirps from the explicit header (Semtech SX1276 data sheet).
    end = header - 4 * size - size // 4
    count = min(lora.LOOK_SYMBOLS, end // size)
    if count < lora.CHIRPS:
        return None
    lines, power = lora._lines(chips[end - count * size : end], ref)
    same = abs(lora._apart(lines, int(lines[-1]), 2 * size)) <= 2
    gaps = np.flatnonzero(~same | (power <= MIN_LINE_SHARE))
    run = count - int(gaps[-1]) - 1 if gaps.size else count
    return end - run * size if run >= lora.CHIRPS else None


def _weak(iq, rate, first, stop):
    """Screen every third symbol for repeated lines before checking a full preamble."""
    for bw in lora.BANDWIDTHS:
        if bw > rate or len(iq) * bw < rate * (MIN_SYMBOLS << 10):
            continue
        # Only filter through the last owned onset plus the preamble and header.
        limit = (stop * bw + rate - 1) // rate
        chips = lora._chips(iq, rate, bw, limit + lora.LOOK_CHIPS)
        for sf in (10, 11, 12):
            size = 1 << sf
            stride = lora.CHIRPS // 2
            step = stride * size
            # Keep FFT arrays and full preamble probes bounded per chunk.
            chunk = lora.LOOK_SYMBOLS * size
            begin_chunk = first * bw // rate // chunk * chunk
            for base in range(begin_chunk, min(len(chips), limit), chunk):
                part = chips[base : base + chunk + 5 * step]
                if len(part) < MIN_SYMBOLS * size:
                    break
                for inverted, ref in enumerate(reversed(lora._chirps(size))):
                    lines, power = lora._lines(part, ref, stride)
                    close = abs(lora._apart(lines[1:], lines[:-1], 2 * size)) <= 2 * stride
                    strong = power > MIN_LINE_SHARE
                    pairs = np.flatnonzero(close & strong[1:] & strong[:-1])
                    for i in pairs[np.diff(pairs, prepend=-2) > 1][:4]:
                        begin = max(0, base + (int(i) - 2) * step)
                        window = chips[begin : begin + chunk]
                        hit = lora._preamble(window.conj() if inverted else window, bw, sf)
                        if hit and hit.header and hit.clock:
                            onset = _onset(chips, begin + hit.clock[0], ref)
                            if onset is not None and base <= onset < base + chunk:
                                yield (
                                    round(onset * rate / bw),
                                    round(begin * rate / bw),
                                    hit,
                                    bool(inverted),
                                )


def _meshcore_fallback():
    from airsweeper import decoder_programs, listen_bundled
    from airsweeper.listen_readers import ReaderError

    enabled = None

    def words(tones, cr):
        nonlocal enabled
        if enabled is None:
            enabled = bool(decoder_programs.find("meshcore-phy"))
        if enabled:
            try:
                return listen_bundled.soft_words(tones, cr)
            except ReaderError:
                # One failed optional tool invocation must not drop the hard-decision
                # results or cause a timeout for every remaining candidate in this cut.
                enabled = False
        return None

    return words


def _frame(samples, rate, mode, best, inverted, a, *, start=None, soft=None, fallback=None):
    if start is None:
        start = a
    bw, sf = best.bandwidth_hz, best.factor
    profile = "lora"
    if best.sync == lora.MESHTASTIC_SYNC and (bw, sf) in lora.MESHTASTIC_PRESETS:
        profile = "meshtastic"
    elif (
        best.sync == lora.MESHCORE[3]
        and (bw, sf) in lora.MESHCORE_PRESET_SET
        and (mode == "meshcore" or (bw, sf) != (250_000, 11))
    ):
        profile = "meshcore"
    elif best.sync == lora.LORAWAN_SYNC:
        profile = "lorawan"
    if mode not in ("lora", profile):
        return None
    assert best.header is not None
    length, code, flag = best.header
    if soft is not None and (mode != "meshcore" or not flag or sf != 8):
        return None
    body = lora_body.payload(samples, best, rate=rate, inverted=inverted, soft=soft)
    retry = False
    if body is None and flag and sf >= 7 and soft is None:
        body = lora_body.payload(samples, best, rate=rate, inverted=inverted, retry=True)
        retry = body is not None
    recovered = False
    if body is None and fallback is not None and flag and sf == 8:
        body = lora_body.payload(samples, best, rate=rate, inverted=inverted, soft=fallback)
        recovered = body is not None
    checked = flag and body is not None
    info = {}
    if body is not None:
        info = (
            lora_body.public(body, best.sync, profile=profile, factor=sf)
            if flag
            else lorawan.public(body, checked=False)
        )
    if recovered:
        info["decisions"] = "MeshCoreSniffer soft"
    if mode == "lorawan" and info.get("network") != "lorawan":
        return None
    if (
        checked
        and info.get("network") == "meshcore"
        and info.get("payload_type") == "advert"
        and "public_key" in info
    ):
        check = "LoRa PHY CRC-16 and Ed25519"
    elif checked:
        check = "LoRa PHY CRC-16"
    else:
        check = "LoRa explicit header parity only"
    return (
        float(start / rate),
        check,
        {
            "type": "PHY frame" if checked or info else "PHY header",
            **info,
            "profile_hint": profile,
            "bandwidth_hz": bw,
            "factor": sf,
            "sync": best.sync,
            "coding_rate": f"4/{4 + code}",
            "payload_bytes": length,
            "payload_crc_present": flag,
            "payload_checked": checked,
            "symbol_rate": bw / (1 << sf),
            "duration_s": lora_body.seconds(best, retry=retry) - (start - a) / rate,
        },
    )
