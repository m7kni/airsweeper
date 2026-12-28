"""Send only a fixed heading, count and viewer link to an operator's local listener."""

import http.client
import json
from dataclasses import dataclass, field
from ipaddress import IPv4Address, ip_address
from urllib.parse import SplitResult, urlsplit

from airsweeper.config import ConfigError


@dataclass(frozen=True, slots=True)
class Listener:
    url: str
    ntfy_viewer: str = ""
    authorization: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        url = destination(self.url)
        if self.ntfy_viewer:
            destination(self.ntfy_viewer)
            if not url.path.strip("/"):
                raise ConfigError("An ntfy target needs a topic path.")
        if self.authorization and not (
            self.authorization.isascii() and self.authorization.isprintable()
        ):
            raise ConfigError("Authorization must be a single printable ASCII line.")


def destination(value: str) -> SplitResult:
    """Accept literal loopback, private IPv4 and unique local IPv6 only. No DNS or proxy."""
    try:
        url = urlsplit(value)
        address = ip_address(url.hostname or "")
        if (
            url.scheme not in ("http", "https")
            or url.username is not None
            or url.port == 0
            or url.fragment
            or url.query
            or "%" in url.netloc
            or not value.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in value)
        ):
            raise ValueError
        if address.is_loopback:
            return url
        first, second = address.packed[:2]
        if isinstance(address, IPv4Address):
            # RFC 1918. is_private would include link-local and reserved addresses.
            if first == 10 or (first == 172 and 16 <= second < 32) or (first, second) == (192, 168):
                return url
        elif first in (0xFC, 0xFD):
            return url
    except ValueError:
        pass
    raise ConfigError(
        "viewer.alert_webhook needs an HTTP or HTTPS URL with a local IP address and path."
    )


def local_endpoint(host: str, port: int) -> tuple[str, int]:
    """Apply the listener address policy to an explicit TCP or UDP destination."""
    try:
        address = ip_address(host)
        destination(
            f"http://[{address}]:{port}" if address.version == 6 else f"http://{address}:{port}"
        )
    except ValueError as error:
        raise ConfigError("Choose a local IP address and port.") from error
    return str(address), port


def send(value: str | Listener, count: int, link: str) -> None:
    """One attempt. Avoid redirect handling, environment proxies and response bodies."""
    listener = Listener(value) if isinstance(value, str) else value
    url = destination(listener.url)
    assert url.hostname
    connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = connect(url.hostname, url.port, timeout=3)
    try:
        title = "airsweeper alerts"
        if listener.ntfy_viewer:
            headers = {
                "Title": title,
                "Priority": "3",
                "Click": listener.ntfy_viewer.rstrip("/") + link,
                "Content-Type": "text/plain",
            }
            payload = f"Alert matches: {count}"
        else:
            headers = {"Content-Type": "application/json"}
            payload = json.dumps({"title": title, "count": count, "link": link})
        if listener.authorization:
            headers["Authorization"] = listener.authorization
        connection.request("POST", url.path or "/", payload, headers)
        with connection.getresponse() as reply:
            if not 200 <= reply.status < 300:
                raise OSError("The local alert listener did not accept the summary.")
    finally:
        connection.close()
