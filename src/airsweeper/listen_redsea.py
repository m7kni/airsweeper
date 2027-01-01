"""IEC 62106 RDS and RDS2 group metadata only. No RadioText, audio or files."""

import json
import math
import re

import numpy as np

from airsweeper.listen_bundled import run
from airsweeper.listen_readers import ReaderError

NAME = "listen_redsea"
VERSION = 1
MODES = ("rds2",)


def _service(record, fields):
    # Redsea emits the assembled short PS and the programme type label. Do not
    # retain RadioText, open data applications, TMC payloads or transfer data.
    for source, target, limit in (("ps", "station_name", 8), ("prog_type", "programme_type", 32)):
        name = record.get(source)
        if isinstance(name, str) and 0 < len(name) <= limit and name.isprintable() and name.strip():
            fields[target] = name.strip()
    # Alternative FM frequencies are in MHz. Retain only the VHF AF raster
    # and use kHz, as the built-in RDS reader does.
    frequencies = record.get("alt_freqs")
    if isinstance(frequencies, list) and len(frequencies) <= 25:
        af = set()
        for mhz in frequencies:
            if type(mhz) in (int, float) and 87.6 <= mhz <= 107.9:
                tenth = round(mhz * 10)
                if math.isclose(mhz * 10, tenth, rel_tol=0, abs_tol=1e-6):
                    af.add(tenth * 100)
        if af:
            fields["af_khz"] = sorted(af)


def read(iq, rate, mode):
    """Retain measured service and group metadata, never message data."""
    if mode not in MODES or rate < 200000:
        raise ValueError("expected a wide FM multiplex channel")
    step = 20 * rate
    for first in range(0, len(iq), step):
        # Give redsea a second to regain block sync at each internal cut.
        start = max(0, first - rate)
        x = iq[start : first + step + rate]
        if len(x) < 2:
            continue
        pcm = (np.angle(x[1:] * x[:-1].conj()) * 10000).astype("<i2")
        output = run(
            ["redsea", "--input", "mpx", "-r", str(rate), "--streams", "--time-from-start"],
            pcm.tobytes(),
        )
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                stream = record["stream"]
                # The final group flushed at EOF has no time. Own it only
                # on the last cut, at the last retained sample.
                offset = float(record.get("time_from_start", (len(x) - 1) / rate))
                if (
                    type(stream) is not int
                    or not 0 <= stream <= 3
                    or not math.isfinite(offset)
                    or abs(offset) > 24
                ):
                    raise ValueError
                size = record.get("rft", {}).get("file_info", {}).get("size")
            except ValueError, KeyError, AttributeError, TypeError, OverflowError:
                raise ReaderError("invalid redsea group") from None
            pos = start + round(offset * rate)
            if not first <= pos < min(first + step, len(iq)):
                continue
            group = record.get("group")
            if not isinstance(group, str) or not re.fullmatch(r"(?:[0-9]|1[0-5])[AB]|C", group):
                continue
            fields = {
                "type": mode,
                "stream": stream,
                "group": group,
                "certainty": "measured",
                "timing": "window",
            }
            pi = record.get("pi")
            if isinstance(pi, str) and re.fullmatch(r"0x[\da-fA-F]{4}", pi):
                fields["programme_code"] = pi
            if stream == 0 and group != "C":
                _service(record, fields)
            if type(size) is int and size >= 0:
                fields["transfer_bytes"] = size
            yield pos / rate, None, fields
