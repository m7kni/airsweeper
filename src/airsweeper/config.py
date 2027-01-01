"""Settings from config.toml. Every key has a default and an unknown key is an error."""

from __future__ import annotations

import math
import tomllib
import types
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from airsweeper.reductions import GAIN_ERROR as SDRPLAY_GAIN_ERROR
from airsweeper.reductions import Reductions, configured


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Storage:
    reserve_gb: float = 20.0
    limit_gb: float = 0.0
    lossless: bool = False
    delete_oldest: bool = False
    collection: str = ""
    keep_raw: bool = False
    require_loss_report: bool = False


@dataclass(frozen=True, slots=True)
class Retention:
    """Only for wideband copies created by the retain command."""

    enabled: bool = False
    budget_mb: int = 0
    ttl_hours: float = 0.0
    pass_hours: tuple[tuple[str, float], ...] = ()
    pin: tuple[str, ...] = ()
    auto_pin: tuple[str, ...] = ()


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
class AlertTarget:
    url: str
    ntfy_viewer: str = ""
    authorization_file: str = ""


@dataclass(frozen=True, slots=True)
class Faro:
    """Optional browser reporting. An empty URL keeps every bundle unloaded."""

    url: str = ""
    name: str = "airsweeper"
    environment: str = "production"
    sampling_rate: float = 1.0
    tracing: bool = False
    replay: bool = False
    replay_sampling_rate: float = 1.0
    full_text: bool = False


@dataclass(frozen=True, slots=True)
class ViewerMCP:
    enabled: bool = False


@dataclass(frozen=True, slots=True)
class ViewerML:
    """Local model tools, never part of the main Python environment."""

    waveform_directory: str = ""


@dataclass(frozen=True, slots=True)
class Viewer:
    listen: str = "127.0.0.1"
    port: int = 8090
    hosts: tuple[str, ...] = ()
    read_dsn_file: str = ""
    edit_dsn_file: str = ""
    upgrade_dsn_file: str = field(default="", kw_only=True)
    upgrade_volume: str = field(default="", kw_only=True)
    embedding_file: str = ""
    roots: FileRoots = field(default_factory=FileRoots)
    copies: str = ""
    cleaner: tuple[str, ...] = ()
    live: str = ""
    live_streams: bool = False
    export_limit_bytes: int = EXPORT_LIMIT_BYTES
    map_file: str = ""
    alert_webhook: str = ""
    alert_targets: tuple[AlertTarget, ...] = ()
    cot_host: str = ""
    cot_port: int = 8087
    cot_positions: bool = False
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_tags: tuple[str, ...] = ()
    mqtt_names: tuple[str, ...] = ()
    auth: ViewerAuth | None = field(default=None, repr=False)
    rate_limits: dict = field(default_factory=dict)
    faro: Faro = field(default_factory=Faro)
    reference_plan: str = "generic"
    mcp: ViewerMCP = field(default_factory=ViewerMCP, kw_only=True)
    ml: ViewerML = field(default_factory=ViewerML, kw_only=True)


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
class Dmr:
    keyring_file: str = ""


@dataclass(frozen=True, slots=True)
class Location:
    latitude: float
    longitude: float


DEFAULT_SOAPY_DRIVERS = ("bladerf",)
SDRPLAY_MAX_RATE_HZ = 10_000_000
SDRPLAY_RATE_ERROR = "SDRplay single-tuner limit is 10 MS/s"


@dataclass(frozen=True, slots=True)
class Radio:
    """Requested settings, not a report of what the hardware applied."""

    label: str
    driver: str
    serial: str = ""
    rate_hz: int = 0
    gain: str | float = "auto"
    low_hz: int = 0
    high_hz: int = 0
    antenna: str | None = None
    antenna_port: int | None = None
    bias_t: bool | None = None
    ppm: float | None = None
    agc: bool | None = None
    gains: dict[str, float] = field(default_factory=dict, hash=False)
    bandwidth_hz: int | None = None
    direct_sampling: int | None = None
    clock_source: str | None = None
    time_source: str | None = None
    ka9q_group: str = field(default="", repr=False)
    ka9q_port: int = 0
    ka9q_ssrc: int = field(default=0, repr=False)
    ka9q_centre_hz: int = 0
    soapy_driver: str | None = None
    channel: int = 0
    allowed_drivers: tuple[str, ...] = DEFAULT_SOAPY_DRIVERS
    device_args: dict[str, str] = field(default_factory=dict, repr=False, hash=False)
    stream_args: dict[str, int] = field(default_factory=dict, hash=False)
    acq_scale_factor: float | None = None
    attenuation_db: float | None = None
    antenna_type: str = ""
    pre_trigger_s: float = 30.0
    history_bytes: int = 512_000_000
    fm_notch: bool | None = None
    dab_notch: bool | None = None

    def __post_init__(self) -> None:
        # The recorder and live guard reconstruct Radio from JSON, where tuples become lists.
        object.__setattr__(self, "allowed_drivers", tuple(self.allowed_drivers))


ANTENNA_TYPES = ("dipole", "monopole", "biconical", "loop", "discone", "yagi", "vertical")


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
    dmr: Dmr = field(default_factory=Dmr)
    location: Location | None = None
    radios: tuple[Radio, ...] = ()
    passes: tuple[PassPlan, ...] = DEFAULT_PASSES
    bandplan: str = ""
    retention: Retention = field(default_factory=Retention)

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
    if origin is dict:
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be a table")
        _, item_hint = get_args(hint)  # TOML table keys are always strings.
        try:
            return {key: _convert(item, item_hint, where) for key, item in value.items()}
        except ConfigError:
            raise ConfigError(f"{where} values must be {item_hint.__name__}") from None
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


def valid_calibration(factor: float | None, attenuation: float | None) -> bool:
    """A recording has either a complete numeric calibration or none at all."""
    if factor is None or attenuation is None:
        return factor is None and attenuation is None
    return (
        type(factor) in (int, float)
        and 0 < factor < math.inf
        and type(attenuation) in (int, float)
        and 0 <= attenuation < math.inf
    )


def _check(config: Config) -> None:
    policy = config.retention
    if policy.enabled and config.storage.delete_oldest:
        raise ConfigError("derived retention requires storage.delete_oldest = false")
    if policy.budget_mb < 0 or any(
        not 0 <= hours < math.inf for hours in (policy.ttl_hours, *dict(policy.pass_hours).values())
    ):
        raise ConfigError("retention limits must be finite and non-negative")
    if len(dict(policy.pass_hours)) != len(policy.pass_hours):
        raise ConfigError("duplicate retention pass")
    if set(policy.auto_pin) - {"unknown", "decoded", "rare"}:
        raise ConfigError("retention.auto_pin accepts unknown, decoded or rare")
    if config.web.conversation_database and config.web.conversation_dsn_file:
        raise ConfigError("choose one conversation database")
    labels = [radio.label for radio in config.radios]
    if len(set(labels)) != len(labels):
        raise ConfigError("two radios have the same label")
    for radio in config.radios:
        if (
            not math.isfinite(radio.pre_trigger_s)
            or radio.pre_trigger_s < 0
            or radio.history_bytes < 0
        ):
            raise ConfigError(f"radio {radio.label}: invalid pre-trigger duration or byte limit")
        if not radio.label.replace("-", "").isalnum():
            raise ConfigError(f"radio label {radio.label!r}: use letters, digits and hyphens")
        if radio.rate_hz < 0:
            raise ConfigError(f"radio {radio.label}: rate_hz cannot be less than 0")
        if radio.antenna_type and radio.antenna_type not in ANTENNA_TYPES:
            raise ConfigError(f"antenna_type must be one of {', '.join(ANTENNA_TYPES)}")
        if not valid_calibration(radio.acq_scale_factor, radio.attenuation_db):
            raise ConfigError(
                "set a positive acq_scale_factor and non-negative attenuation_db together"
            )
        check_sdrplay_plan(radio, config.passes)
        _check_gain(radio.gain, {"auto"})
        _check_front_end(radio)
        if radio.bias_t:
            same = [
                r for r in config.radios if r.driver == radio.driver and r.serial == radio.serial
            ]
            pair = (
                radio.driver == "sdrplay"
                and len(same) == 2
                and {r.channel for r in same} == {0, 1}
                and all(r.device_args == {"mode": "DT"} for r in same)
            )
            if len(same) != 1 and not pair:
                raise ConfigError("ambiguous serial for antenna power")
        _check_soapy(radio)
        check_ka9q(radio)
    for plan in config.passes:
        if plan.seconds <= 0 or plan.visits < 1:
            raise ConfigError(f"pass {plan.name}: seconds and visits must be more than zero")
        if any(low >= high for low, high in plan.ranges_mhz):
            raise ConfigError(f"pass {plan.name}: a range must run from low to high")
        _check_gain(plan.gain, {"", "auto"})


def sdrplay_reductions(radio: Radio) -> Reductions:
    """Resolve manual stages or IF AGC, leaving model and band checks to the driver."""
    try:
        return configured(radio.gains, agc=bool(radio.agc))
    except ValueError as error:
        raise ConfigError(f"radio {radio.label}: {error}") from error


def is_sdrplay(radio: Radio) -> bool:
    """Recognise local and remote selectors without granting permission to load a module."""
    return (
        radio.driver == "sdrplay"
        or radio.soapy_driver == "sdrplay"
        or (radio.soapy_driver == "remote" and radio.device_args.get("remote:driver") == "sdrplay")
    )


def check_sdrplay_gain(radio: Radio, gain: str | float | None) -> None:
    """Reject a combined user gain before an automatic or inherited choice becomes numeric."""
    if is_sdrplay(radio) and gain not in (None, "", "auto"):
        raise ConfigError(SDRPLAY_GAIN_ERROR)


def check_sdrplay_plan(radio: Radio, passes: tuple[PassPlan, ...]) -> None:
    """Any pass may be assigned to this configured or discovered receiver."""
    check_sdrplay_gain(radio, radio.gain)
    for plan in passes:
        check_sdrplay_gain(radio, plan.gain)


def check_ka9q(radio: Radio) -> None:
    """Require an explicit, complete multicast subscription. Do not resolve host names."""
    if radio.driver != "ka9q":
        if radio.ka9q_group or radio.ka9q_port or radio.ka9q_ssrc or radio.ka9q_centre_hz:
            raise ConfigError("ka9q settings require driver ka9q")
        return
    try:
        multicast = IPv4Address(radio.ka9q_group).is_multicast
    except ValueError:
        multicast = False
    if not multicast or not 1 <= radio.ka9q_port <= 65535 or not 1 <= radio.ka9q_ssrc < 2**32:
        raise ConfigError("ka9q needs an IPv4 multicast group, port and positive 32-bit SSRC")
    if not 1000 <= radio.rate_hz <= 1_000_000_000 or radio.ka9q_centre_hz < radio.rate_hz / 2:
        raise ConfigError("ka9q needs rate_hz and a valid ka9q_centre_hz")
    if radio.gain not in ("auto", 0):
        raise ConfigError("ka9q gain belongs to the sender")


def check_power(radio: Radio) -> None:
    """Only a local receiver's own exact selection can authorise aerial power."""
    if radio.bias_t is None or radio.bias_t is False:
        return
    serial = radio.serial
    if (
        radio.bias_t is not True
        or not serial
        or serial.strip() != serial
        or not serial.isprintable()
        or radio.driver not in {"airspy", "rtlsdr", "sdrplay"}
        or (
            radio.driver == "airspy"
            and (
                len(serial) != 16
                or not set(serial) <= set("0123456789abcdefABCDEF")
                or not int(serial, 16)
            )
        )
        or (radio.driver == "rtlsdr" and radio.direct_sampling)
        or (
            radio.driver == "sdrplay"
            and (
                radio.soapy_driver != "sdrplay"
                or radio.device_args.keys() - {"mode"}
                or radio.device_args.get("mode", "ST") not in {"ST", "DT"}
                or radio.antenna not in {"RX", "Tuner 2 50 ohm"}
                or radio.channel != int(radio.device_args.get("mode") == "DT")
            )
        )
    ):
        raise ConfigError(
            "keep antenna power off unless a supported local radio has its full serial and a suitable input"
        )


def _check_front_end(radio: Radio) -> None:
    where = f"radio {radio.label}"
    if radio.antenna is not None and not _radio_text(radio.antenna):
        raise ConfigError(f"{where}: antenna must be a non-empty name without NUL")
    if radio.antenna_port is not None and radio.antenna_port < 0:
        raise ConfigError(f"{where}: antenna_port cannot be less than 0")
    if radio.ppm is not None and not math.isfinite(radio.ppm):
        raise ConfigError(f"{where}: ppm must be finite")
    if radio.gains and radio.agc and not is_sdrplay(radio):
        raise ConfigError(f"{where}: gains cannot be combined with agc")
    if (
        radio.driver == "rtlsdr"
        and radio.ppm is not None
        and (not float(radio.ppm).is_integer() or not -(2**31) <= radio.ppm < 2**31)
    ):
        raise ConfigError(f"{where}: rtl_sdr needs whole ppm in the signed integer range")
    check_power(radio)
    if radio.driver == "sdrplay":
        sdrplay_reductions(radio)
        if radio.device_args.get("mode") == "DT":
            if radio.rate_hz > 2_000_000 or (radio.bandwidth_hz or 0) > 1_536_000:
                raise ConfigError(f"{where}: above 2 MS/s or 1.536 MHz use one tuner (mode ST)")
        elif radio.rate_hz > SDRPLAY_MAX_RATE_HZ:
            raise ConfigError(f"{where}: {SDRPLAY_RATE_ERROR}")
        elif (radio.bandwidth_hz or 0) > 8_000_000:
            raise ConfigError(f"{where}: SDRplay filter limit is 8 MHz")
    elif radio.fm_notch is not None or radio.dab_notch is not None:
        raise ConfigError(f"{where}: notch filters need sdrplay")
    elif (
        radio.soapy_driver == "hackrf" or radio.device_args.get("remote:driver") == "hackrf"
    ) and radio.gains.keys() - {"lna", "vga"}:
        raise ConfigError(f"{where}: HackRF gains only accepts lna and vga")
    elif radio.gains.keys() - {"lna", "mixer", "vga"}:
        raise ConfigError(f"{where}: gains only accepts lna, mixer and vga")
    if any(not math.isfinite(gain) for gain in radio.gains.values()):
        raise ConfigError(f"{where}: gains must be finite")
    if radio.bandwidth_hz is not None and radio.bandwidth_hz <= 0:
        raise ConfigError(f"{where}: bandwidth_hz must be positive")
    if radio.direct_sampling is not None and (
        radio.driver != "rtlsdr" or radio.direct_sampling not in (0, 1, 2)
    ):
        raise ConfigError(f"{where}: direct_sampling needs rtlsdr and 0 (off), 1 (I) or 2 (Q)")
    for key, value in (("clock_source", radio.clock_source), ("time_source", radio.time_source)):
        if value is not None and value not in {"internal", "external", "gpsdo"}:
            raise ConfigError(f"{where}: {key} must be internal, external or gpsdo")


def _radio_text(value: str) -> bool:
    return bool(value.strip()) and "\0" not in value


def _check_soapy(radio: Radio) -> None:
    where = f"radio {radio.label}"
    driver = radio.soapy_driver
    if radio.driver not in {"soapy", "sdrplay"}:
        if (
            driver is not None
            or radio.channel != 0
            or radio.allowed_drivers != DEFAULT_SOAPY_DRIVERS
            or radio.device_args
            or radio.stream_args
        ):
            raise ConfigError(f"{where}: SoapySDR settings need driver = 'soapy'")
        return
    if radio.channel < 0:
        raise ConfigError(f"{where}: channel cannot be less than 0")
    if any(not _radio_text(name) for name in radio.allowed_drivers):
        raise ConfigError(f"{where}: allowed_drivers needs non-empty names without NUL")
    if driver is None and (radio.channel or radio.device_args or radio.stream_args):
        raise ConfigError(f"{where}: channel and arguments need an explicit soapy_driver")
    if ("bladerf" if driver is None else driver) not in radio.allowed_drivers:
        raise ConfigError(f"{where}: soapy_driver is not in allowed_drivers")
    remote_play = driver == "remote" and radio.device_args.get("remote:driver") == "sdrplay"
    if radio.driver == "sdrplay":
        if driver != "sdrplay" and not remote_play:
            raise ConfigError(
                f"{where}: sdrplay requires an explicit local or remote sdrplay module"
            )
    elif is_sdrplay(radio):
        raise ConfigError(f"{where}: soapy_driver sdrplay needs a separate process")
    if any("bias" in key.lower() for key in radio.device_args):
        raise ConfigError(f"{where}: antenna power must stay off")
    if radio.device_args.keys() & {"driver", "serial", "label"} or any(
        not _radio_text(key) or not _radio_text(value) for key, value in radio.device_args.items()
    ):
        raise ConfigError(f"{where}: invalid device_args")
    if driver == "remote" and "remote" not in radio.device_args:
        raise ConfigError(f"{where}: remote soapy_driver needs an explicit endpoint in device_args")
    if radio.stream_args and (
        driver != "remote"
        or radio.stream_args.keys() - {"remote:mtu", "remote:window"}
        or any(not 0 < value < 2**31 for value in radio.stream_args.values())
    ):
        raise ConfigError(f"{where}: stream_args only accepts positive SoapyRemote MTU and window")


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
