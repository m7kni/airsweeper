"""Select harvest readers by scan type and report the executables each reader uses."""

import os
import shutil
from pathlib import Path

from airsweeper.detectors import detectors_by_type
from airsweeper.listen.decoder import Dsd
from airsweeper.listen_devices import FLDIGI
from airsweeper.taxonomy import load

from . import amateur, events
from .decode import EXTRA, PACKETS, registry

# A detector may name several types. Select content readers only for the type it named.
BY_TYPE = {
    **{kind: ("packet-" + kind,) for kind in load() if "packet-" + kind in PACKETS},
    **{mode: ("metadata-" + mode,) for mode in ("dab", "gsm", "lte", "nr", "rds", "umts", "wfm")},
    **dict.fromkeys(
        ("sensor-alarm", "sensor-meter", "sensor-other", "sensor-remote", "sensor-weather"),
        ("packet-sensor-rtl433",),
    ),
    "sensor-tyre": ("packet-tyre-rtl433",),
    "homematic": ("packet-e9ca",),
    "ppm-24": ("packet-repeated-ppm",),
    "ppm-36": ("packet-repeated-ppm",),
    "fsk-2504": ("packet-fsk-2504", "packet-countdown-fsk"),
    "fsk-length-30k": ("packet-fsk-30000",),
    "polled-fsk-20k": ("packet-polled-20000",),
    "qam-packet-10k": ("packet-qam-10000",),
    "ax25-1200": ("packet-ax25",),
    "aprs": ("packet-ax25", "listen-aprs"),
    "am-voice": ("listen-am",),
    "nfm-voice": ("listen-nfm", "packet-dcs"),
    "dmr": ("listen-dmr", "packet-dmr"),
    "dmr-short-lc": ("packet-dmr",),
    "dmr-tier3": ("packet-dmr",),
    "dpmr": ("listen-dpmr", "listen-dpmr-data"),
    "dstar": ("listen-dstar", "listen-dstar-data"),
    "ysf": ("listen-ysf", "listen-fusion-data"),
    "m17": ("listen-m17", "listen-m17-data"),
    "nxdn": ("listen-nxdn48", "listen-nxdn96", "listen-nxdn-data"),
    "p25-1": ("listen-p25-1", "listen-p25-data"),
    "p25-2": ("listen-p25-2", "listen-p25-data"),
    "p25-control": ("listen-p25-data",),
    "tetra-down": ("listen-tetra-bsch",),
    "edacs": ("listen-edacs",),
    "smartnet": ("listen-smartnet",),
    "mpt1327": ("mpt",),
    "telemetry-4fsk": ("telemetry-4fsk",),
    "rfid-uhf": ("gen2-query",),
    "dvb-t": ("dvbt-tps",),
    "vor": ("packet-nav-ident",),
    "ndb": ("packet-nav-ident",),
    "ils": ("packet-nav-ident",),
}

# Each exception needs an operator decision that a scan alone cannot supply.
MANUAL = {
    **dict.fromkeys(
        ("listen-" + mode for mode in amateur.AMATEUR),
        "Choose the exact amateur mode, dial or admission evidence.",
    ),
    **dict.fromkeys(
        (
            "listen-airband-am",
            "listen-military-am",
            "listen-amateur-fm",
            "listen-business-fm",
            "listen-repeater-fm",
            "listen-marine-fm",
            "listen-short-fm",
        ),
        "Choose a service profile for this voice channel.",
    ),
    **dict.fromkeys(("listen-usb", "listen-lsb"), "Choose the sideband and dial frequency."),
    **dict.fromkeys(
        (
            "packet-beacon-homing",
            "packet-enocean",
            "packet-eurochron",
            "packet-slotted-fsk",
            "packet-short-sync-fsk",
            "packet-paired-mark-ook",
            "packet-repeated-block-fsk",
            "listen-x2-tdma",
        ),
        "No distinct scan type for this mode.",
    ),
    "listen-auto": "Choose automatic voice search explicitly on ambiguous channels.",
    "packet-inmarsat-aero-1200": "Choose a known 1200 bit/s Aero channel; the sweep cannot identify it.",
    "packet-sat-telemetry": "Provide the satellite transmitter and pass.",
    "packet-pocsag-512-batch": "Choose a known 512 baud batch.",
    "metadata-wcdma": "The scan names UMTS instead.",
    "carrier-keying": "Choose a carrier and observation interval.",
    "observe": "Choose an unclassified passband to measure.",
}


def selection(detectors_only):
    """Keep the detector declarations and add readers available in this installation."""
    mapping = {
        kind: [name for name in names if name in registry()]
        for kind, names in detectors_by_type().items()
    }
    if not detectors_only:
        for kind, names in BY_TYPE.items():
            mapping.setdefault(kind, []).extend(name for name in names if name in EXTRA)
    return mapping


def programs(name):
    """List required executables without starting any decoder."""
    if name in registry():
        return registry()[name].needs
    if name.startswith("listen-"):
        mode = name[7:]
        if mode in amateur.CALLS:
            return ("ffmpeg",) if mode in events.ANALOGUE else ("ffmpeg", Dsd.program(mode))
        if mode in FLDIGI:
            return ("fldigi-benchmark",)
        if mode.startswith("js8"):
            return ("js8", "python3")
        if mode == "wspr":
            return ("wsprd",)
        if mode in amateur.PERIOD:
            return ("jt9",)
        if mode.startswith("packet-"):
            return ("atest",)
        if mode == "ardop":
            return ("ardopcf",)
        if mode.startswith("datv-"):
            return ("leandvb", "ffmpeg")
    if name in {"packet-rs41", "packet-dfm", "packet-m10", "packet-m20"}:
        from airsweeper.listen_sondes import PROGRAMS

        return (PROGRAMS[name[7:]][0],)
    if name in {
        "packet-sensor-rtl433",
        "packet-tyre-rtl433",
        "packet-toyota-tpms",
        "packet-eurochron",
        "packet-x3d",
    }:
        return ("rtl_433",)
    if name in {"packet-hrpt", "packet-lrpt", "packet-inmarsat-c", "packet-orbcomm"}:
        return ("satdump",)
    if name == "packet-inmarsat-aero-1200":
        from airsweeper.listen_aero import PROGRAM

        return (PROGRAM,)
    if name == "packet-sat-telemetry":
        return ("gr_satellites",)
    if name == "packet-iridium":
        return ("iridium-extractor", "iridium-parser.py")
    if name == "packet-flex":
        return ("multimon-ng",)
    return ()


def tools(names):
    """Report executable presence on this node, without exposing the search paths."""
    for name in sorted(set(names)):
        for program in programs(name):
            target = program
            if program == "iridium-parser.py":
                target = os.getenv("IRIDIUM_PARSER", "/usr/src/iridium-toolkit/iridium-parser.py")
            if name in {"packet-rs41", "packet-dfm", "packet-m10", "packet-m20"}:
                folder = Path(os.getenv("AUTORX_DIR", "/usr/share/radiosonde_auto_rx"))
                target = shutil.which(program) or str(folder / program)
            yield name, program, bool(shutil.which(target))
