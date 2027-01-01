"""Iridium time and location signalling. No messaging or voice frames."""

import re

import numpy as np
from scipy.signal import resample_poly

CENTRE = 1626104167
ACCESS = "001100000011000011110011"
HEADER = "11" + "0" * 94


def baseband(iq, rate, target=1000000):
    """Move the narrow channel 100 kHz away from the extractor's DC bin."""
    from math import gcd

    factor = gcd(rate, target)
    x = resample_poly(iq, target // factor, rate // factor)
    period = target // 100000
    phase = np.exp(2j * np.pi * np.arange(period) / period).astype("c8")
    n = len(x) // period * period
    x[:n].reshape(-1, period)[:] *= phase
    x[n:] *= phase[: len(x) - n]
    return x


def candidates(bursts):
    for line in bursts.splitlines():
        if not line.startswith((b"RAW:", b"RWA:")):
            continue
        parts = line.split(maxsplit=9)
        if len(parts) != 10:
            continue
        word = parts[9].translate(None, b"[]<> ").decode("ascii", errors="replace")
        if len(word) < 888 or set(word) - {"0", "1"}:
            continue
        if line.startswith(b"RAW:"):
            word = "".join(b + a for a, b in zip(word[::2], word[1::2], strict=False))
        if word.startswith(ACCESS + HEADER):
            yield line + b"\n"


def fields(item):
    """Keep the public time-frame fields that the toolkit's PRS parser checked."""
    # The toolkit verifies the access word and header again, then checks the
    # version, plane and PRS sequences. Labels come from its itl.map_sat.
    version, plane, symbols = (item.get(k) for k in ("itl_version", "plane", "symbols"))
    sat, mt, seq = (item.get(k) for k in ("sat", "mt", "msg"))
    if (
        type(version) is not int
        or version not in (1, 2)
        or type(plane) is not int
        or not 1 <= plane <= 6
        or type(symbols) is not int
        or symbols < 444
        or type(item.get("fixederrs")) is not int
        or item["fixederrs"] != 0
        or type(item.get("uplink")) is not int
        or item["uplink"] != 0
        or not isinstance(seq, list)
        or len(seq) != 3
        or not all(type(v) is int and 0 <= v < 128 for v in seq)
        or not isinstance(sat, str)
        or not re.fullmatch(r"S(?:0[1-9]|1[01])|R0[1-3]|---", sat)
        or not isinstance(mt, str)
        or not re.fullmatch(r"[MN]0[1-8]|SSS|[01][0-9]{2}", mt)
    ):
        return None
    return {k: item[k] for k in ("itl_version", "plane", "sat", "mt", "msg")}
