"""The [viewer] settings, checked and with every path made absolute."""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields
from decimal import InvalidOperation
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from airsweeper import listen_embed, packs
from airsweeper.config import EXPORT_LIMIT_BYTES, ConfigError, Faro, Viewer
from airsweeper.listen_search import private
from airsweeper.viewer import auth as viewer_auth
from airsweeper.viewer import webhook
from airsweeper.viewer.signal_embedding import SignalEmbedding
from airsweeper.web.app import authority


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
    upgrade: tuple[Path, Path] | None = field(default=None, kw_only=True, repr=False)
    mcp_enabled: bool = field(default=False, kw_only=True)
    waveform: SignalEmbedding | None = field(default=None, kw_only=True, repr=False)
    waveform_error: str = field(default="", kw_only=True)
    live_streams: bool = field(default=False, kw_only=True)
    alert_webhook: str = field(default="", kw_only=True)
    paging_key: bytes | None = field(default=None, kw_only=True, repr=False)
    alert_targets: tuple[webhook.Listener, ...] = field(default=(), kw_only=True)
    allow_redecode: bool | None = field(default=None, kw_only=True)  # None: loopback only
    export_limit_bytes: int = EXPORT_LIMIT_BYTES
    map_file: Path | None = None
    embedding: dict | None = None
    auth: viewer_auth.Policy | None = field(default=None, kw_only=True, repr=False)
    rate_limits: dict[str, int] = field(default_factory=dict, kw_only=True)
    faro: Faro = field(default_factory=Faro, kw_only=True)
    reference_plan: packs.BandPlan = field(default_factory=lambda: packs.bandplan("generic"))

    @property
    def listeners(self) -> tuple[webhook.Listener, ...]:
        """The complete operator allow-list, including the original JSON setting."""
        if self.alert_webhook:
            return (webhook.Listener(self.alert_webhook), *self.alert_targets)
        return self.alert_targets


def collector_origin(faro: Faro) -> str:
    """Return only a checked scheme and authority for the viewer's connect-src."""
    if not all(0 <= rate <= 1 for rate in (faro.sampling_rate, faro.replay_sampling_rate)):
        raise ConfigError("viewer.faro sampling rates must be from 0 to 1")
    if not faro.url:
        return ""
    message = "viewer.faro.url needs an HTTP or HTTPS address without credentials or a fragment"
    try:
        address = urlsplit(faro.url)
    except ValueError as error:
        raise ConfigError(message) from error
    if (
        address.scheme not in ("http", "https")
        or not authority(address.netloc)
        or any(not c.isprintable() or c in " \\#" for c in faro.url)
    ):
        raise ConfigError(message)
    return f"{address.scheme}://{address.netloc}" if faro.sampling_rate else ""


def _dsn(name: str, value: str, base: Path) -> str:
    try:
        return private(base / value)
    except OSError as error:
        raise ConfigError(f"viewer.{name}: cannot read this file") from error
    except ValueError as error:
        message = f"viewer.{name}: only its owner may be able to read this file (chmod 600)"
        raise ConfigError(message) from error


def _overlapping(copies: Path, roots: dict[str, Root]) -> str | None:
    """The root that holds the copies folder or lies in it, with every link followed.

    A share that does not answer must not stop the start, so each root gets one second in a thread
    of its own. viewer.files compares again before each use.
    """
    found: list[str] = []

    def compare(name: str, folder: Path) -> None:
        with suppress(OSError):
            mine, other = copies.resolve(), folder.resolve()
            if mine.is_relative_to(other) or other.is_relative_to(mine):
                found.append(name)

    threads = [
        Thread(target=compare, args=(name, root.folder), daemon=True)
        for name, root in roots.items()
    ]
    for thread in threads:
        thread.start()
    end = time.monotonic() + 1
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    return min(found, default=None)


def resolve(raw: Viewer, base: Path, *, auth_supported: bool = False) -> Settings:
    """Resolve paths beside the settings file. Only an enforcing caller may opt into auth."""
    if raw.mcp.enabled:
        from airsweeper.viewer.mcp_http import loopback

        if not loopback(os.environ.get("AIRSWEEPER_LISTEN") or raw.listen):
            raise ConfigError("viewer.mcp needs a loopback IP listener")
        if raw.auth and raw.auth.mode == "proxy":
            raise ConfigError("viewer.mcp cannot use proxy mode")
    policy = None
    collector_origin(raw.faro)
    if raw.auth is not None:
        table = {key: value for key, value in asdict(raw.auth).items() if value is not None}
        policy = viewer_auth.resolve(table, listen=raw.listen, base=base)
        if not auth_supported:
            raise ConfigError("viewer.auth requires authentication middleware")
    groups = {"audio", "pictures", "redecode", "rules", "alerts", "meaning", "live"}
    for group, limit in raw.rate_limits.items():
        if group not in groups or type(limit) is not int or limit < 1:
            raise ConfigError("viewer.rate_limits needs known groups and positive integer limits")
    if bool(raw.upgrade_dsn_file) != bool(raw.upgrade_volume):
        raise ConfigError("viewer needs both upgrade_dsn_file and upgrade_volume")
    if not raw.read_dsn_file:
        raise ConfigError("viewer needs read_dsn_file")
    if not 0 < raw.port < 65536:
        raise ConfigError("viewer.port must be from 1 to 65535")
    if raw.export_limit_bytes < 1:
        raise ConfigError("viewer.export_limit_bytes must be positive")
    paging_key = None
    if (key_file := os.environ.get("AIRSWEEPER_PAGING_KEY_FILE")) is not None:
        try:
            paging_key = bytes.fromhex(private(base / key_file))
            if len(paging_key) != 32:
                raise ValueError
        except (OSError, ValueError) as error:
            message = (
                "AIRSWEEPER_PAGING_KEY_FILE needs a private file containing 32 hex-encoded bytes"
            )
            raise ConfigError(message) from error
    allow_redecode = os.environ.get("AIRSWEEPER_ALLOW_REDECODE")
    if allow_redecode not in (None, "true", "false"):
        raise ConfigError("AIRSWEEPER_ALLOW_REDECODE must be true or false")
    roots = {}
    for spec in fields(raw.roots):
        root = getattr(raw.roots, spec.name)
        if bool(root.prefix) != bool(root.folder):
            raise ConfigError(f"viewer.roots.{spec.name} needs both prefix and folder")
        if root.folder:
            roots[spec.name] = Root(root.prefix, base / root.folder)
    copies = base / raw.copies if raw.copies else None
    if copies and (inside := _overlapping(copies, roots)):
        raise ConfigError(f"viewer.copies and viewer.roots.{inside} must be separate folders")
    if len(raw.cleaner) not in (0, 2):
        raise ConfigError("viewer.cleaner needs a Python program and a model file")
    if raw.alert_webhook:
        webhook.destination(raw.alert_webhook)
    targets = []
    urls = {raw.alert_webhook} if raw.alert_webhook else set()
    for target in raw.alert_targets:
        if target.url in urls or len(urls) >= 8:
            raise ConfigError("Choose at most eight distinct local alert targets.")
        urls.add(target.url)
        auth = ""
        if target.authorization_file:
            auth = _dsn("alert_targets.authorization_file", target.authorization_file, base)
            if not auth:
                raise ConfigError("The alert authorization file is empty.")
        targets.append(webhook.Listener(target.url, target.ntfy_viewer, auth))
    if raw.live_streams and (
        raw.listen not in ("127.0.0.1", "::1", "localhost")
        or urlsplit(raw.live).hostname not in ("127.0.0.1", "::1", "localhost")
    ):
        raise ConfigError("viewer.live_streams needs a loopback viewer and live service")
    if raw.live:
        address = urlsplit(raw.live)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ConfigError("viewer.live must be an http or https address")
    embedding = None
    if raw.embedding_file:
        message = "viewer.embedding_file needs private, keyless settings for meaning search"
        try:
            embedding = json.loads(private(base / raw.embedding_file))
            if (
                not isinstance(embedding, dict)
                or embedding.get("viewer") is not True
                or set(embedding)
                - {
                    "address",
                    "model",
                    "dimensions",
                    "price_per_million",
                    "tokens_per_day",
                    "encoding",
                    "viewer",
                }
            ):
                raise ConfigError(message)
            listen_embed.validate(embedding)
        except (OSError, TypeError, KeyError, ValueError, InvalidOperation) as error:
            raise ConfigError(message) from error
    waveform = None
    waveform_error = ""
    if raw.ml.waveform_directory:
        if "clips" not in roots:
            raise ConfigError("viewer.ml.waveform_directory needs viewer.roots.clips")
        try:
            model = SignalEmbedding(base / raw.ml.waveform_directory)
            if not model.script.is_file() or not os.access(model.python, os.X_OK):
                raise FileNotFoundError
            waveform = model
        except OSError:
            waveform_error = "Local waveform tools are missing. Run just setup-waveform."
        except ValueError:
            waveform_error = "The local waveform projection does not match this release."
    reference = raw.reference_plan
    return Settings(
        waveform=waveform,
        waveform_error=waveform_error,
        reference_plan=(
            packs.bandplan(reference)
            if reference in packs.available()
            else packs.bandplan("generic", base / reference)
        ),
        listen=raw.listen,
        port=raw.port,
        hosts=raw.hosts,
        upgrade=(base / raw.upgrade_dsn_file, base / raw.upgrade_volume)
        if raw.upgrade_dsn_file
        else None,
        read_dsn=_dsn("read_dsn_file", raw.read_dsn_file, base),
        edit_dsn=_dsn("edit_dsn_file", raw.edit_dsn_file, base) if raw.edit_dsn_file else "",
        mcp_enabled=raw.mcp.enabled,
        alert_webhook=raw.alert_webhook,
        paging_key=paging_key,
        alert_targets=tuple(targets),
        allow_redecode=None if allow_redecode is None else allow_redecode == "true",
        roots=roots,
        copies=copies,
        cleaner=tuple(base / part for part in raw.cleaner),
        live=raw.live,
        live_streams=raw.live_streams,
        export_limit_bytes=raw.export_limit_bytes,
        map_file=base / raw.map_file if raw.map_file else None,
        embedding=embedding,
        auth=policy,
        rate_limits=raw.rate_limits.copy(),
        faro=raw.faro,
    )
