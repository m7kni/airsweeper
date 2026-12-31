"""External decoder programs, their reader names and how to find them locally."""

from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Literal

from airsweeper import diagnostics
from airsweeper.decoder_process import execute
from airsweeper.listen_devices import FAMILIES, FLDIGI


@dataclass(frozen=True, slots=True)
class Program:
    """A local entry point and the readers it can affect, including fallback paths."""

    name: str
    readers: tuple[str, ...]
    version_args: tuple[str, ...] = ()
    banner: str = ""
    location: Literal["path", "sonde", "script", "pool", "module"] = "path"


def _listen(*modes: str) -> tuple[str, ...]:
    return tuple(f"listen-{mode}" for mode in modes)


def _packet(*modes: str) -> tuple[str, ...]:
    return tuple(f"packet-{mode}" for mode in modes)


HARVEST_POOL_VARIABLE = "AIRSWEEPER_HARVEST_DECODER_POOL"
_AMATEUR = FAMILIES["amateur"]
_JS8 = _listen(*(mode for mode in _AMATEUR if mode.startswith("js8")))
_DATV = _listen(*(mode for mode in _AMATEUR if mode.startswith("datv-")))
_DSD = _listen(
    "auto", "dmr", "dpmr", "dstar", "m17", "nxdn48", "nxdn96", "p25-1", "p25-2", "x2-tdma", "ysf"
)
_IRIDIUM = ("packet-iridium", "listen-iridium-sniffer")
_GNU_RADIO = ("packet-iridium", "packet-sat-telemetry")

# Preserve selection order for DSD alternatives. A reader named here may have a fallback,
# or use the program only with an explicit option (e.g. the pool or audio export).
PROGRAMS = {
    item.name: item
    for item in (
        Program("ardopcf", _listen("ardop")),
        Program("atest", _listen(*(mode for mode in _AMATEUR if mode.startswith("packet-")))),
        Program("dsd-neo", _listen("ysf")),
        Program("dsd-fme-neo", tuple(name for name in _DSD if name != "listen-m17")),
        Program("dsd-fme", _DSD),
        Program("dsd-pool", _DSD, location="pool"),
        Program("leandvb", _DATV),
        Program(
            "ffmpeg",
            (
                *_DSD,
                *_DATV,
                *_listen(
                    "am",
                    "airband-am",
                    "military-am",
                    "nfm",
                    "amateur-fm",
                    "repeater-fm",
                    "marine-fm",
                    "business-fm",
                    "short-fm",
                    "broadcast-fm",
                    "usb",
                    "lsb",
                ),
            ),
            ("-version",),
            r"ffmpeg version ",
        ),
        Program("fldigi-benchmark", _listen(*FLDIGI)),
        Program("gnuradio-config-info", _GNU_RADIO, ("--version",)),
        Program("gr_satellites", _packet("sat-telemetry")),
        Program("iridium-extractor", _packet("iridium")),
        Program("iridium-parser.py", _IRIDIUM, location="script"),
        Program("js8", _JS8),
        Program("python3", (*_JS8, *_IRIDIUM), ("--version",), r"Python "),
        Program("js8py", _JS8, location="module"),
        Program(
            "jt9", _listen("fst4", "fst4w", "ft4", "ft8", "jt4", "jt9", "jt65", "msk144", "q65")
        ),
        Program("wsprd", _listen("wspr")),
        Program("multimon-ng", (*_packet("flex"), "viewer-flex")),
        Program("satdump", _packet("hrpt", "lrpt", "inmarsat-c", "orbcomm")),
        Program("satframe", _packet("inmarsat-aero-1200")),
        Program(
            "rtl_433",
            (
                "sensors",
                *_packet("sensor-rtl433", "tyre-rtl433", "toyota-tpms", "eurochron", "x3d"),
            ),
            ("-V",),
            r"rtl_433 version ",
        ),
        Program("rs41mod", _packet("rs41"), location="sonde"),
        Program("dfm09mod", _packet("dfm"), location="sonde"),
        Program("m10mod", _packet("m10"), location="sonde"),
        Program("m20mod", _packet("m20"), location="sonde"),
        Program("imet4iq", _listen("imet4"), location="sonde"),
        Program("imet54mod", _listen("imet54"), location="sonde"),
        Program("lms6Xmod", _listen("lms6"), location="sonde"),
        Program("meisei100mod", _listen("meisei"), location="sonde"),
        Program("welle-cli", _listen("dab-cli"), ("-v",), r"welle-cli "),
        Program("iridium-sniffer", _listen("iridium-sniffer")),
        Program("inmarsat-sniffer", _listen("inmarsat-sniffer")),
        Program("decode_acars_apps", _listen("acars-apps")),
        Program("meshcore-phy", _listen("meshcore-soft")),
        Program("redsea", _listen("rds2")),
        Program("decode_ft8", _listen("ft4-lib", "ft8-lib")),
        Program("rade_rx_iq", _listen("freedv-rade")),
        Program("dumpvdl2", _listen("dumpvdl2"), ("--version",), r"dumpvdl2 "),
        Program("dumphfdl", _listen("dumphfdl"), ("--version",), r"dumphfdl "),
        Program("acarsdec", _listen("acarsdec")),
        Program("readsb", _listen("readsb")),
    )
}


def programs_for(reader: str) -> tuple[str, ...]:
    """Include alternatives and optional helpers, in declaration order."""
    return tuple(item.name for item in PROGRAMS.values() if reader in item.readers)


def dsd_choices(mode: str) -> tuple[str, ...]:
    """Return DSD alternatives in preference order, ending with the historical default."""
    reader = "listen-m17" if mode == "m17" else "listen-ysf" if mode == "ysf" else "listen-dmr"
    return tuple(
        name for name in programs_for(reader) if name.startswith("dsd-") and name != "dsd-pool"
    )


def dsd_program(mode: str) -> str:
    """Select the available voice binary, retaining FME as the default when absent."""
    *alternatives, default = dsd_choices(mode)
    return next((name for name in alternatives if find(name)), default)


def configured_target(name: str) -> str:
    """Return the configured target before probing it, preserving launch-time errors."""
    match PROGRAMS[name].location:
        case "sonde":
            return str(Path(os.getenv("AUTORX_DIR", "/usr/share/radiosonde_auto_rx")) / name)
        case "script":
            return os.getenv("IRIDIUM_PARSER", "/usr/src/iridium-toolkit/iridium-parser.py")
        case "pool":
            return os.getenv(HARVEST_POOL_VARIABLE) or name
        case _:
            return name


def find(name: str, *, path: str | None = None, readable_script: bool = False) -> str | None:
    """Find an executable, or resolve the Iridium script for execution by Python."""
    item = PROGRAMS.get(name)
    if item is None:
        return which(name, path=path)
    target = configured_target(name)
    match item.location:
        case "sonde":
            return which(name, path=path) or which(str(Path(target).absolute()))
        case "script" if readable_script:
            parser = Path(which(target, path=path) or target)
            return str(parser) if parser.is_file() and os.access(parser, os.R_OK) else None
        case "pool" if os.getenv(HARVEST_POOL_VARIABLE):
            return which(str(Path(target).absolute()))
        case "module":
            return None  # Not a subprocess entry point.
        case _:
            return which(target, path=path)


# Only use flags known to exit without opening a receiver or processing a recording.
# For a program without such a flag, provisioners can put its exact version in an
# adjacent <executable>.version file. Never infer an installed version from a pin.
_VERSION = r"(?:[nv]?[0-9][a-zA-Z0-9]*(?:[.+~_-][a-zA-Z0-9]+)+|[0-9a-f]{40})"
_MODULE_PROBE = """
from importlib import metadata, util
if util.find_spec('js8py') is not None:
    print('present')
    try:
        print(metadata.version('js8py'))
    except metadata.PackageNotFoundError:
        pass
"""


def _probe(executable: Path, args: tuple[str, ...]) -> bytes:
    try:
        with TemporaryDirectory() as folder:
            result = execute(
                [str(executable.absolute()), *args],
                timeout=3,
                input=None,
                cwd=folder,
                env=diagnostics.decoder_env(HOME=folder),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
    except OSError, subprocess.SubprocessError:
        return b""
    return b"\n".join((result.stdout, result.stderr))


def _version(item: Program, executable: Path) -> str | None:
    sidecar = executable.with_name(executable.name + ".version")
    # The receipt describes the selected launcher or executable, not another copy on PATH.
    try:
        if sidecar.is_file():
            with sidecar.open("rb") as source:
                receipt = source.read(129)
            if len(receipt) <= 128 and re.fullmatch(
                _VERSION, token := receipt.decode("ascii").strip()
            ):
                return token
    except OSError, UnicodeError:
        pass
    if item.version_args:
        banner = _probe(executable, item.version_args).decode("ascii", errors="replace")
        if match := re.search(
            rf"^{item.banner}({_VERSION})(?=\s|$)", banner, re.MULTILINE | re.IGNORECASE
        ):
            return match[1]
    return None


def inventory() -> dict:
    """Report local presence and exact versions when known, without disclosing paths or logs."""
    rows = []
    for name, item in sorted(PROGRAMS.items()):
        target = find("python3" if item.location == "module" else name, readable_script=True)
        version = None
        if target and item.location == "module":
            found, _, raw = _probe(Path(target), ("-I", "-c", _MODULE_PROBE)).partition(b"\n")
            target = target if found == b"present" else None
            token = raw.decode("ascii", errors="replace").strip()
            version = token if re.fullmatch(_VERSION, token) else None
        elif target:
            version = _version(item, Path(target))
        rows.append(
            {
                "program": name,
                "availability": "present" if target else "missing",
                "version": version,
                "readers": sorted(item.readers),
            }
        )
    return {"architecture": platform.machine(), "programs": rows}
