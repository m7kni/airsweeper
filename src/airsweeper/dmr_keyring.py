"""The owner's DMR access words, read from one private file.

Motorola's Restricted Access to System keeps messages in clear and puts a 56-bit value into their
check. A radio programmer types a word of 6 to 24 characters. The value is the first seven octets of
its MD5, reversed, after adding 2 when the last five bits are all set. That is how DSD-FME
(ras_effective_key_creation, read for its behaviour, no code taken) turns a word into a value. See
also US patent application 2013/0288643.

The words and values are secrets. Nothing here puts one, or a line of the file, into a message.
This is a list of words that the owner was given. Nothing makes, imports or varies them.
"""

import hashlib
import hmac
import json
import math
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

VARIABLE = "AIRSWEEPER_DMR_KEYRING"  # the path of the file, never its content
LIMIT = 16
_SIZE = 1 << 16
_WORD = re.compile(r"[A-Za-z0-9$#_-]{6,24}")
_VALUE = re.compile(r"[0-9A-Fa-f]{14}")
_SALT = re.compile(r"(?:[0-9A-Fa-f]{2}){16,64}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")


class KeyringError(ValueError):
    """What is wrong with the file, without any of its content."""


@dataclass(frozen=True)
class Entry:
    label: str
    value: bytes = field(repr=False)  # seven octets, as the check covers them
    low_hz: int = 0
    high_hz: int = 0  # 0: any frequency
    network: int | None = None

    def covers(self, hz):
        return not self.high_hz or (hz is not None and self.low_hz <= hz <= self.high_hz)


@dataclass(frozen=True)
class Keyring:
    entries: tuple[Entry, ...] = ()
    salt: bytes = field(default=b"", repr=False)

    def fingerprint(self):
        """Changes with any entry. Without the salt, which stays in the private file, it gives no
        way to test a guess at a word. Empty without entries."""
        if not self.entries:
            return ""
        entries = [(e.label, e.value.hex(), e.low_hz, e.high_hz, e.network) for e in self.entries]
        return hmac.new(self.salt, json.dumps(entries).encode(), hashlib.sha256).hexdigest()


def value_of(word):
    """The 56 bits that a typed word stands for."""
    number = int.from_bytes(hashlib.md5(word.encode("ascii"), usedforsecurity=False).digest()[:7])
    if number & 31 == 31:
        number = (number + 2) % (1 << 56)
    return number.to_bytes(7, "little")


def _text(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise KeyringError("the DMR keyring file is missing") from None
    except OSError:
        raise KeyringError("the DMR keyring file cannot be opened, or is a link") from None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise KeyringError("the DMR keyring is not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise KeyringError("the DMR keyring must be yours alone: chmod 600")
        data = source.read(_SIZE + 1)
    if len(data) > _SIZE:
        raise KeyringError("the DMR keyring file is too large")
    return data


def _entry(number, raw):
    where = f"DMR keyring entry {number}"
    if not isinstance(raw, dict) or set(raw) - {"label", "word", "value", "range_mhz", "network"}:
        raise KeyringError(f"{where}: only label, word, value, range_mhz and network are known")
    label = raw.get("label")
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        raise KeyringError(f"{where}: needs a label of 1 to 40 letters, digits, spaces or ._-")
    if ("word" in raw) == ("value" in raw):
        raise KeyringError(f"{where}: give either word or value")
    secret = raw.get("word", raw.get("value"))
    pattern = _WORD if "word" in raw else _VALUE
    if not isinstance(secret, str) or not pattern.fullmatch(secret):
        shape = "6 to 24 of A-Z a-z 0-9 $ # _ -" if "word" in raw else "14 hexadecimal digits"
        raise KeyringError(f"{where}: wrong length or character, needs {shape}")
    value = value_of(secret) if "word" in raw else bytes.fromhex(secret)
    low = high = 0
    if (given := raw.get("range_mhz")) is not None:
        if (
            not isinstance(given, list)
            or len(given) != 2
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in given)
            or not 0 <= given[0] < given[1]
        ):
            raise KeyringError(f"{where}: range_mhz must be [low, high]")
        low, high = (round(v * 1e6) for v in given)
    network = raw.get("network")
    if network is not None and (type(network) is not int or network < 0):
        raise KeyringError(f"{where}: network must be a whole number")
    return Entry(label, value, low, high, network)


def read(path):
    """Parse one keyring file."""
    try:
        raw = tomllib.loads(_text(path).decode())
    except UnicodeError, tomllib.TOMLDecodeError:
        raise KeyringError("the DMR keyring is not valid TOML") from None
    if set(raw) - {"salt", "access"}:
        raise KeyringError("the DMR keyring knows only salt and [[access]]")
    salt = raw.get("salt")
    if not isinstance(salt, str) or not _SALT.fullmatch(salt):
        raise KeyringError("the DMR keyring needs salt: 32 to 128 random hexadecimal digits")
    access = raw.get("access", [])
    if not isinstance(access, list):
        raise KeyringError("the DMR keyring needs [[access]] tables")
    if len(access) > LIMIT:
        raise KeyringError(f"the DMR keyring takes at most {LIMIT} entries")
    entries = tuple(_entry(number, item) for number, item in enumerate(access, 1))
    # A label is shown with results, so it must not carry the salt or any entry's secret there.
    secrets = {salt.casefold()} | {entry.value.hex() for entry in entries}
    secrets |= {str(item.get("word", item.get("value"))).casefold() for item in access}
    for number, entry in enumerate(entries, 1):
        if any(secret in entry.label.casefold() for secret in secrets):
            raise KeyringError(
                f"DMR keyring entry {number}: the label must not contain a word or the salt"
            )
    if len({entry.label for entry in entries}) != len(entries):
        raise KeyringError("two DMR keyring entries have the same label")
    return Keyring(entries, bytes.fromhex(salt))


@cache
def load():
    """The keyring of this process. One reading, so that a result and its fingerprint agree."""
    path = os.environ.get(VARIABLE)
    return read(Path(path).expanduser()) if path else Keyring()
