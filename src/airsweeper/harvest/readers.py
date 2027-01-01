"""Select harvest readers by scan type and report the executables each reader uses."""

from airsweeper.decoder_programs import dsd_program, find, programs_for
from airsweeper.detectors import detectors_by_type
from airsweeper.taxonomy import load

from . import amateur, events
from .decode import EXTRA, PACKETS, registry

# A detector may name several types. Select content readers only for the type it named.
BY_TYPE = {
    **{kind: ("packet-" + kind,) for kind in load() if "packet-" + kind in PACKETS},
    # LMS6 and Meisei use their scan names above. Both iMet waveforms are named imet;
    # the two readers check independently.
    "imet": ("packet-imet4", "packet-imet54"),
    **{mode: ("metadata-" + mode,) for mode in ("dab", "gsm", "lte", "nr", "rds", "umts", "wfm")},
    "gsm-r": ("metadata-gsm",),
    **dict.fromkeys(
        ("sensor-alarm", "sensor-meter", "sensor-other"),
        ("packet-sensor-rtl433",),
    ),
    "sensor-remote": ("packet-sensor-rtl433", "packet-enocean"),
    "sensor-weather": ("packet-sensor-rtl433", "packet-eurochron"),
    "sensor-tyre": ("packet-tyre-rtl433",),
    "homematic": ("packet-e9ca",),
    "ppm-24": ("packet-repeated-ppm",),
    # The measured pulse layout can outrank Eurochron's unchecked model hint.
    "ppm-36": ("packet-repeated-ppm", "packet-eurochron"),
    "fsk-2504": ("packet-fsk-2504", "packet-countdown-fsk"),
    "fsk-length-30k": ("packet-fsk-30000",),
    "polled-fsk-20k": ("packet-polled-20000",),
    "qam-packet-10k": ("packet-qam-10000",),
    "ax25-1200": ("packet-ax25",),
    "ax25-9600": ("packet-ax25",),
    "aprs": ("packet-ax25", "listen-aprs"),
    "pocsag": ("packet-pocsag", "packet-pocsag-512-batch"),
    "am-voice": ("listen-am",),
    "nfm-voice": ("listen-nfm", "packet-dcs"),
    **dict.fromkeys(
        ("mdc1200", "fleetsync", "dtmf", "zvei", "ccir", "eea"),
        (f"listen-{events.FM_SIGNALLING}",),
    ),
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
    "dvb-t2": ("dvbt2-l1",),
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
    "listen-wefax": "Choose the weather fax USB dial and tune 1900 Hz above it.",
    **dict.fromkeys(
        (
            "packet-beacon-homing",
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
    **dict.fromkeys(
        ("packet-msf60", "packet-dcf77", "packet-dgps"),
        "Choose a single beacon channel. These readers do not identify signals in a sweep.",
    ),
    "packet-sat-telemetry": "Provide the satellite transmitter and pass.",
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


def matches_model(name: str, protocols: set[str]) -> bool:
    """A sensor group is not enough to select a model-specific reader."""
    if name == "packet-enocean":
        return "EnOcean-ERP1" in protocols
    if name == "packet-eurochron":
        return "Eurochron-TH" in protocols
    return True


def programs(name):
    """List required executables without starting any decoder."""
    if name in registry():
        return registry()[name].needs
    if name not in EXTRA:
        return ()
    mode = name.removeprefix("listen-")
    if mode in amateur.CALLS - events.ANALOGUE:
        return ("ffmpeg", dsd_program(mode))
    return tuple(
        program
        for program in programs_for(name)
        if program not in {"gnuradio-config-info", "js8py"}
        and not (name == "packet-iridium" and program == "python3")
    )


def tools(names):
    """Report executable presence on this node, without exposing the search paths."""
    for name in sorted(set(names)):
        for program in programs(name):
            yield name, program, find(program) is not None
