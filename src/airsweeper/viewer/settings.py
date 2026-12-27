"""The [viewer] settings, checked and with every path made absolute."""

from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlsplit

from airsweeper.config import ConfigError, Viewer
from airsweeper.listen_search import private


@dataclass(frozen=True, slots=True)
class Root:
    prefix: str  # how paths of this kind start in the database
    folder: Path  # where the same files are on this machine


@dataclass(frozen=True, slots=True)
class Settings:
    listen: str
    port: int
    hosts: tuple[str, ...]
    read_dsn: str
    edit_dsn: str  # empty when editing is off
    roots: dict[str, Root]
    copies: Path | None
    cleaner: tuple[Path, ...]  # the Python and the model for cleaned copies, or empty
    live: str


def _dsn(name: str, value: str, base: Path) -> str:
    try:
        return private(base / value)
    except OSError as error:
        raise ConfigError(f"viewer.{name}: cannot read this file") from error
    except ValueError as error:
        message = f"viewer.{name}: only its owner may be able to read this file (chmod 600)"
        raise ConfigError(message) from error


def resolve(raw: Viewer, base: Path) -> Settings:
    """Check the table. Relative paths start at the folder of the settings file."""
    if not raw.read_dsn_file:
        raise ConfigError("viewer needs read_dsn_file")
    if not 0 < raw.port < 65536:
        raise ConfigError("viewer.port must be from 1 to 65535")
    roots = {}
    for field in fields(raw.roots):
        root = getattr(raw.roots, field.name)
        if bool(root.prefix) != bool(root.folder):
            raise ConfigError(f"viewer.roots.{field.name} needs both prefix and folder")
        if root.folder:
            roots[field.name] = Root(root.prefix, base / root.folder)
    if len(raw.cleaner) not in (0, 2):
        raise ConfigError("viewer.cleaner needs a Python program and a model file")
    if raw.live:
        address = urlsplit(raw.live)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ConfigError("viewer.live must be an http or https address")
    return Settings(
        listen=raw.listen,
        port=raw.port,
        hosts=raw.hosts,
        read_dsn=_dsn("read_dsn_file", raw.read_dsn_file, base),
        edit_dsn=_dsn("edit_dsn_file", raw.edit_dsn_file, base) if raw.edit_dsn_file else "",
        roots=roots,
        copies=base / raw.copies if raw.copies else None,
        cleaner=tuple(base / part for part in raw.cleaner),
        live=raw.live,
    )
