"""Private sensor readings and unchecked thermometer observations.

The pulse layouts follow rtl_433 src/devices/nexus.c, infactory.c and
eurochron.c. Timing tolerances and receiver bandwidths are local choices.
"""

import inspect
import json
import subprocess
from bisect import bisect_right

import numpy as np
from scipy import ndimage, signal

from airsweeper import listen_tones
from airsweeper.channel import percentile
from airsweeper.detectors import sensors
from airsweeper.diagnostics import decoder_env, run_program
from airsweeper.listen_bursts import spans
from airsweeper.listen_metadata import partial_packet
from airsweeper.listen_readers import ReaderError
from airsweeper.listen_srd import frames

NAME = "listen_sensors"
VERSION = 16
MODES = ("toyota-tpms", "sensor-rtl433", "tyre-rtl433", "telemetry-crc8", "eurochron")
UNITS = {
    "C": "°C",
    "F": "°F",
    "kPa": "kPa",
    "PSI": "psi",
    "hPa": "hPa",
    "mm": "mm",
    "V": "V",
    "mV": "mV",
    "km_h": "km/h",
    "m_s": "m/s",
    "mph": "mph",
    "deg": "°",
    "W": "W",
    "Wh": "Wh",
    "kWh": "kWh",
    "Hz": "Hz",
    "lux": "lx",
    "in": "in",
    "bar": "bar",
    "Pa": "Pa",
    "A": "A",
    "mA": "mA",
    "s": "s",
    "kW": "kW",
    "m3": "m³",
    "L": "L",
    "mm_h": "mm/h",
    "in_h": "in/h",
    "mi_h": "mi/h",
    "m3_h": "m³/h",
    "cm": "cm",
    "ppm": "ppm",
    "ppb": "ppb",
    "pct": "%",
    "km": "km",
    "mi": "mi",
    "psi": "psi",
    "mbar": "mbar",
    "inHg": "inHg",
    "mmHg": "mmHg",
    "dB": "dB",
    "dBm": "dBm",
    "kHz": "kHz",
    "MHz": "MHz",
    "ug_m3": "µg/m³",
}
_FIELD_UNITS = {
    "humidity": "%",
    "moisture": "%",
    "uv": "UV index",
    "uvi": "UV index",
    "battery_pct": "%",
    "co2_ppm": "ppm",
    "pm2_5_ug_m3": "µg/m³",
    "pm1_ug_m3": "µg/m³",
    "pm4_ug_m3": "µg/m³",
    "pm10_ug_m3": "µg/m³",
    "depth_cm": "cm",
    "distance_cm": "cm",
    "lux": UNITS["lux"],
    "consumption": "count",  # A meter register, not necessarily energy or volume.
    "flow_l_min": "L/min",
    "strike_count": "count",
    "strike_distance": "km",
    "storm_dist_km": "km",
    "uSv_h": "µSv/h",
}
_ID_KEYS = (
    "id",
    "device",
    "device_id",
    "sensor_id",
    "unit",
    "address",
    "serial",
    "uv_sensor_id",
    "meter_id",
    "transmitter_id",
    "radio_id",
    "remote_id",
    "sid",
    "house_code",
)
_CHECK_MICS = frozenset({"CRC", "CHECKSUM", "CRC/Checksum", "CHECKSUM/CRC", "DIGEST", "HASH"})


def typed(event):
    result = dict(event)
    model = event["model"]
    parties = []
    for key in _ID_KEYS:
        value = event.get(key)
        if type(value) in (str, int) and str(value).strip():
            parties.append({"scheme": "rtl433/" + model, "value": str(value), "role": "device"})
    if parties:
        result["parties"] = parties
    measures = []
    for key, value in event.items():
        if type(value) not in (int, float):
            continue
        unit = _FIELD_UNITS.get(key) or next(
            (v for k, v in UNITS.items() if key.endswith("_" + k)), None
        )
        if unit:
            measures.append({"name": key, "value": value, "unit": unit})
    result["measurements"] = measures
    return result


def _readings(event: dict) -> list[dict]:
    """Measurements for an isolated partial, without promoting a party."""
    result = []
    for key, value in event.items():
        if type(value) not in (int, float):
            continue
        unit = _FIELD_UNITS.get(key) or next(
            (v for k, v in UNITS.items() if key.endswith("_" + k)), None
        )
        if unit:
            result.append({"name": key, "value": value, "unit": unit})
    return result


def _partial_fields(event):
    """Keep clear readings for a marked partial without promoting metadata."""
    fields = {}
    for key, value in event.items():
        if key in sensors.RECEPTION or key in {
            "parties",
            "party",
            "passed",
            "check",
            "checked",
            "raw",
            "file",
            "image",
            "mp3",
        }:
            continue
        if isinstance(value, dict):
            continue
        if isinstance(value, (list, tuple)):
            if any(isinstance(item, (dict, list, tuple)) for item in value):
                continue
            fields[key] = list(value)
            continue
        fields[key] = value
    readings = _readings(event)
    if readings:
        fields["readings"] = readings
    return fields


def external(iq, rate, model=None, *, partials=False):
    if model in ("Toyota", "DeltaDore-X3D"):
        found = []
        empty = []
        for a, b in spans(iq, rate):
            rows = list(_external(iq[a:b], rate, model, partials=partials))
            if rows:
                found.extend((a / rate + at, check, data) for at, check, data in rows)
            else:
                empty.append((a, b))
        if empty:
            retry = listen_tones.toyota if model == "Toyota" else listen_tones.x3d
            windows = None if empty == [(0, len(iq))] else empty
            found.extend(retry(iq, rate, windows))
        yield from sorted(found, key=lambda item: item[0])
        return
    if model is not None or rate >= 1_000_000 or len(iq) * 10 >= rate:
        yield from _external(iq, rate, model, partials=partials)
        return
    # A short capture can start inside the preamble. Padding and resampling
    # change the initial level and symbol clock. Check each pass separately
    # so two views of one packet can never supply a repetition.
    primary = list(_external(iq, rate, model, partials=partials))
    yield from primary
    for at, check, data in _external(iq, rate, model, native=True, partials=partials):
        if at >= len(iq) / rate:
            continue
        # The two block sizes can move rtl_433's reported time by a
        # substantial fraction of a short clip. Match equal reports once
        # per occurrence and keep the greater multiplicity from either pass.
        for i, (_, _, fields) in enumerate(primary):
            if data == fields:
                primary.pop(i)
                break
        else:
            yield at, check, data


# A short checksum can match many times on one strong burst. For
# these models keep the checked reading, but promote a device and its
# measurements only on matching reports from separate bursts.
_NEED_BURSTS = {
    "Renault",
    "Renault-0435R",
    "TFA-Marbella",
    "Schrader",
    "Schrader-Motorcycle",
    "Audi-PressureAlert",
}


def _disputed_tyres(events):
    # A single train can fit several tyre layouts, even with unequal
    # checksum lengths. A repeat of that train cannot resolve the model.
    readings = {}
    for n, event in enumerate(events):
        model = event["model"]
        if "time" in event and sensors.table().get(model, ("", 0))[0] == "tyre":
            readings.setdefault(sensors._start(event), {})[n] = model
    return {n for group in readings.values() if len(set(group.values())) > 1 for n in group}


def _needs_corroboration(event, *, repeated=False):
    model = event["model"]
    if repeated and model == "Eurochron-TH":
        return False
    row = sensors.table().get(model)
    return model in _NEED_BURSTS or (row is not None and row[1] == 0)


def _corroborated(events, iq, rate, pad, disputed, *, repeated=False):
    candidates = [
        (n, e)
        for n, e in enumerate(events)
        if n not in disputed and _needs_corroboration(e, repeated=repeated)
    ]
    if not candidates:
        return set()
    cuts = list(spans(iq, rate))
    starts = [a for a, _ in cuts]
    reports = {}
    for n, event in candidates:
        if "time" not in event:
            continue
        ids = tuple(str(event[k]) for k in _ID_KEYS if event.get(k) not in (None, ""))
        device = (event["model"], ids, event.get("mic"))
        values = tuple(sorted((v["name"], v["value"]) for v in typed(event)["measurements"]))
        if not values:
            values = tuple(
                sorted(
                    (k, repr(v))
                    for k, v in event.items()
                    if k not in sensors.RECEPTION
                    and k not in ("model", "mic")
                    and k not in _ID_KEYS
                )
            )
        key = (device, values)
        at = round(sensors._start(event) * rate) - pad
        i = bisect_right(starts, at) - 1
        if i < 0 or at >= cuts[i][1]:
            continue
        reports.setdefault(key, {}).setdefault(i, []).append(n)
    supported = {
        key
        for bursts in reports.values()
        if len(bursts) > 1
        for group in bursts.values()
        for key in group
    }
    return supported


def _external(iq, rate, model, *, native=False, partials=False):
    if len(iq) == 0 or not (peak := float(np.max(np.abs(iq)))):
        return
    repeated = model == "Eurochron-TH"
    if repeated:
        iq = signal.resample_poly(iq, 250000, rate)
        rate = 250000
        iq = signal.oaconvolve(iq, signal.firwin(151, 24000, fs=rate), "same")
        peak = float(np.max(abs(iq)))
        if not peak:
            return
    original_rate = rate
    if not native and model is None and rate < 1_000_000:
        # The external SCM decoder needs finer timing for the Manchester edges.
        iq = np.asarray(iq)
        if iq.dtype == np.complex64:
            # The same filter on two real columns avoids complex arithmetic.
            columns = np.ascontiguousarray(iq).view(np.float32).reshape(-1, 2)
            iq = signal.resample_poly(columns, 1_000_000, rate, axis=0).view(np.complex64).ravel()
        else:
            # Preserve the input precision of other callers until PCM conversion.
            iq = signal.resample_poly(iq, 1_000_000, rate)
        rate = 1_000_000
        peak = float(np.max(abs(iq)))
    samples = np.ascontiguousarray(iq, dtype=np.complex64).view(np.float32)
    pad = 0 if native else int((0.05 if model in ("Toyota", "DeltaDore-X3D") else 0.6) * rate)
    # Convert straight into the middle of one zero-filled pipe buffer.
    # Keep float32 multiplication before truncating to little-endian CS16.
    pcm = np.zeros(samples.size + 4 * pad, dtype="<i2")
    payload = pcm[2 * pad : 2 * pad + samples.size]
    np.multiply(samples, 28000 / peak, out=payload, casting="unsafe")
    cmd = [
        "rtl_433",
        "-f",
        "100000000",
        "-r",
        "cs16:-",
        "-s",
        str(rate),
        "-M",
        "time:rel:usec",
        "-M",
        "level",
        "-F",
        "json",
    ]
    if repeated:
        cmd.extend(["-R", "129"])
    try:
        out = run_program(
            cmd,
            input=memoryview(pcm).cast("B"),
            env=decoder_env(),
            capture_output=True,
            check=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        # Leave retry and window ownership to the caller. Never copy decoder output.
        raise ReaderError(f"rtl_433 exited with status {exc.returncode}") from None
    except OSError, subprocess.SubprocessError:
        raise ReaderError("rtl_433 failed to read the channel") from None
    accepted = []
    for line in out.stdout.splitlines():
        if not line.startswith(b"{"):
            continue
        event = json.loads(line)
        name = event.get("model")
        if not name or (model and name != model):
            continue
        row = sensors.table().get(name)
        bits = row[1] if row is not None else 0
        mic = event.get("mic")
        if not repeated:
            if row is None:
                if mic != "CRC":
                    continue
            elif bits == 0:
                pass  # Corroboration or a marked partial decides what is kept.
            elif bits == 4:
                pass  # Some 4-bit decoders report CHECKSUM, PARITY or no mic.
            elif bits < 8 or mic not in _CHECK_MICS:
                continue
        if any(event.get(k) for k in ("encrypted", "protected")):
            continue
        tones = sensors._tones(event)
        if tones and min(abs(f - 100000000) for f in tones) > original_rate * 0.28:
            continue
        # One tone of a neighbouring FSK signal can fall inside the passband
        # regardless of clip length. Check the pair against the original channel.
        if len(tones) == 2 and abs(sum(tones) / 2 - 100000000) > original_rate * 0.2:
            continue
        accepted.append(event)
    confirmed = sensors.confirmed(accepted)
    disputed = _disputed_tyres(confirmed)
    supported = _corroborated(confirmed, iq, rate, pad, disputed, repeated=repeated)
    for n, event in enumerate(confirmed):
        row = sensors.table().get(event["model"])
        bits = row[1] if row is not None else 0
        mic = event.get("mic")
        delay = max(0.0, sensors._start(event) - pad / rate)
        # Receiver frequency is a synthetic reference, never a device field.
        fields = {k: v for k, v in event.items() if k not in sensors.RECEPTION}
        if "frame_hex" not in fields:
            codes = event.get("codes")
            if isinstance(codes, str):
                codes = [codes]
            if isinstance(codes, list):
                for code in codes:
                    if not isinstance(code, str):
                        continue
                    raw = code.split("}", 1)[1] if "}" in code else code
                    raw = raw.strip().split(" ", 1)[0]
                    if (
                        raw
                        and len(raw) % 2 == 0
                        and all(c in "0123456789abcdefABCDEF" for c in raw)
                    ):
                        fields["frame_hex"] = raw.lower()
                        break
        if (
            row is not None
            and bits == 0
            and _needs_corroboration(event, repeated=repeated)
            and n not in supported
        ):
            if partials:
                yield delay, None, partial_packet(_partial_fields(event), "no_check")
            continue
        if n in disputed:
            fields["certainty"] = "disputed"
        elif _needs_corroboration(event, repeated=repeated) and n not in supported:
            fields["certainty"] = "unconfirmed"
        else:
            fields = typed(fields)
        yield (
            delay,
            "repetition only" if repeated else f"rtl_433 {mic or 'repetition'} ({bits} bits)",
            fields,
        )


def read(iq, rate, mode, *, partials=False):
    if mode not in MODES:
        raise ValueError("unknown sensor")
    if mode == "eurochron":
        for delay, row in observations(iq, rate):
            if "partial_decode" in row:
                yield delay, None, row
            else:
                yield delay, None, {**row["decoded"], "certainty": "measured", "modulation": "OOK"}
        return
    if mode == "telemetry-crc8":
        for delay, frame, baud in frames(iq, rate, mode):
            yield (
                delay,
                "CRC-8/MAXIM-DOW",
                {
                    "frame_hex": frame.wire.hex(),
                    "symbol_rate": baud,
                    "layout": "seven data octets and CRC, unchecked prefix omitted",
                    "sequence": frame.sequence,
                    "body_hex": frame.wire[:-1].hex(),
                },
            )
    elif mode == "tyre-rtl433":
        yield from tyres(iq, rate)
    else:
        options = {}
        if mode == "sensor-rtl433" and partials:
            parameters = inspect.signature(external).parameters
            if "partials" in parameters or any(
                one.kind is inspect.Parameter.VAR_KEYWORD for one in parameters.values()
            ):
                options["partials"] = True
        yield from external(
            iq,
            rate,
            "Toyota" if mode == "toyota-tpms" else None,
            **options,
        )
        if mode == "sensor-rtl433" and partials:
            for start, _, word, count in _weather_trains(iq, rate):
                if count != 36:
                    continue
                fields = _thermometer(word)
                if fields and fields["model"] == "Eurochron-TH":
                    # Three matching wire rows are repeat evidence, not a CRC.
                    # Keep the readings in the marked partial, never as a party.
                    kept = {
                        key: value
                        for key, value in fields.items()
                        if key not in ("parties", "measurements", "id")
                    }
                    readings = _readings(fields)
                    if readings:
                        kept["readings"] = readings
                    yield start, None, partial_packet(kept, "repeat_only")


def tyres(iq, rate):
    # The external reader has already applied the integrity and repetition checks.
    # Keep BMW-GEN5 on the separately scaled path below to preserve its burst
    # timing and avoid reporting the same frame twice.
    models = sensors.table()
    found = False
    for row in external(iq, rate):
        found = True
        model = row[2]["model"]
        if model != "BMW-GEN5" and models.get(model, ("", 0))[0] == "tyre":
            yield row
    step = max(1, round(rate / 2000))
    count = len(iq) // step
    if count < 8:
        return
    power = (abs(iq[: count * step]) ** 2).reshape(count, step).mean(axis=1)
    active = ndimage.maximum_filter1d(power > 4 * percentile(power, 10), 3)
    edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    for first, stop in edges:
        # A 5.5 ms transmission plus one half-ms block at each edge.
        if not 10 <= stop - first <= 16:
            continue
        start = max(0, first - 3) * step
        burst = iq[start : (stop + 3) * step]
        samples = signal.resample_poly(burst, 500000, rate)
        # rtl_433 can report the start of the padded cut. Time this single
        # burst at the first active block before the maximum filter.
        onset = (first + 1) * step if first else 0
        for _, check, fields in external(samples, 500000, "BMW-GEN5"):
            found = True
            yield float(onset / rate), check, fields

    # A padded 1 MS/s pass can miss a whole Renault train. Short cuts
    # already got a native pass in external(). Never combine passes to
    # confirm a repeat, or rerun for each burst in a busy window.
    if found or rate not in (250_000, 500_000) or len(iq) * 10 < rate:
        return
    # Renault TPMS: about 180 chips at 52 us, with a half-ms block
    # either side from the maximum filter. Require two separate bursts.
    lengths = edges[:, 1] - edges[:, 0]
    bursts = edges[(lengths >= 18) & (lengths <= 24)]
    if len(bursts) < 2:
        return
    seen = set()
    for at, check, fields in _external(iq, rate, None, native=True):
        if fields["model"] != "Renault" or fields.get("certainty"):
            continue
        block = round(at * rate) // step
        i = bisect_right(bursts[:, 0], block) - 1
        if i >= 0 and block < bursts[i, 1] and i not in seen:
            seen.add(i)
            yield at, check, fields


def _thermometer_rows(iq, rate, sample_rate):
    # Each view must establish its own repeats. Pulse centres vary less
    # than either edge alone when the receiver changes the mark width.
    wave = signal.resample_poly(iq, sample_rate, rate)
    unit = sample_rate / 1000
    power = ndimage.uniform_filter1d(abs(wave) ** 2, max(1, round(unit * 0.25)))
    span = sample_rate // 100
    high = ndimage.maximum_filter1d(power, span)
    low = ndimage.minimum_filter1d(power, span)
    active = (power > low + 0.30 * (high - low)) & (high > 4 * low)
    edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    starts, stops = edges[edges[:, 1] - edges[:, 0] >= unit * 0.2].T
    if len(starts) < 3 * 37:
        return
    periods = np.diff((starts + stops) / (2 * unit))
    # Milliseconds between pulse centres and the gap ending a train.
    for lengths, limit, short, long, silence in (
        ((36, 37), 3.4, 1.5, 2.5, 5.5),
        ((40,), 5.6, 2.5, 4.65, 20),
    ):
        trains = []
        votes = {}
        begin = 0
        for end in np.r_[np.flatnonzero(periods > limit) + 1, len(starts)]:
            count = int(end - begin - 1)
            if count in lengths:
                widths = (stops[begin:end] - starts[begin:end]) / unit
                gaps = periods[begin : end - 1]
                if np.all(abs(widths - 0.52) <= 0.29) and np.all(
                    np.minimum(abs(gaps - short), abs(gaps - long)) <= 0.3
                ):
                    bits = gaps > (short + long) / 2
                    word = int.from_bytes(np.packbits(bits), "big") >> (-count % 8)
                    votes.setdefault((word, count), []).append((starts[begin], stops[end - 1]))
            if end == len(starts) or periods[end - 1] > silence:
                for key, rows in votes.items():
                    if len(rows) < 3:
                        continue
                    # A damaged row can look like the end of a train. Bridge
                    # up to two lost rows only if the same word stays on its
                    # clock. Each side must qualify independently.
                    if trains and trains[-1][0] == key:
                        previous = trains[-1][1]
                        period = np.diff([a for a, _ in rows]).min()
                        cycles = (rows[0][0] - previous[-1][0]) / period
                        if any(abs(cycles - n) <= 0.1 for n in (1, 2, 3)):
                            previous.extend(rows)
                            continue
                    trains.append((key, rows))
                votes.clear()
            begin = end
        for (word, n), rows in trains:
            yield float(rows[0][0] / sample_rate), float(rows[-1][1] / sample_rate), word, n


def _infactory(word):
    # rtl_433 src/devices/infactory.c. Its four-bit check is insufficient
    # for an independent identification, even when the rows match.
    _, b, c, d, e = word.to_bytes(5, "big")
    temp = ((c << 4) + (d >> 4) - 900) / 10
    humidity = 10 * (d & 15) + (e >> 4)
    if not e & 3 or e >> 4 > 9 or not 10 <= humidity <= 100 or not -40 <= temp <= 158:
        return
    return {
        "model": "inFactory-TH",
        "battery_ok": 1 - ((b >> 2) & 1),
        "channel": e & 3,
        "temperature_F": temp,
        "humidity": humidity,
    }


def _temperature(raw):
    return (raw - 4096 if raw >= 2048 else raw) / 10


def _thermometer(word):
    device = word >> 28
    flags = (word >> 24) & 15
    temperature = _temperature((word >> 12) & 4095)
    humidity = word & 255
    if word & 0xF00 == 0xF00 and flags & 3 != 3 and -60 <= temperature <= 80 and humidity <= 100:
        return {
            "model": "Nexus-TH",
            "battery_ok": flags >> 3,
            "channel": (flags & 3) + 1,
            "test": (flags >> 2) & 1,
            "temperature_C": temperature,
            "humidity": humidity,
        }
    # A negative Eurochron temperature can also start with four ones.
    temperature = _temperature(word & 4095)
    humidity = (word >> 12) & 255
    if word and word & 0x6F00000 == 0 and -60 <= temperature <= 80 and humidity <= 100:
        return typed(
            {
                "model": "Eurochron-TH",
                "id": device,
                "battery_ok": 1 - (flags >> 3),
                "button": flags & 1,
                "temperature_C": temperature,
                "humidity": humidity,
            }
        )
    return None


def _same_train(delay, fields, start, stop, word, count):
    if start - 0.01 <= delay <= stop:
        return True
    # Allow two damaged leading rows (36 long gaps plus sync fit in
    # 100 ms per row). Compare the bits in rtl_433's Eurochron order.
    return (
        count == 36
        and start - 0.2 <= delay < start
        and fields.get("id") == word >> 28
        and fields.get("battery_ok") in (None, 1 - (word >> 27 & 1))
        and fields.get("button") in (None, word >> 24 & 1)
        and fields.get("humidity") == (word >> 12) & 255
        and fields.get("temperature_C") == _temperature(word & 4095)
    )


def _weather_trains(iq, rate):
    trains = []
    if len(iq) >= 0.12 * rate:
        for view in (48000, 16000):
            for start, stop, word, count in _thermometer_rows(iq, rate, view):
                if not any(a < stop and start < b for a, b, _, _ in trains):
                    trains.append((start, stop, word, count))
    return trains


def observations(iq, rate):
    """Keep repeated pulse readings separate from checked messages."""
    trains = _weather_trains(iq, rate)
    readings = []
    for start, _, word, count in trains:
        fields = _infactory(word) if count == 40 else _thermometer(word >> (count - 36))
        if not fields or (count == 37 and fields["model"] != "Nexus-TH"):
            continue
        if fields["model"] == "Eurochron-TH":
            readings.append((start, fields))
            continue
        names = ["nor-tec", "FreeTec"] if count == 40 else ["Eurochron-TH"]
        bits = np.unpackbits(np.frombuffer(word.to_bytes(5, "big"), dtype="u1"))[-count:]
        readings.append(
            (start, listen_tones.partial(bits, fields, "repeat_only", alternatives=names))
        )
    # Keep outside reports for other trains, including pulses whose timing
    # drifted beyond the local slicer. Never reinterpret a rejected row.
    for delay, _, fields in external(iq, rate, "Eurochron-TH"):
        if any(_same_train(delay, fields, *train) for train in trains):
            continue
        if -60 <= fields.get("temperature_C", 0) <= 80 and 0 <= fields.get("humidity", 0) <= 100:
            readings.append((delay, fields))
    for delay, fields in sorted(readings, key=lambda pair: pair[0]):
        if "partial_decode" in fields:
            yield delay, fields
            continue
        yield (
            delay,
            {
                "modulation": "OOK",
                "variant": fields["model"] + " compatible",
                "passed": False,
                "decoded": fields,
            },
        )
