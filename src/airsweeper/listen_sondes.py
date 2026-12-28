"""Read one tuned balloon via radiosonde_auto_rx's separate RS decoders.

The decoder JSON supplies GPS time, a one-second frame counter and GPS kinematics.
The RS41 frame counter wraps at 16 bits. For DFM, M10 and M20 the JSON
counter is seconds since the GPS epoch, not a raw counter from the wire.
"""

import io
import json
import math
import os
import shutil
import subprocess
import wave
from datetime import datetime
from pathlib import Path

import numpy as np
from scipy.signal import butter, resample_poly, sosfilt

from airsweeper.diagnostics import decoder_env
from airsweeper.listen_readers import ReaderError

NAME = "listen_sondes"
VERSION = 2
PROGRAMS = {
    "rs41": ("rs41mod", "--ptu2", "--jsnsubfrm1"),
    "dfm": ("dfm09mod", "-vv", "--ecc", "--dist", "--auto"),
    "m10": ("m10mod", "--ptu", "-vvv", "-d", "-3"),
    "m20": ("m20mod", "--ptu", "-vvv"),
}
MODES = tuple(PROGRAMS)
# IQ half-width and FM audio cutoff in Hz. The analogue paths in auto_rx's decode.py
# use 15 or 22 kHz RF channels and, for RS41 and DFM, 2.6 or 2 kHz audio.
# The 9.6 kbaud Meteomodem modes need wider audio to preserve their transitions.
BANDWIDTHS = {"rs41": (7500, 2600), "dfm": (7500, 2000), "m10": (11000, 6000), "m20": (11000, 6000)}
# The map's numeric position columns are single precision.
REAL_MAX = float(np.finfo(np.float32).max)
UNITS = {
    "temp": "C",
    "pressure": "hPa",
    "humidity": "%",
    "batt": "V",
    "vel_h": "m/s",
    "vel_v": "m/s",
    "heading": "deg",
    "alt": "m",
}


def records(lines, mode):
    """Keep every original JSON field, including optional calibration and auxiliary data."""
    for line in lines.splitlines():
        if not line.startswith(b"{"):
            continue
        try:
            raw = json.loads(line)
            json.dumps(raw, allow_nan=False)
        except ValueError, TypeError:
            continue
        if not isinstance(raw, dict) or not all(k in raw for k in ("id", "frame", "type")):
            continue
        if not str(raw["type"]).lower().startswith(mode) or raw.get("encrypted"):
            continue
        fields = {
            "type": mode,
            "telemetry": raw,
            "timing": "window",
            "parties": [{"scheme": "sonde", "role": "sender", "value": str(raw["id"])}],
            "measurements": [
                {"name": k, "unit": unit, "value": raw[k]}
                for k, unit in UNITS.items()
                if type(raw.get(k)) in (int, float)
            ],
        }
        lat, lon = raw.get("lat"), raw.get("lon")
        if (
            type(lat) in (int, float)
            and type(lon) in (int, float)
            and abs(lat) <= 90
            and abs(lon) <= 180
            and raw.get("sats") != 0
            and (lat or lon)
        ):
            fields.update(latitude=lat, longitude=lon, position_format=mode)
            alt, speed, heading = raw.get("alt"), raw.get("vel_h"), raw.get("heading")
            if type(alt) in (int, float) and abs(alt) <= REAL_MAX:
                fields["altitude_m"] = alt
            if type(speed) in (int, float) and 0 <= speed <= REAL_MAX / 3.6:
                fields["speed_kmh"] = speed * 3.6
            if type(heading) in (int, float) and 0 <= heading <= 360:
                fields["course_deg"] = heading % 360
        yield fields


def _gps_time(raw):
    value = raw.get("datetime")
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


def _frame_gap(previous, current, mode):
    before, after = previous["frame"], current["frame"]
    if type(before) is not int or type(after) is not int or min(before, after) < 0:
        return 0
    if mode == "rs41" and max(before, after) < 65536:
        return (after - before) % 65536
    return after - before


def _timed(rows, mode, seconds, last_sample):
    """Anchor the first report at the cut start; the decoder gives no exact sample index."""
    delay = 0.0
    previous = previous_time = None
    for fields in rows:
        current = fields["telemetry"]
        current_time = _gps_time(current)
        if previous is not None and current["id"] == previous["id"]:
            room = last_sample - delay
            gap = 0.0
            if (
                current_time is not None
                and previous_time is not None
                and current.get("ref_datetime") == previous.get("ref_datetime")
            ):
                gap = (current_time - previous_time).total_seconds()
            if not 0 < gap <= room:
                gap = _frame_gap(previous, current, mode)
            if 0 < gap <= room:
                delay += gap
        # Consumers measure the uncertainty window from the reported delay.
        fields["time_window_s"] = seconds - delay
        yield delay, fields
        previous, previous_time = current, current_time


def _lowpass(samples, rate, cutoff):
    sos = butter(4, min(cutoff, 0.45 * rate), fs=rate, output="sos").astype(np.float32)
    return sosfilt(sos, samples)


def read(iq, rate, mode):
    if len(iq) < rate // 5:
        return
    program, *flags = PROGRAMS[mode]
    executable = shutil.which(program) or str(
        Path(os.getenv("AUTORX_DIR", "/usr/share/radiosonde_auto_rx")) / program
    )
    rf_limit, audio_limit = BANDWIDTHS[mode]
    baseband = _lowpass(iq, rate, rf_limit)
    audio = np.angle(baseband[1:] * baseband[:-1].conj())
    audio = _lowpass(audio, rate, audio_limit)
    target = 96000 if mode in ("m10", "m20") else 48000
    divisor = math.gcd(rate, target)
    # Convert phase per sample to deviation, so PCM gain does not depend on the IQ rate.
    pcm = resample_poly(audio, target // divisor, rate // divisor) * (rate / (math.tau * rf_limit))
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, target, 0, "NONE", ""))
        wav.writeframes((np.clip(pcm, -1, 1) * 30000).astype("<i2").tobytes())
    try:
        output = subprocess.run(
            [executable, *flags, "--json"],
            env=decoder_env(),
            input=data.getvalue(),
            capture_output=True,
            timeout=90,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReaderError("radiosonde decoder failed") from exc
    rows = records(output.stdout, mode)
    for delay, fields in _timed(rows, mode, len(iq) / rate, (len(iq) - 1) / rate):
        yield (
            delay,
            "Hamming"
            if mode == "dfm"
            else "block CRC"
            if mode == "rs41"
            else "Meteomodem checksum",
            fields,
        )
