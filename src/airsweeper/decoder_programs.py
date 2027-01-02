"""External decoder programs, their reader names and how to find them locally."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Literal

from airsweeper import decoder_extra, decoder_kit, diagnostics
from airsweeper.decoder_process import execute
from airsweeper.listen_devices import FAMILIES, FLDIGI


@dataclass(frozen=True, slots=True)
class Download:
    """A publisher's pinned file for an explicit installer only."""

    machine: str
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class Program:
    """A local entry point and the readers it can affect, including fallback paths."""

    name: str
    readers: tuple[str, ...]
    version_args: tuple[str, ...] = ()
    banner: str = ""
    location: Literal["path", "sonde", "script", "pool", "module", "kit"] = "path"
    licence: str = ""
    reason: str = ""
    expected_version: str = ""
    downloads: tuple[Download, ...] = ()
    terms: str = ""
    prefer_extra: bool = False
    optional_readers: tuple[str, ...] = ()

    @property
    def download(self) -> Download | None:
        """Only offer a pinned release for the running platform."""
        if platform.system() != "Linux":
            return None
        return next((d for d in self.downloads if d.machine == platform.machine()), None)

    @property
    def pin(self) -> str | None:
        """The receipt to expect, not evidence of the installed version."""
        return self.expected_version or None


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
        Program(
            "ardopcf",
            _listen("ardop"),
            licence="MIT project, check third-party terms",
            reason="Not cleared for redistribution with all its components.",
            expected_version="1.0.4.1.3",
            terms="https://github.com/pflarue/ardop/blob/1.0.4.1.3/LICENSE "
            "and https://github.com/pflarue/ardop/tree/1.0.4.1.3/lib",
            # SHA-256 of the publisher's raw release assets 203268675 and 203268699.
            downloads=(
                Download(
                    "x86_64",
                    "https://github.com/pflarue/ardop/releases/download/1.0.4.1.3/ardopcf_amd64_Linux_64",
                    "caf256ca1138ea992323bf8c6729a06aaaacb1b62181d0a7b2abba3dffaa9ad8",
                ),
                Download(
                    "aarch64",
                    "https://github.com/pflarue/ardop/releases/download/1.0.4.1.3/ardopcf_arm_Linux_64",
                    "07da7b081b1ae9e230e391de7d31c0f36b2a30d219963c1d52d70c76f15554ee",
                ),
            ),
        ),
        Program("atest", _listen(*(mode for mode in _AMATEUR if mode.startswith("packet-")))),
        Program(
            "dsd-neo",
            _listen("ysf"),
            licence="GPL-3.0-or-later contributions, separate component terms",
            reason="The reference source includes a non-commercial component.",
            terms="https://github.com/arancormonk/dsd-neo/blob/56d5405c2af950d1ed4210a639c648fbb45b15b5/COPYRIGHT",
            expected_version="56d5405c2af950d1ed4210a639c648fbb45b15b5",
        ),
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
        # Shipped helpers, not the audio ffmpeg or an active TETRAPOL reader.
        Program("ffmpeg-video", ()),
        Program("tetrapol_dump", ()),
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
        Program("multimon-ng", ("viewer-flex",), optional_readers=_packet("flex")),
        Program("satdump", _packet("hrpt", "lrpt", "inmarsat-c", "orbcomm")),
        Program(
            "satframe",
            _packet(
                "inmarsat-aero-600",
                "inmarsat-aero-1200",
                "inmarsat-aero-10500",
                "inmarsat-aero-8400",
            ),
        ),
        Program(
            "rtl_433",
            (
                "sensors",
                *_packet("sensor-rtl433", "tyre-rtl433", "toyota-tpms", "eurochron", "x3d"),
            ),
            ("-V",),
            r"rtl_433 version ",
            prefer_extra=True,
        ),
        Program("rs41mod", _packet("rs41"), location="sonde"),
        Program("dfm09mod", _packet("dfm"), location="sonde"),
        Program("m10mod", _packet("m10"), location="sonde"),
        Program("m20mod", _packet("m20"), location="sonde"),
        Program("imet4iq", (*_listen("imet4"), *_packet("imet4")), location="sonde"),
        Program("imet54mod", (*_listen("imet54"), *_packet("imet54")), location="sonde"),
        Program("lms6Xmod", (*_listen("lms6"), *_packet("lms6")), location="sonde"),
        Program("meisei100mod", (*_listen("meisei"), *_packet("meisei")), location="sonde"),
        Program("welle-cli", _listen("dab-cli"), ("-v",), r"welle-cli "),
        Program("iridium-sniffer", _listen("iridium-sniffer")),
        Program("inmarsat-sniffer", _listen("inmarsat-sniffer")),
        Program("decode_acars_apps", _listen("acars-apps")),
        Program("meshcore-phy", _listen("meshcore-soft"), optional_readers=_packet("meshcore")),
        Program("redsea", _listen("rds2")),
        Program("decode_ft8", _listen("ft4-lib", "ft8-lib")),
        Program("rade_rx_iq", _listen("freedv-rade")),
        Program("dumpvdl2", _listen("dumpvdl2"), ("--version",), r"dumpvdl2 "),
        Program("dumphfdl", _listen("dumphfdl"), ("--version",), r"dumphfdl "),
        Program("acarsdec", _listen("acarsdec")),
        Program("readsb", _listen("readsb")),
        Program(
            "sdrplay",
            ("SDRplay receiver",),
            location="kit",
            licence="SDRplay API licence (sdrplay_license.txt), effective 12 January 2021",
            reason="SDRplay radios only. No clear redistribution right. Section 6 may send device details to SDRplay without notice. Keep the receiving container offline.",
            terms="https://sdrplay.com/hardware-api/",
            expected_version="3.15.2",
            downloads=tuple(
                Download(
                    machine,
                    "https://www.sdrplay.com/software/SDRplay_RSP_API-Linux-3.15.2.run",
                    decoder_kit.SHA256["SDRplay_RSP_API-Linux-3.15.2.run"],
                )
                for machine in ("x86_64", "aarch64")
            ),
        ),
    )
}


def programs_for(reader: str, *, include_optional: bool = False) -> tuple[str, ...]:
    """List tools in declaration order. Opt in to fallbacks that preflight need not require."""
    return tuple(
        item.name
        for item in PROGRAMS.values()
        if reader in item.readers or (include_optional and reader in item.optional_readers)
    )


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


def _installed(item: Program, path: str | None, readable_script: bool) -> str | None:
    name = item.name
    target = configured_target(name)
    match item.location:
        case "sonde":
            return which(name, path=path) or which(str(Path(target).absolute()))
        case "script" if readable_script:
            parser = Path(which(target, path=path) or target)
            return str(parser) if parser.is_file() and os.access(parser, os.R_OK) else None
        case "pool" if os.getenv(HARVEST_POOL_VARIABLE):
            return which(str(Path(target).absolute()))
        case "module" | "kit":
            return None  # Not a subprocess entry point.
        case _:
            return which(target, path=path)


# Only use flags known to exit without opening a receiver or processing a recording.
# For a program without such a flag, provisioners can put its exact version in an
# adjacent <executable>.version file. Never infer an installed version from a pin.
_VERSION = r"(?:[nv]?[0-9][a-zA-Z0-9]*(?:[.+~_-][a-zA-Z0-9]+)+|[0-9a-f]{40})"
_MODULE_PROBE = """
from importlib import metadata, util
from pathlib import Path
if spec := util.find_spec('js8py'):
    print('present')
    try:
        print(metadata.version('js8py'))
    except metadata.PackageNotFoundError:
        print()
    print(Path(spec.origin).resolve() if spec.origin else '')
"""


_BUNDLE = Path("/opt/decoders")
_MANIFEST = Path("/usr/share/doc/airsweeper/decoder-manifest.json")


def _image_programs() -> dict:
    try:
        data = json.loads(_MANIFEST.read_bytes())
    except OSError, ValueError:
        return {}
    if (
        isinstance(data, dict)
        and data.get("format") == 1
        and data.get("layout") == str(_BUNDLE)
        and isinstance(data.get("programs"), dict)
    ):
        return data["programs"]
    return {}


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _matches_launcher(name: str, target: Path, payload: Path) -> bool:
    if target == payload:
        return True
    launcher = _BUNDLE / "bin" / name
    if name == "fldigi-benchmark" and target == Path("/usr/local/bin/fldigi-benchmark"):
        if target.read_bytes() != (
            b"#!/bin/sh\nexport FONTCONFIG_FILE=/etc/fldigi-fonts.conf\n"
            b'exec /usr/bin/xvfb-run -a /opt/decoders/bin/fldigi-benchmark "$@"\n'
        ):
            return False
    elif target != launcher:
        return False
    if launcher.resolve(strict=True) != launcher:
        return False
    relative = payload.relative_to(_BUNDLE / "root")
    return launcher.read_bytes() in (
        f'#!/bin/sh\nexec /opt/decoders/run {relative} "$@"\n'.encode(),
        (
            "#!/bin/sh\nexport PYTHONHOME=/opt/decoders/root/usr "
            "PYTHONPATH=/opt/decoders/root/usr/lib/python3/dist-packages PYTHONDONTWRITEBYTECODE=1\n"
            f'exec /opt/decoders/run usr/bin/python3 /opt/decoders/root/{relative} "$@"\n'
        ).encode(),
    )


def _image_version(name: str, target: Path, record: dict, origin: str = "") -> str | None:
    """Match the selected file and the image verifier's architecture-specific digest."""
    arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
    if (
        not arch
        or not isinstance(record, dict)
        or record.get("result") not in ("candidate", "included")
    ):
        return None
    try:
        payload = _BUNDLE / "root" / record["path"]
        if not payload.is_relative_to(_BUNDLE / "root") or payload.resolve(strict=True) != payload:
            return None
        if name == "js8py":
            # The isolated interpreter reports the selected module, not just installed metadata.
            package = payload / "lib/python3.14/site-packages/js8py"
            if target != Path("/opt/airsweeper/bin/python3") or origin != str(
                package / "__init__.py"
            ):
                return None
            sources = sorted(p.relative_to(package).as_posix() for p in package.rglob("*.py"))
            lines = "".join(f"{_digest(package / source)}  {source}\n" for source in sources)
            digest = hashlib.sha256(lines.encode()).hexdigest()
            if _digest(package / "jsc_map.pickle") != record["sha256_jsc_map_pickle"]:
                return None
        else:
            if not _matches_launcher(name, target.resolve(strict=True), payload):
                return None
            digest = _digest(payload)
        version = record["version"]
        if digest == record[f"sha256_{arch}"] and isinstance(version, str):
            return version
    except OSError, ValueError, KeyError, TypeError:
        pass
    return None


def _probe(executable: Path, args: tuple[str, ...]) -> bytes:
    try:
        # An operator may also have put the mount on PATH.
        mount = decoder_extra.directory()
        if executable.absolute().is_relative_to(
            mount.absolute()
        ) or executable.resolve().is_relative_to(mount.resolve()):
            return b""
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


def _receipt(executable: Path) -> str | None:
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
    return None


def _version(item: Program, executable: Path, *, probe: bool) -> str | None:
    if receipt := _receipt(executable):
        return receipt
    if probe and item.version_args:
        banner = _probe(executable, item.version_args).decode("ascii", errors="replace")
        if match := re.search(
            rf"^{item.banner}({_VERSION})(?=\s|$)", banner, re.MULTILINE | re.IGNORECASE
        ):
            return match[1]
    return None


def _override(item: Program) -> str:
    return "AIRSWEEPER_PREFER_" + re.sub("[^A-Z0-9]", "_", item.name.upper())


def lookup_variables() -> set[str]:
    """Limit worker preflight overrides to settings read by program selection."""
    return {
        "PATH",
        "IRIDIUM_PARSER",
        "AUTORX_DIR",
        HARVEST_POOL_VARIABLE,
        decoder_extra.DIRECTORY_VARIABLE,
        *(_override(item) for item in PROGRAMS.values() if item.location != "kit"),
    }


def _extra(item: Program, readable_script: bool) -> tuple[str | None, str, str | None]:
    if item.location in ("module", "kit"):
        return None, "missing", None
    target, state = decoder_extra.inspect(
        item.name, script=item.location == "script" and readable_script
    )
    if not target:
        return None, state, None
    receipt = target.with_name(target.name + ".version")
    if receipt.is_symlink():
        return None, "wrong_version", None
    version = _receipt(target)
    if (receipt.exists() and not version) or (version and item.pin and version != item.pin):
        return None, "wrong_version", version
    return str(target), state, version


def extra_state(item: Program) -> str:
    """Check a local installation including its receipt without running a probe."""
    if item.location == "kit":
        return decoder_kit.inspect(decoder_extra.directory() / item.name)
    return _extra(item, True)[1]


def _prefer_extra(item: Program, installed: str | None) -> bool:
    return not installed or item.prefer_extra or os.getenv(_override(item)) == "1"


def find(name: str, *, path: str | None = None, readable_script: bool = False) -> str | None:
    """Prefer a usable extra for rtl_433 or when the operator opts in."""
    item = PROGRAMS.get(name)
    if not item:
        return which(name, path=path)
    installed = _installed(item, path, readable_script)
    if not _prefer_extra(item, installed):
        return installed
    return _extra(item, readable_script)[0] or installed


def optional_fingerprint(name: str) -> str:
    """Identify the selected optional tool without running it or disclosing its path."""
    selected = find(name)
    if selected is None:
        return "absent"
    target = Path(selected)
    record = _image_programs().get(name, {})
    if _image_version(name, target, record):
        # All architectures in one verified bundle share this receipt.
        return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    try:
        return _digest(target)
    except OSError:
        return "unreadable"


def command_for(command: list[str]) -> list[str]:
    """Resolve registered bare decoder names only, leaving explicit commands alone."""
    if (
        command
        and (item := PROGRAMS.get(command[0]))
        and _prefer_extra(item, _installed(item, None, False))
    ):
        target = _extra(item, False)[0]
        if target:
            return [target, *command[1:]]
    return command


def inventory(*, extras_only: bool = False, probe: bool = True) -> dict:
    """Report local presence and versions without disclosing paths or logs.

    With probe=False, use file checks and receipts only. Omit unchecked Python modules.
    """
    rows = []
    image = _image_programs() if probe else {}
    for name, item in sorted(PROGRAMS.items()):
        if not probe and item.location == "module":
            continue
        extra, state, receipt = _extra(item, True)
        if extras_only and not (item.reason or item.prefer_extra) and state == "missing":
            continue
        installed = _installed(item, None, True) if item.location != "module" else find("python3")
        override = _override(item)
        selected = extra if _prefer_extra(item, installed) else None
        target = selected or installed
        version = None
        if selected:
            version = receipt
        elif target and item.location == "module":
            found, _, raw = _probe(Path(target), ("-I", "-c", _MODULE_PROBE)).partition(b"\n")
            target = target if found == b"present" else None
            token, _, origin = raw.decode("ascii", errors="replace").partition("\n")
            if target:
                version = _image_version(name, Path(target), image.get(name, {}), origin.strip())
                if not version and re.fullmatch(_VERSION, token):
                    version = token
        elif target:
            version = _version(item, Path(target), probe=probe)
            if probe and not version and name != "rtl_433":
                version = _image_version(name, Path(target), image.get(name, {}))
        action = decoder_extra.ACTIONS[state]
        source = "extra" if selected else "installed" if target else "missing"
        if item.location == "kit":
            state = extra_state(item)
            action = decoder_kit.ACTIONS[state]
            source = "extra" if state == "installed" else "missing"
            if state == "installed":
                receipt = version = item.pin
        elif extra and not selected:
            action = f"Set {override}=1 to use the extra copy."
        elif installed and state == "missing":
            action = decoder_extra.ACTIONS["ready"]
        elif selected and item.pin and not receipt:
            action = "Check the version manually or add a .version receipt."
        rows.append(
            {
                "program": name,
                "availability": "missing" if source == "missing" else "present",
                "version": version,
                "readers": sorted((*item.readers, *item.optional_readers)),
                **(
                    {"optional_readers": sorted(item.optional_readers)}
                    if item.optional_readers
                    else {}
                ),
                "source": source,
                "extra_state": state,
                "extra_version": receipt,
                "expected_version": item.pin,
                "licence": item.licence or None,
                "reason": item.reason or None,
                "terms": item.terms or None,
                "download_available": item.download is not None,
                "override": None if item.location == "kit" or item.prefer_extra else override,
                "local_kit": item.location == "kit",
                "action": action,
            }
        )
    return {"architecture": platform.machine(), "programs": rows}
