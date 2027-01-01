"""IEC 62106 RDS and RDS2 fields from redsea (windytan/redsea src/station.cc)."""

import json
import math
import re
from datetime import datetime

import numpy as np

from airsweeper.listen_bundled import run
from airsweeper.listen_readers import ReaderError

NAME = "listen_redsea"
VERSION = 2
MODES = ("rds2",)


def _service(record, fields):
    # Preserve bounded public service fields. TMC message rows do not attest
    # that their content was clear, so never copy the TMC object.
    group = record["group"]
    for source, target, limit, groups in (
        ("ps", "station_name", 8, ()),
        ("long_ps", "long_ps", 32, ("15A",)),
        ("prog_type", "programme_type", 32, ()),
        ("pty_name", "pty_name", 8, ("10A",)),
        ("country", "country", 32, ("1A",)),
        ("language", "language", 32, ("1A",)),
    ):
        name = record.get(source)
        if (
            (not groups or group in groups)
            and isinstance(name, str)
            and len(name) <= limit
            and name.isprintable()
            and name.strip()
        ):
            fields[target] = name.strip()
    if group in ("2A", "2B") and "programme_code" in fields:
        text = record.get("radiotext")
        limit = 64 if group == "2A" else 32
        if isinstance(text, str) and len(text) <= limit and text.isprintable() and text.strip():
            fields["content"] = text.strip()
        if record.get("rt_ab") in ("A", "B"):
            fields["rt_ab"] = record["rt_ab"]
    clock = record.get("clock_time")
    if (
        group == "4A"
        and isinstance(clock, str)
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00(?:Z|[+-][0-9]{2}:[0-9]{2})", clock
        )
    ):
        try:
            datetime.fromisoformat(clock)
        except ValueError:
            pass
        else:
            fields["clock_time"] = clock
    for flag in ("tp", "ta", "is_music"):
        if isinstance(record.get(flag), bool):
            fields[flag] = record[flag]
    tmc_id = record.get("tmc_id")
    if group == "1A" and type(tmc_id) is int and 0 <= tmc_id < 4096:
        fields["tmc_id"] = tmc_id
    # Alternative FM frequencies: redsea emits MHz in alt_freqs or kHz in alt_frequencies_a.
    af = set()
    frequencies = record.get("alt_freqs")
    if isinstance(frequencies, list) and len(frequencies) <= 25:
        for mhz in frequencies:
            if type(mhz) in (int, float) and 87.6 <= mhz <= 107.9:
                tenth = round(mhz * 10)
                if math.isclose(mhz * 10, tenth, rel_tol=0, abs_tol=1e-6):
                    af.add(tenth * 100)
    frequencies_khz = record.get("alt_frequencies_a")
    if isinstance(frequencies_khz, list) and len(frequencies_khz) <= 25:
        for khz in frequencies_khz:
            if type(khz) is int and 87600 <= khz <= 107900 and khz % 100 == 0:
                af.add(khz)
    if af:
        fields["af_khz"] = sorted(af)


def read(iq, rate, mode):
    """Retain measured service metadata and complete public RadioText."""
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
            except ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError:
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
            if type(size) is int and 0 <= size <= 2**32 - 1:
                fields["transfer_bytes"] = size
            yield pos / rate, None, fields
