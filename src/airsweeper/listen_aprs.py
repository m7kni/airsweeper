"""Private reports from checked UI frames. APRS Protocol Reference 1.01, chapters 8 to 15."""

import re

_PLAIN = re.compile(r"(\d{2})([0-5]\d\.\d\d)([NS]).(\d{3})([0-5]\d\.\d\d)([EW])(.)", re.ASCII)
_COMPRESSED = re.compile(r"[/\\A-Za-j]([!-{]{4})([!-{]{4})([!-~])(?:[!-{]{2}|  )[!-{]")


def _base91(chars):
    value = 0
    for char in chars:
        value = value * 91 + ord(char) - 33
    return value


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
    if match := re.match(r"([0-9]{3})/([0-9]{3})", text):
        result.update(wind_degrees=int(match[1]), wind_mph=int(match[2]))
        text = text[7:]
    while match := re.match(r"[csgprP][0-9.]{3}|t[-0-9.][0-9.]{2}|h[0-9.]{2}|b[0-9.]{5}", text):
        key, digits = text[0], match[0][1:]
        if "." not in digits:
            result[names[key]] = 100 if key == "h" and digits == "00" else int(digits)
        text = text[match.end() :]
    return result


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
    return {
        "kind": "mic-e",
        "latitude": lat if address[3] >= "P" else -lat,
        "longitude": -lon if address[5] >= "P" else lon,
        "speed_knots": (tens * 10 + shared // 10) % 800,
        "course": heading,
    }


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
            return {
                "kind": "telemetry",
                "sequence": int(match[1]),
                "analogue": analogue,
                "digital": match[3],
            }
    if re.match(r"_[0-9]{8}", text):
        if weather := _weather(text[9:]):
            return {"kind": "weather", **weather}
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
    if symbol == "_" and (weather := _weather(extra)):
        result["weather"] = weather
    return dict(result, latitude=lat, longitude=lon)
