"""Settings from config.toml. Every key has a default and an unknown key is an error."""

from __future__ import annotations

import tomllib
import types
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Storage:
    reserve_gb: float = 20.0
    limit_gb: float = 0.0
    lossless: bool = False
    delete_oldest: bool = False
    collection: str = ""


@dataclass(frozen=True, slots=True)
class AnalysisSettings:
    memory_mb: int = 2048
    time_factor: float = 10.0


@dataclass(frozen=True, slots=True)
class Web:
    listen: str = "127.0.0.1"
    port: int = 8080
    hosts: tuple[str, ...] = ()
    share_samples: bool = False
    conversation_database: str = ""
    conversation_dsn_file: str = ""
    conversation_audio: str = ""
    conversation_copies: str = ""


@dataclass(frozen=True, slots=True)
class FileRoot:
    prefix: str = ""
    folder: str = ""


@dataclass(frozen=True, slots=True)
class FileRoots:
    audio: FileRoot = field(default_factory=FileRoot)
    older_audio: FileRoot = field(default_factory=FileRoot)
    clips: FileRoot = field(default_factory=FileRoot)
    spectrums: FileRoot = field(default_factory=FileRoot)
    pictures: FileRoot = field(default_factory=FileRoot)
    examples: FileRoot = field(default_factory=FileRoot)


EXPORT_LIMIT_BYTES = 16 << 30


@dataclass(frozen=True, slots=True)
class ViewerAuth:
    """Raw [viewer.auth] keys. Viewer startup checks the combination for the chosen mode."""

    mode: str
    owner_token_file: str | None = None
    reader_token_file: str | None = None
    trusted_proxy: str | None = None
    identity_header: str | None = None
    identities: dict | None = None


@dataclass(frozen=True, slots=True)
class Viewer:
    listen: str = "127.0.0.1"
    port: int = 8090
    hosts: tuple[str, ...] = ()
    read_dsn_file: str = ""
    edit_dsn_file: str = ""
    embedding_file: str = ""
    roots: FileRoots = field(default_factory=FileRoots)
    copies: str = ""
    cleaner: tuple[str, ...] = ()
    live: str = ""
    export_limit_bytes: int = EXPORT_LIMIT_BYTES
    map_file: str = ""
    alert_webhook: str = ""
    auth: ViewerAuth | None = field(default=None, repr=False)
    rate_limits: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Live:
    listen: str = "127.0.0.1"
    port: int = 8091
    hosts: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    warning_s: float = 60.0
    idle_s: float = 60.0
    longest_s: float = 600.0


@dataclass(frozen=True, slots=True)
class Content:
    store_for: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Location:
    latitude: float
    longitude: float


@dataclass(frozen=True, slots=True)
class Radio:
    label: str
    driver: str
    serial: str = ""
    rate_hz: int = 0
    gain: str | float = "auto"
    low_hz: int = 0
    high_hz: int = 0


@dataclass(frozen=True, slots=True)
class PassPlan:
    name: str
    ranges_mhz: tuple[tuple[float, float], ...] = ()
    seconds: float = 10.0
    visits: int = 1
    gain: str | float = ""
    aviation: bool = False


DEFAULT_PASSES = (PassPlan("quick", seconds=10.0), PassPlan("dwell", seconds=60.0))


@dataclass(frozen=True, slots=True)
class Config:
    country: str = "generic"
    storage: Storage = field(default_factory=Storage)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    web: Web = field(default_factory=Web)
    viewer: Viewer = field(default_factory=Viewer)
    live: Live = field(default_factory=Live)
    content: Content = field(default_factory=Content)
    location: Location | None = None
    radios: tuple[Radio, ...] = ()
    passes: tuple[PassPlan, ...] = DEFAULT_PASSES
    bandplan: str = ""

    def bandplan_file(self, data: Path) -> Path | None:
        """Find the optional band plan relative to the data folder."""
        return data / self.bandplan if self.bandplan else None


# The file says [[radio]] and [[pass]], which read better there than the plural names.
FILE_NAMES = {"radios": "radio", "passes": "pass"}


def _convert(value: Any, hint: Any, where: str) -> Any:
    origin = get_origin(hint)
    if origin in (Union, types.UnionType):
        for option in get_args(hint):
            if option is type(None):
                continue
            try:
                return _convert(value, option, where)
            except ConfigError:
                continue
        if ViewerAuth in get_args(hint):
            # Never echo the table, even if a value was entered instead of a file name.
            raise ConfigError(f"{where} needs a table with mode and valid authentication keys")
        raise ConfigError(f"{where}: {value!r} is not allowed here")
    if origin is tuple:
        if not isinstance(value, list):
            raise ConfigError(f"{where} must be a list")
        args = get_args(hint)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_convert(v, args[0], f"{where}[{i}]") for i, v in enumerate(value))
        if len(value) != len(args):
            raise ConfigError(f"{where} must have {len(args)} values")
        return tuple(_convert(v, a, where) for v, a in zip(value, args, strict=True))
    if is_dataclass(hint):
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be a table")
        return read_table(hint, value, where)
    if hint is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, hint) or (isinstance(value, bool) and hint is not bool):
        raise ConfigError(f"{where} must be {hint.__name__}, not {value!r}")
    return value


def read_table[T](cls: type[T], raw: dict[str, Any], where: str) -> T:
    """Read a dataclass settings table, rejecting missing, unknown or mistyped fields."""
    assert is_dataclass(cls)
    hints = get_type_hints(cls)
    names = {FILE_NAMES.get(f.name, f.name): f for f in fields(cls)}
    unknown = sorted(set(raw) - set(names))
    if unknown:
        raise ConfigError(f"unknown setting {', '.join(unknown)} in {where or 'config.toml'}")
    missing = [
        name
        for name, f in names.items()
        if name not in raw and f.default is MISSING and f.default_factory is MISSING
    ]
    if missing:
        raise ConfigError(f"{where} needs {', '.join(missing)}")
    prefix = f"{where}." if where else ""
    return cls(
        **{names[k].name: _convert(v, hints[names[k].name], prefix + k) for k, v in raw.items()}
    )


def _check(config: Config) -> None:
    if config.web.conversation_database and config.web.conversation_dsn_file:
        raise ConfigError("choose one conversation database")
    labels = [radio.label for radio in config.radios]
    if len(set(labels)) != len(labels):
        raise ConfigError("two radios have the same label")
    for radio in config.radios:
        if not radio.label.replace("-", "").isalnum():
            raise ConfigError(f"radio label {radio.label!r}: use letters, digits and hyphens")
        if radio.rate_hz < 0:
            raise ConfigError(f"radio {radio.label}: rate_hz cannot be less than 0")
        _check_gain(radio.gain, {"auto"})
    for plan in config.passes:
        if plan.seconds <= 0 or plan.visits < 1:
            raise ConfigError(f"pass {plan.name}: seconds and visits must be more than zero")
        if any(low >= high for low, high in plan.ranges_mhz):
            raise ConfigError(f"pass {plan.name}: a range must run from low to high")
        _check_gain(plan.gain, {"", "auto"})


def _check_gain(gain: str | float, words: set[str]) -> None:
    if isinstance(gain, str) and gain not in words:
        raise ConfigError(f"gain {gain!r}: use a number or 'auto'")


def load(path: Path | None) -> Config:
    """Read a config file. With no file, everything takes its default."""
    if path is None or not path.exists():
        return Config()
    try:
        raw = tomllib.loads(path.read_text("utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path.name}: {error}") from error
    config = read_table(Config, raw, "")
    _check(config)
    return config
