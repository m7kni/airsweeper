"""Private reports from checked UI frames. APRS 1.01 chapters 8 to 15 and APRS 1.2 DAO."""

import math
import re

_PLAIN = re.compile(r"(\d{2})([0-5]\d\.\d\d)([NS]).(\d{3})([0-5]\d\.\d\d)([EW])(.)", re.ASCII)
_COMPRESSED = re.compile(r"[/\\A-Za-j]([!-{]{4})([!-{]{4})([!-~])([!-{]{2}|  )([!-{])")
_MOTION = re.compile(r"([0-9]{3})/([0-9]{3})", re.ASCII)
_WEATHER_MEASUREMENTS = {
    "wind_degrees": ("wind_direction", "deg", 1),
    "wind_mph": ("wind_speed", "mph", 1),
    "gust_mph": ("wind_gust", "mph", 1),
    "temperature_f": ("temperature", "F", 1),
    "rain_hour_hundredths_in": ("rain_hour", "in", 0.01),
    "rain_day_hundredths_in": ("rain_day", "in", 0.01),
    "rain_since_midnight_hundredths_in": ("rain_since_midnight", "in", 0.01),
    "humidity_percent": ("humidity", "%", 1),
    "pressure_tenths_hpa": ("pressure", "hPa", 0.1),
}


def _base91(chars):
    value = 0
    for char in chars:
        value = value * 91 + ord(char) - 33
    return value


def _mic_e_altitude(text: str) -> float | None:
    """APRS 1.2 Mic-E altitude: three base-91 bytes and `}` in the comment."""
    if match := re.match(r"([!-{]{3})\}", text):
        return (_base91(match[1]) - 10000) * 0.3048
    return None


def _weather(text):
    names = {
        "c": "wind_degrees",
        "s": "wind_mph",
        "g": "gust_mph",
        "t": "temperature_f",
        "r": "rain_hour_hundredths_in",
        "p": "rain_day_hundredths_in",
        "P": "rain_since_midnight_hundredths_in",
        "h": "humidity_percent",
        "b": "pressure_tenths_hpa",
    }
    result = {}
    if match := _MOTION.match(text):
        result.update(wind_degrees=int(match[1]), wind_mph=int(match[2]))
        text = text[7:]
    while match := re.match(r"[csgprP][0-9.]{3}|t[-0-9.][0-9.]{2}|h[0-9.]{2}|b[0-9.]{5}", text):
        key, digits = text[0], match[0][1:]
        if "." not in digits:
            result[names[key]] = 100 if key == "h" and digits == "00" else int(digits)
        text = text[match.end() :]
    return result


def _measurements(result):
    weather = result if result["kind"] == "weather" else result.get("weather", {})
    measurements = [
        {"name": name, "unit": unit, "value": weather[key] * factor}
        for key, (name, unit, factor) in _WEATHER_MEASUREMENTS.items()
        if key in weather
    ]
    telemetry = result if result["kind"] == "telemetry" else result.get("telemetry", {})
    measurements.extend(
        {"name": f"telemetry_{i}", "unit": "count", "value": value}
        for i, value in enumerate(telemetry.get("analogue", ()), 1)
    )
    if "phg" in result:
        power, height, gain, direction = map(int, result["phg"])
        measurements.extend(
            (
                {"name": "transmitter_power", "unit": "W", "value": power**2},
                {"name": "antenna_height", "unit": "ft", "value": 10 * 2**height},
                {"name": "antenna_gain", "unit": "dB", "value": gain},
            )
        )
        if direction:
            measurements.append(
                {"name": "antenna_direction", "unit": "deg", "value": direction * 45 % 360}
            )
    if measurements:
        result["measurements"] = measurements
    if "speed_knots" in result:
        result["speed_kmh"] = result["speed_knots"] * 1.852
    if "course" in result:
        result["course_deg"] = result["course"] % 360
    return result


def _extensions(result, extra, *, dao):
    if match := re.search(r"/A=(-[0-9]{5}|[0-9]{6})(?![0-9])", extra):
        result["altitude_m"] = int(match[1]) * 0.3048
    if match := re.search(r"\|([!-{]{4,14})\|", extra):
        code = match[1]
        if len(code) % 2 == 0:
            seq, *values = (_base91(code[i : i + 2]) for i in range(0, len(code), 2))
            telemetry = {"sequence": seq, "analogue": values[:5]}
            if len(values) == 6 and values[-1] <= 255:
                telemetry["digital"] = f"{values[-1]:08b}"[::-1]
            result["telemetry"] = telemetry
    if dao and (match := re.search(r"!(W[0-9]{2}|w[!-{]{2})!", extra)):
        code = match[1]
        offsets = (
            [int(digit) * 0.001 / 60 for digit in code[1:]]
            if code[0] == "W"
            else [(_base91(digit) / 91) * 0.01 / 60 for digit in code[1:]]
        )
        lat = result["latitude"] + math.copysign(offsets[0], result["latitude"])
        lon = result["longitude"] + math.copysign(offsets[1], result["longitude"])
        if abs(lat) <= 90 and abs(lon) <= 180:
            result.update(latitude=lat, longitude=lon, dao=code)
    return _measurements(result)


def _mic_e(data, destination):
    address = destination.partition("-")[0]
    if not re.fullmatch(r"[0-9A-JP-Y]{3}[0-9P-Y]{3}", address) or len(data) < 9:
        return None
    digits = "".join(str(ord(c) - (48 if c.isdigit() else 65 if c < "P" else 80)) for c in address)
    degrees, minutes, fraction, tens, shared, course = (b - 28 for b in data[1:7])
    if not (
        0 <= degrees <= 99
        and 0 <= minutes <= 69
        and 0 <= fraction <= 99
        and 0 <= tens <= 99
        and 0 <= shared <= 99
        and 0 <= course <= 99
    ):
        return None
    if address[4] >= "P":
        degrees += 100
    if 180 <= degrees <= 189:
        degrees -= 80
    elif degrees >= 190:
        degrees -= 190
    minutes -= 60 if minutes >= 60 else 0
    lat = int(digits[:2]) + int(digits[2:]) / 6000
    lon = degrees + (minutes + fraction / 100) / 60
    heading = (shared % 10 * 100 + course) % 400
    if digits[2] >= "6" or lat > 90 or lon > 180 or heading > 360:
        return None
    extra = data[9:].decode("ascii", "replace")
    result = _extensions(
        {
            "kind": "mic-e",
            "latitude": lat if address[3] >= "P" else -lat,
            "longitude": -lon if address[5] >= "P" else lon,
            "speed_knots": (tens * 10 + shared // 10) % 800,
            "course": heading,
        },
        extra,
        dao=True,
    )
    if (altitude := _mic_e_altitude(extra)) is not None:
        result["altitude_m"] = altitude
    return result


def report(data: bytes, destination: str) -> dict | None:
    """Return supported fields only. Ambiguous positions and killed objects give no fix."""
    if not data:
        return None
    if data[0] in b"`'\x1c\x1d":
        return _mic_e(data, destination)
    text = data.decode("ascii", "replace")
    if (
        match := re.fullmatch(r":(.{9}):([^\r\n{]*)(?:\{([a-zA-Z0-9]{1,5}))?[\r\n]*", text)
    ) and match[1].strip():
        return {
            "kind": "message",
            "receiver": match[1].strip(),
            "text": match[2],
            "number": match[3],
        }
    if match := re.fullmatch(r"T#([0-9]{3}),((?:[0-9]{1,3},){5})([01]{8})(.*)", text):
        analogue = [int(v) for v in match[2][:-1].split(",")]
        if max(analogue) <= 255:
            return _measurements(
                {
                    "kind": "telemetry",
                    "sequence": int(match[1]),
                    "analogue": analogue,
                    "digital": match[3],
                }
            )
    if re.match(r"_[0-9]{8}", text):
        if weather := _weather(text[9:]):
            return _measurements({"kind": "weather", **weather})
        return None
    result: dict = {"kind": "position"}
    if match := re.match(r";(.{9})([*_])[0-9]{6}[zh/]", text):
        result.update(kind="object", name=match[1].rstrip(), live=match[2] == "*")
    elif match := re.match(r"\)([^!_]{3,9})([!_])", text):
        result.update(kind="item", name=match[1].rstrip(), live=match[2] == "!")
    elif not (match := re.match(r"[!=]|[/@][0-9]{6}[zh/]", text)):
        return None
    if not result.get("live", True):
        return result
    body = text[match.end() :]
    if plain := _PLAIN.match(body):
        lat = (int(plain[1]) + float(plain[2]) / 60) * (-1 if plain[3] == "S" else 1)
        lon = (int(plain[4]) + float(plain[5]) / 60) * (-1 if plain[6] == "W" else 1)
        symbol, extra = plain[7], body[plain.end() :]
    elif compressed := _COMPRESSED.match(body):
        lat = 90 - _base91(compressed[1]) / 380926
        lon = _base91(compressed[2]) / 190463 - 180
        symbol, extra = compressed[3], body[compressed.end() :]
    else:
        return None
    if abs(lat) > 90 or abs(lon) > 180:
        return None
    if plain:
        if symbol != "_" and (motion := _MOTION.match(extra)) and int(motion[1]) <= 360:
            result.update(course=int(motion[1]), speed_knots=int(motion[2]))
        elif match := re.match(r"PHG([0-9]{3}[0-8])", extra):
            result["phg"] = match[1]
    elif compressed[4] != "  ":
        code, value = map(_base91, compressed[4])
        if _base91(compressed[5]) & 0x18 == 0x10:  # GGA: c/s is altitude, not motion.
            result["altitude_m"] = 1.002 ** (91 * code + value) * 0.3048
        elif code < 90:
            knots = 1.08**value - 1
            if symbol == "_":
                result["weather"] = {"wind_degrees": 4 * code, "wind_mph": knots * 1.150779448}
            else:
                result.update(course=4 * code, speed_knots=knots)
    if symbol == "_":
        weather = {**result.get("weather", {}), **_weather(extra)}
        if weather:
            result["weather"] = weather
    result.update(latitude=lat, longitude=lon)
    return _extensions(result, extra, dao=bool(plain))
