"""Explicit LoRa headers and CRC-checked frames. A radio preset does not identify an application."""

import numpy as np
from scipy import ndimage

from airsweeper import lora_body
from airsweeper.channel import percentile
from airsweeper.detectors import lora

NAME = "listen_mesh"
VERSION = 4
MODES = ("lora", "lorawan", "meshtastic", "meshcore")
MIN_SYMBOLS = 20
MIN_CHIPS = MIN_SYMBOLS << min(lora.FACTORS)


def read(iq, rate, mode, *, owned=None):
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
    if owned is not None:
        first, stop = owned
        edges = edges[(edges[:, 0] >= first) & (edges[:, 0] < stop)]
    widest = next((bw for bw in lora.BANDWIDTHS if bw <= rate), None)
    if widest is None:
        return
    shortest = (MIN_CHIPS - 1) * rate // widest + 1
    for a, b in edges[edges[:, 1] - edges[:, 0] >= shortest]:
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
        bw, sf = best.bandwidth_hz, best.factor
        profile = "lora"
        if best.sync == lora.MESHTASTIC_SYNC and (bw, sf) in lora.MESHTASTIC_PRESETS:
            profile = "meshtastic"
        elif (bw, sf, best.sync) == lora.MESHCORE[1:]:
            profile = "meshcore"
        elif best.sync == lora.LORAWAN_SYNC:
            profile = "lorawan"
        if mode not in ("lora", profile):
            continue
        assert best.header is not None
        length, code, flag = best.header
        body = lora_body.payload(
            iq[a : b + round(rate / bw * 4)], best, rate=rate, inverted=inverted
        )
        info = lora_body.public(body, best.sync) if body is not None else {}
        if mode == "lorawan" and info.get("network") != "lorawan":
            continue
        yield (
            float(a / rate),
            "LoRa PHY CRC-16" if body is not None else "LoRa explicit header parity only",
            {
                "type": "PHY frame" if body is not None else "PHY header",
                **info,
                "profile_hint": profile,
                "bandwidth_hz": bw,
                "factor": sf,
                "sync": best.sync,
                "coding_rate": f"4/{4 + code}",
                "payload_bytes": length,
                "payload_crc_present": flag,
                "payload_checked": body is not None,
                "symbol_rate": bw / (1 << sf),
                "duration_s": lora_body.seconds(best),
            },
        )
