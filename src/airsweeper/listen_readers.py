"""Private single-channel readers. Discovery does not import optional demodulators."""

from importlib import import_module
from importlib.util import find_spec

# Explicit offline modes, not harvest readers. Values are the device family and channel rate.
OFFLINE_PICTURE_READERS = {"wefax": ("amateur", 12000)}

_PULSES = ("repeated-ppm", "fsk-30000", "fsk-2504", "polled-20000")
_FAMILIES = {
    "listen_satellite": ("beacon-406", "beacon-homing"),
    "listen_modes": ("ads-b", "mode-s"),
    "listen_uat": ("uat",),
    "listen_sondes": ("rs41", "dfm", "m10", "m20"),
    "listen_space": ("lrpt", "hrpt", "orbcomm", "inmarsat-c", "iridium", "sat-telemetry"),
    "listen_pulses": _PULSES,
    "listen_waveforms": (
        "slotted-fsk",
        "countdown-fsk",
        "repeated-block-fsk",
        "short-sync-fsk",
        "paired-mark-ook",
    ),
    "listen_pulse_train": ("pulse-12",),
    "listen_ffsk_sync": ("ffsk-3b28",),
    "listen_paging": ("pocsag", "flex"),
    "listen_lj1200": ("lj1200",),
    "listen_paging_batch": ("pocsag-512-batch",),
    "listen_packet": ("ax25",),
    "listen_packet_fec": ("il2p", "fx25"),
    "listen_sigfox": ("sigfox",),
    "listen_srd": (
        "fhss-23000",
        "e9ca",
        "si443x",
        "paired-fsk",
        "paired-2400",
        "cc-50000",
        "cc-76800",
        "v23-kermit",
        "manchester-7812",
    ),
    "listen_qam_packet": ("qam-10000",),
    "listen_enocean": ("enocean",),
    "listen_meters": ("mbus-2400", "mbus-n-b", "wmbus", "knx-rf", "wize-ld1200", "zigbee-subghz"),
    "listen_home": ("zwave", "ramses2", "x3d"),
    "listen_sensors": (
        "toyota-tpms",
        "telemetry-crc8",
        "eurochron",
        "sensor-rtl433",
        "tyre-rtl433",
    ),
    "listen_mesh": ("lora", "lorawan", "meshtastic", "meshcore"),
    "listen_sgb": ("beacon-406-sgb",),
    "listen_dsc": ("dsc-vhf", "dsc-mf"),
    "listen_acars": ("acars",),
    "listen_vdlreader": ("vdl2",),
    "listen_dme": ("dme",),
    "listen_nav_ident": ("nav-ident",),
}
PACKET_READERS = {
    mode: module
    for module, modes in _FAMILIES.items()
    if find_spec(f"airsweeper.{module}") is not None
    for mode in modes
}
# These can return rows without a check. A burst of qam-10000 has one if its code passes.
MEASUREMENT_READERS = {
    k: v
    for k, v in PACKET_READERS.items()
    if k
    in (
        "dme",
        "nav-ident",
        "eurochron",
        "beacon-homing",
        "pulse-12",
        "ffsk-3b28",
        "qam-10000",
        *_PULSES,
    )
}
# The file bank cuts narrow channels. Only advertise modes it can carry.
NARROW_MODES = tuple(
    mode
    for mode in PACKET_READERS
    if mode
    in {
        "dsc-vhf",
        "dsc-mf",
        "acars",
        "vdl2",
        "pocsag",
        "lj1200",
        "flex",
        "pocsag-512-batch",
        "ax25",
        "il2p",
        "fx25",
        "mbus-2400",
        "mbus-n-b",
        "wize-ld1200",
        "v23-kermit",
    }
)


def reader(mode: str):
    if mode not in PACKET_READERS:
        raise ValueError("unknown packet mode")
    return import_module(f"airsweeper.{PACKET_READERS[mode]}")


class ReaderError(ValueError):
    """An external process failed. The channel can be retried."""
