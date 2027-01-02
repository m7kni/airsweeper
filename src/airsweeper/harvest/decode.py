"""Apply selected channel detectors. Keep private output separate from telemetry."""

from __future__ import annotations

import hashlib
import inspect
import json
import multiprocessing as mp
import os
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import cache
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryFile

import numpy as np

from airsweeper import (
    decoder_programs,
    diagnostics,
    dmr_keyring,
    listen_dmr,
    listen_fields,
    telemetry,
)
from airsweeper.channel import Channel
from airsweeper.detectors import detectors, missing_programs
from airsweeper.detectors.base import ChannelDetector, Context
from airsweeper.detectors.broadcast import BroadcastFm, RdsChecks, Service
from airsweeper.detectors.mains import MainsBurst
from airsweeper.listen_devices import BEACON_CONTEXT, DEVICES
from airsweeper.listen_readers import OFFLINE_PACKET_RATES, ReaderError
from airsweeper.model import Certainty, Evidence
from airsweeper.naming import check
from airsweeper.packet_protocols import CLEAR_BROADCAST_RATES
from airsweeper.picture_rules import SATELLITE_VARIANTS
from airsweeper.sigmf import Meta, RecordingError
from airsweeper.taxonomy import load

from . import (
    amateur,
    amateur_policy,
    association,
    broadcast,
    checkpoint,
    copies,
    events,
    mobile,
    progress,
    satellite,
    signalling,
    slices,
)
from . import calls as assembly
from .bursts import BurstPass
from .stream import IQ, PowerBuffer, Tuning, passes, windows
from .timebeacons import ClockJoin, DgpsJoin


def packet_modules() -> dict[str, str]:
    return {
        **listen_fields.PACKET_READERS,
        "dmr": "listen_dmr",
        "pocsag": "listen_paging",
        "flex": "listen_paging",
        "dcs": "listen_squelch",
    }


MODULES = packet_modules()
PACKETS = {"mpt", "telemetry-4fsk", "packet-pocsag", "packet-flex", "packet-dmr"} | {
    f"packet-{name}" for name in MODULES.keys() | set(listen_fields.PACKET_MODES)
}
AUDIO = amateur.CALLS | {"aprs"}
DECLARED = {f"metadata-{name}" for name in events.METADATA}
SIGNALLING = {
    "fusion-data",
    "tetra-bsch",
    "dstar-data",
    "m17-data",
    "p25-data",
    "smartnet",
    "edacs",
    "dpmr-data",
    "nxdn-data",
}
EXTRA = (
    set(signalling.MODULES)
    | PACKETS
    | DECLARED
    | {"observe", f"listen-{events.FM_SIGNALLING}"}
    | {f"listen-{mode}" for mode in AUDIO | SIGNALLING | amateur.AMATEUR | {amateur.WEFAX}}
)


@cache
def registry() -> dict[str, ChannelDetector]:
    return {d.name: d for d in detectors() if d.scope == "channel"}


def reader_version(name: str) -> int:
    if name not in EXTRA:
        return registry()[name].version
    if name.startswith("listen-") and name[7:] in amateur.AMATEUR | {amateur.WEFAX}:
        from airsweeper.listen_amateur import VERSION

        return VERSION
    module = "listen_mpt" if name == "mpt" else MODULES.get(name.removeprefix("packet-"))
    if module and name in PACKETS:
        return int(getattr(import_module("airsweeper." + module), "VERSION", 1))
    return 1


@dataclass(frozen=True)
class ReaderContext:
    """Time in seconds needed by both the streaming and saved-cut paths."""

    before: int = 0
    ahead: float = 0
    packet_history: type | None = None
    adjacent: bool = False

    @property
    def owns_overlap(self) -> bool:
        return bool(self.before and self.ahead)


def reader_context(name: str) -> ReaderContext:
    if name in {"listen-nfm", f"listen-{events.FM_SIGNALLING}"}:
        from airsweeper.listen.tones import DTMF_LOOKAHEAD

        return ReaderContext(amateur.HISTORY["nfm"], DTMF_LOOKAHEAD, adjacent=True)
    if name.startswith("listen-"):
        mode = name[7:]
        if mode == amateur.WEFAX:
            return ReaderContext(amateur.FAX_HISTORY, amateur.FAX_AHEAD)
        return ReaderContext(
            amateur.HISTORY.get(mode, 0),
            amateur.RIGHT.get(mode, 0),
            adjacent=mode in amateur.CALLS and mode != "broadcast-fm",
        )
    if name == "packet-dmr":
        from airsweeper.listen_dmr import DATA_LOOKAHEAD

        return ReaderContext(1, DATA_LOOKAHEAD, events.DmrJoin)
    if name == "packet-si443x":
        seconds = events.MultiPartPacketJoin.HISTORY_SECONDS
        return ReaderContext(seconds, seconds, events.MultiPartPacketJoin)
    mode = name.removeprefix("packet-")
    if name in PACKETS and mode in BEACON_CONTEXT:
        before, ahead = BEACON_CONTEXT[mode]
        return ReaderContext(before, ahead, DgpsJoin if mode == "dgps" else ClockJoin)
    if ahead := events.LONG_PACKET_LOOKAHEAD.get(name):
        # The planner loads whole cuts; the join keeps only its short lead.
        return ReaderContext(1, ahead, events.LongPacketJoin)
    if name in ("packet-pocsag", "packet-flex"):
        seconds = events.PageJoin.HISTORY_SECONDS
        return ReaderContext(seconds, seconds, events.PageJoin)
    if name in ("packet-dme", "packet-nav-ident"):
        module = import_module("airsweeper." + MODULES[name[7:]])
        return ReaderContext(module.HISTORY_SECONDS, packet_history=module.History)
    return ReaderContext()


def keyring_input(name: str) -> bytes:
    """One more input of the readers that use the owner's DMR access words: a keyed digest of
    them, so that a change reads again. Empty without a keyring."""
    if name not in ("packet-dmr", "listen-dmr", "listen-auto"):
        return b""
    return dmr_keyring.load().fingerprint().encode()


# Only these package paths may be omitted from another reader's build. Keep
# this independent of discovery: adding a reader, subpackage or helper must
# not silently narrow the set of readers affected by an unclassified change.
_SCOPED_INPUTS = frozenset(
    {
        "dab_fic.py",
        "data/packets/cc-50000.toml",
        "data/packets/cc-76800.toml",
        "data/packets/e9ca.toml",
        "data/packets/fhss-23000.toml",
        "data/packets/fsk-2504.toml",
        "data/packets/fsk-length-30k.toml",
        "data/packets/mbus-2400.toml",
        "data/packets/mbus-n-b.toml",
        "data/packets/paired-2400.toml",
        "data/packets/paired-fsk.toml",
        "data/packets/ppm-24.toml",
        "data/packets/ppm-36.toml",
        "data/packets/repeated-fsk-header.toml",
        "data/packets/si443x.toml",
        "data/packets/telemetry-crc8.toml",
        "data/rtl_433.toml",
        "detectors/amateur.py",
        "detectors/analogue.py",
        "detectors/aviation.py",
        "detectors/broadcast.py",
        "detectors/burst_formats.py",
        "detectors/cc50.py",
        "detectors/dsc.py",
        "detectors/fast_pair.py",
        "detectors/hdlc.py",
        "detectors/lora.py",
        "detectors/mains.py",
        "detectors/modes.py",
        "detectors/navtex.py",
        "detectors/packet.py",
        "detectors/polled_fsk.py",
        "detectors/reed_solomon.py",
        "detectors/satellite.py",
        "detectors/sensors.py",
        "detectors/srd.py",
        "detectors/telemetry.py",
        "detectors/tones.py",
        "detectors/weak_modes.py",
        "dvbt.py",
        "dvbt2_fec.py",
        "dvbt2_l1.py",
        "dvbt2_p1.py",
        "framing.py",
        "gen2.py",
        "growatt_link.py",
        "harvest/amateur_policy.py",
        "harvest/broadcast.py",
        "harvest/mobile.py",
        "listen_dab_metadata.py",
        "listen_gsm_broadcast.py",
        "listen_lte_broadcast.py",
        "listen_nr_broadcast.py",
        "lte_search.py",
        "lte_sib.py",
        "nr_coding_tables.py",
        "nr_search.py",
        "nr_sib.py",
        "station_search.py",
        "harvest/signalling.py",
        "harvest/timebeacons.py",
        "keying.py",
        "listen_acars.py",
        "listen_acars_apps.py",
        "listen_aero.py",
        "listen_ais.py",
        "listen_amateur.py",
        "listen_announcement.py",
        "listen_aprs.py",
        "listen_bundled.py",
        "listen_dgps.py",
        "listen_dme.py",
        "listen_dsc.py",
        "listen_enocean.py",
        "listen_ffsk_sync.py",
        "listen_fx919.py",
        "listen_lj1200.py",
        "listen_mains.py",
        "listen_modes.py",
        "listen_nav_ident.py",
        "listen_navtex.py",
        "listen_packet.py",
        "listen_packet_fec.py",
        "listen_paging_batch.py",
        "listen_pulse_train.py",
        "listen_pulses.py",
        "listen_qam_packet.py",
        "listen_satellite.py",
        "listen_sensors.py",
        "listen_sgb.py",
        "listen_sigfox.py",
        "listen_sonde_cli.py",
        "listen_squelch.py",
        "listen_srd.py",
        "listen_timebeacons.py",
        "listen_uat.py",
        "listen_vdlreader.py",
        "listen_waveforms.py",
        "listen_wefax.py",
        "lora_body.py",
        "packet_rules.py",
        "packet_spec.py",
        "varicode.py",
        # Clear broadcast payloads do not affect other packet readers.
        "listen_802154.py",
        "listen_ble.py",
        "listen_dect.py",
        "listen_ermes.py",
    }
)


# Planning, moving and publishing sealed results do not produce reader work.
# Exclude the same files from release comparisons and saved build digests.
_NON_READER_INPUTS = frozenset(
    {
        "harvest/move.py",
        "harvest/changeover.py",
        "harvest/move_schema.py",
        "harvest/overlay.py",
        "harvest/winners.py",
        "listen_replace.py",
        "listen_event_keys.sql",
        "listen_copy_marks.sql",
        "listen_capture.py",
        "listen_shared.py",
        "listen_search.py",
        "harvest/evidence.py",
        "harvest/mark_copies.py",
        "harvest/replica.py",
        "harvest/transcripts.py",
        "listen_transcripts.py",
        "listen_transcripts.sql",
        "listen_fill.sql",
        "listen_harvest.sql",
        "synth/timebeacons.py",
    }
)


def _reader_files(available: Iterable[str]) -> set[str]:
    # These services consume results or supply recordings, not reader code.
    # Keep shared modules such as config.py outside the service packages.
    return {
        path
        for path in available
        if path not in _NON_READER_INPUTS and not path.startswith(("viewer/", "web/", "live/"))
    }


def _shared_inputs(available: Iterable[str]) -> set[str]:
    return _reader_files(available) - _SCOPED_INPUTS


def reader_inputs(name: str, available: Iterable[str]) -> set[str]:
    """Select package-relative inputs, including every unclassified path supplied."""
    if name not in EXTRA and name not in registry():
        # A retired reader has no input list in this release.
        return _reader_files(available)
    return _scoped_inputs(name) | _shared_inputs(available)


def _scoped_inputs(name: str) -> set[str]:
    from airsweeper import listen

    package = Path(listen_fields.__file__).parent
    files = [
        Path(__file__),
        package / "channel.py",
        Path(events.__file__),
        Path(association.__file__),
        Path(slices.__file__),
        Path(__file__).with_name("stream.py"),
    ]
    if name in {"observe", "telemetry-4fsk"}:
        folder = Path(listen.__file__).parent
        files.extend(
            (
                folder / "periodicity.py",
                folder.parent / "listen_paging.py",
                folder.parent / "detectors" / "sample_clock.py",
            )
        )
    if name in {"observe", "packet-dmr", "packet-flex"}:
        folder = Path(listen.__file__).parent
        files.extend(
            (
                folder / "fragments.py",
                folder.parent / "listen_dmr.py",
                folder.parent / "detectors" / "paging.py",
                folder.parent / "detectors" / "fourfsk.py",
            )
        )
    if name in signalling.MODULES:
        files.extend([Path(signalling.__file__), Path(signalling.MODULES[name].__file__)])
    elif name in PACKETS:
        files.append(Path(listen_fields.__file__))
        if name[7:] in satellite.RATES:
            files.append(Path(satellite.__file__))
            if name == "packet-iridium":
                files.append(Path(listen_fields.__file__).with_name("listen_itl.py"))
        if name == "mpt":
            companion = Path(listen_fields.__file__).with_name("listen_mpt.py")
            if companion.is_file():
                files.append(companion)
        family = MODULES.get(name.removeprefix("packet-"))
        if family:
            files.append(package / f"{family}.py")
        if name[7:] in OFFLINE_PACKET_RATES:
            files.append(package / "listen_bundled.py")
        if name[7:] in {
            "inmarsat-aero-600",
            "inmarsat-aero-1200",
            "inmarsat-aero-10500",
            "inmarsat-aero-8400",
        }:
            files.extend((package / "listen_aero.py", package / "listen_acars_apps.py"))
        # Follow the active mode, not every import in a multi-mode reader.
        # For example, X3D shares the home reader but uses the external sensor path.
        if name == "packet-slotted-fsk":
            files.append(package / "listen_fx919.py")
        if name == "packet-x3d":
            files.append(package / "listen_sensors.py")
        elif family == "listen_home" or name == "packet-telemetry-crc8":
            files.append(package / "listen_srd.py")
        if name == "packet-x3d" or (family == "listen_sensors" and name != "packet-telemetry-crc8"):
            files.extend((package / "detectors/sensors.py", package / "listen_bursts.py"))
    elif name.startswith("listen-"):
        files.extend(sorted(Path(listen.__file__).parent.glob("*.py")))
        if name[7:] in amateur.AMATEUR:
            files.extend(
                (
                    Path(amateur.__file__),
                    Path(amateur_policy.__file__),
                    Path(listen_fields.__file__).with_name("listen_amateur.py"),
                )
            )
        if name in {"listen-cw", "listen-cw-fm", "listen-rtty", "listen-psk31"}:
            files.append(Path(listen_fields.__file__).parent / "detectors" / "amateur.py")
        if name[7:] in amateur.CALLS:
            files.extend((Path(amateur.__file__), Path(assembly.__file__), Path(copies.__file__)))
        if name[7:] in events.ANALOGUE or name == "listen-auto":
            files.append(package / "detectors/analogue.py")
        if name[7:] in (amateur.CALLS - events.ANALOGUE) | SIGNALLING:
            files.append(package / "detectors/fourfsk.py")
        if name.startswith("listen-packet-"):
            files.append(package / "listen_packet.py")
        if name in {"listen-dmr", "listen-auto"}:
            folder = Path(listen_fields.__file__).parent
            files.extend(
                folder / f"{module}.py"
                for module in (
                    "listen_dmr",
                    "listen_dmr_data",
                    "listen_metadata",
                    "listen_announcement",
                )
            )
    elif name != "observe" and name not in DECLARED:
        files.append(Path(inspect.getfile(registry()[name].examine)))
    if name in {"psk31", "listen-psk31"}:
        files.append(Path(listen_fields.__file__).with_name("varicode.py"))
    # Helpers used by individual modes, including lazy imports.
    # The detector uses both families, but each packet reader applies only its own.
    length_fsk = ("packet_spec.py", "data/packets/fsk-length-30k.toml")
    ppm = ("data/packets/ppm-24.toml", "data/packets/ppm-36.toml")
    # Both D-Star paths use the APRS helper and HDLC frame checks.
    aprs = ("listen_aprs.py", "detectors/hdlc.py")
    by_reader = {
        "listen-sstv": ("detectors/amateur.py",),  # VIS codes
        "listen-wefax": ("listen_wefax.py", "listen_amateur.py"),
        "listen-nfm": ("detectors/tones.py", "detectors/aviation.py"),
        f"listen-{events.FM_SIGNALLING}": ("detectors/tones.py", "detectors/aviation.py"),
        "listen-aprs": aprs,
        "listen-auto": aprs,
        "listen-dstar": aprs,
        "listen-dstar-data": aprs,
        # Both accept the LoRa APRS marker on the private sync word.
        "packet-lora": ("listen_aprs.py",),
        "packet-meshcore": ("listen_aprs.py",),
        "broadcast-fm": ("harvest/broadcast.py",),
        "metadata-dab": ("harvest/broadcast.py", "listen_dab_metadata.py"),
        "metadata-gsm": ("harvest/broadcast.py", "listen_gsm_broadcast.py"),
        "metadata-lte": ("harvest/mobile.py", "station_search.py"),
        "metadata-nr": ("harvest/mobile.py", "nr_sib.py"),
        "metadata-rds": ("harvest/broadcast.py", "detectors/broadcast.py"),
        "metadata-wfm": ("harvest/broadcast.py", "detectors/broadcast.py"),
        "observe": ("detectors/broadcast.py",),
        "packet-repeated-ppm": ("detectors/burst_formats.py", *ppm),
        "packet-fsk-30000": ("detectors/burst_formats.py", *length_fsk),
        "burst-formats": (*length_fsk, *ppm),
        "srd": (
            "data/packets/cc-76800.toml",
            "data/packets/e9ca.toml",
            "data/packets/fhss-23000.toml",
            "data/packets/fsk-2504.toml",
            "data/packets/mbus-2400.toml",
            "data/packets/mbus-n-b.toml",
            "data/packets/paired-2400.toml",
            "data/packets/paired-fsk.toml",
            "data/packets/si443x.toml",
            "data/packets/telemetry-crc8.toml",
        ),
        "packet-mbus-2400": ("data/packets/mbus-2400.toml",),
        "packet-mbus-n-b": ("data/packets/mbus-n-b.toml",),
        "packet-paired-fsk": ("data/packets/paired-fsk.toml",),
        "packet-paired-2400": ("data/packets/paired-2400.toml",),
        "packet-fhss-23000": ("data/packets/fhss-23000.toml",),
        "packet-fsk-2504": ("detectors/srd.py", "data/packets/fsk-2504.toml"),
        # The two external readers can retry with the native tone decoder.
        "packet-x3d": ("detectors/srd.py",),
        "packet-toyota-tpms": ("detectors/srd.py",),
        "packet-polled-20000": ("detectors/polled_fsk.py",),
        "cc50": ("data/packets/cc-50000.toml",),
        "packet-cc-76800": ("data/packets/cc-76800.toml",),
        "packet-cc-50000": ("detectors/cc50.py", "data/packets/cc-50000.toml"),
        "packet-si443x": ("growatt_link.py", "data/packets/si443x.toml"),
        "packet-wmbus": ("listen_knx.py",),
        "packet-knx-rf": ("listen_knx.py",),
        "packet-zigbee-subghz": (
            "listen_sun.py",
            "lora_body.py",
            "detectors/lora.py",
            "listen_aprs.py",
        ),
        "packet-telemetry-crc8": ("data/packets/telemetry-crc8.toml",),
        "packet-wize-ld1200": ("detectors/telemetry.py",),
        "telemetry-4fsk": ("detectors/telemetry.py",),
        "packet-e9ca": ("listen_bursts.py", "data/packets/e9ca.toml"),
        "packet-pocsag": ("listen_bursts.py", "listen_pages.py"),
        "packet-flex": ("listen_bursts.py",),
        "packet-dmr": ("listen_dmr_data.py", "listen_announcement.py", "listen/positions.py"),
        "packet-pocsag-512-batch": ("detectors/paging.py",),
        "packet-dcs": ("detectors/analogue.py",),
        "packet-dme": ("detectors/aviation.py", "detectors/amateur.py"),
        "packet-nav-ident": ("detectors/aviation.py", "detectors/amateur.py"),
        **{f"packet-{mode}": ("harvest/timebeacons.py",) for mode in BEACON_CONTEXT},
        "beacon-406-sgb": ("listen_sgb.py",),
        "packet-lrpt": ("detectors/reed_solomon.py",),
        "packet-hrpt": ("detectors/reed_solomon.py",),
        "packet-sat-telemetry": ("listen_packet.py",),
        "mpt": ("detectors/trunking.py",),
        "listen-smartnet": ("detectors/trunking.py",),
        "listen-edacs": ("detectors/trunking.py",),
        "listen-p25-data": ("detectors/trunking.py",),
        "listen-tetra-bsch": ("detectors/tetra.py",),
        "vdl2": ("detectors/reed_solomon.py",),
        "ils": ("detectors/amateur.py",),
        # JS8 inherits examine from FT8, but defines its own sync pattern.
        "js8": ("detectors/weak_modes.py",),
        "lj1200": ("listen_lj1200.py", "detectors/fourfsk.py"),
        "dmr-short-lc": ("listen_dmr.py", "detectors/fourfsk.py"),
    }
    files.extend(package / path for path in by_reader.get(name, ()))
    # Shared DSP used by both packet readers and channel detectors.
    helpers = {
        "listen_802154.py": (
            "framing.py",
            "listen_sun.py",
            "lora_body.py",
            "detectors/lora.py",
            "listen_aprs.py",
        ),
        "listen_dect.py": ("framing.py",),
        "listen_meters.py": ("listen_srd.py",),
        "listen_mesh.py": ("lora_body.py", "detectors/lora.py"),
        "listen_packet_fec.py": ("listen_packet.py", "detectors/packet.py"),
        "listen_satellite.py": ("detectors/satellite.py",),
        "listen_sgb.py": ("detectors/reed_solomon.py",),
        "listen_srd.py": ("detectors/srd.py",),
        "detectors/sensors.py": ("data/rtl_433.toml",),
        "listen_sigfox.py": ("detectors/srd.py",),
        "listen_acars.py": ("detectors/aviation.py", "listen_acars_apps.py"),
        "listen_ais.py": ("detectors/hdlc.py",),
        "listen_dsc.py": ("detectors/dsc.py",),
        "listen_mains.py": ("detectors/mains.py",),
        "listen_modes.py": ("detectors/modes.py",),
        "listen_navtex.py": ("detectors/navtex.py",),
        "dvbt2_l1.py": ("dvbt2_fec.py", "dvbt2_p1.py"),
        "listen_uat.py": ("detectors/aviation.py", "detectors/reed_solomon.py"),
        "listen_vdlreader.py": (
            "detectors/aviation.py",
            "detectors/hdlc.py",
            "detectors/reed_solomon.py",
            "listen_acars.py",
        ),
        "listen_dab_metadata.py": ("dab_fic.py",),
        "listen_packet.py": aprs,
        "detectors/calling.py": ("detectors/aviation.py",),
        "detectors/fast_pair.py": (
            "framing.py",
            "packet_rules.py",
            "data/packets/repeated-fsk-header.toml",
        ),
        "detectors/srd.py": ("framing.py",),
        "detectors/homematic.py": ("detectors/srd.py",),
        "detectors/navtex.py": ("detectors/dsc.py", "detectors/hdlc.py"),
        "detectors/cc50.py": ("detectors/srd.py",),
        "station_search.py": ("lte_sib.py",),
        "lte_sib.py": ("lte_search.py",),
        "lte_search.py": ("listen_lte_broadcast.py",),
        "nr_sib.py": ("nr_search.py", "nr_coding_tables.py", "lte_sib.py"),
        "nr_search.py": ("listen_nr_broadcast.py",),
        "detectors/telemetry.py": ("detectors/srd.py", "detectors/hdlc.py"),
        "detectors/packet.py": ("detectors/hdlc.py", "detectors/reed_solomon.py"),
        "detectors/trunking.py": ("detectors/fourfsk.py",),
        "detectors/sondes.py": ("detectors/hdlc.py",),
        "detectors/weak_modes.py": ("detectors/amateur.py", "detectors/ofdm.py"),
        # Importing the OFDM prefix helpers also loads these modules.
        "detectors/ofdm.py": ("dab_fic.py", "dvbt.py", "dvbt2_p1.py"),
        "detectors/widechirp.py": ("detectors/lora.py",),
        "detectors/dsc.py": ("detectors/hdlc.py",),
    }
    pending = deque(path.relative_to(package).as_posix() for path in files)
    selected = set()
    while pending:
        source = pending.popleft()
        if source not in selected:
            selected.add(source)
            pending.extend(helpers.get(source, ()))
    return selected & _SCOPED_INPUTS


@cache
def build(name: str | None) -> str:
    """Fingerprint an installed reader, or just the shared inputs for None."""
    # Hash the shared inventory once per process. It has the same lifetime as
    # the individual builds, including when a caller clears the cache.
    package = Path(listen_fields.__file__).parent
    digest = hashlib.sha256()
    if name is None:
        sources = _shared_inputs(
            path.relative_to(package).as_posix()
            for path in package.rglob("*")
            if path.suffix in {".py", ".toml"}
        )
    else:
        digest.update(bytes.fromhex(build(None)))
        sources = _scoped_inputs(name)
    for source in sorted(sources):
        digest.update(source.encode() + b"\0")
        digest.update(hashlib.sha256((package / source).read_bytes()).digest())
    if name is not None:
        if (
            name in PACKETS
            and name[7:] in satellite.RATES
            and (manifest := os.getenv("AIRSWEEPER_PASSES"))
        ):
            digest.update(hashlib.sha256(Path(manifest).read_bytes()).digest())
        digest.update(keyring_input(name))
        if name == "packet-flex":
            digest.update(decoder_programs.optional_fingerprint("multimon-ng").encode())
    return digest.hexdigest()


@dataclass(frozen=True)
class Request:
    tuning: Tuning
    decoder: str
    version: int
    reason: str | None = None


@dataclass(frozen=True)
class Work:
    path: Path
    meta: Meta
    requests: tuple[Request, ...]
    audit: int
    gated: bool
    folder: Path
    retain: bool
    saved: tuple[dict, ...] = ()
    stamp: str = ""
    cache_types: tuple[str, ...] = ()
    cache_limit: int = 0
    replaced: bool = False
    protected: tuple[tuple[int, int, int, int], ...] = ()
    # Construct inside the worker. A saved window has no full-band source.
    observer: Callable[[Path, Meta], AbstractContextManager[Callable[[IQ], None]]] | None = None
    checkpoint: bool = False
    gate_sensors: bool = False
    raise_scan_errors: bool = False
    exchange: Path | None = None
    helper: int = 0
    staged: Path | None = None

    @property
    def input_path(self) -> Path:
        """Read bytes from here; the original path still identifies all results."""
        return self.staged or self.path


_MEASURED_CERTAINTIES = frozenset({"measured", "uncertain", "unknown", "likely"})


def _decoded_frame(kind: str, item: dict) -> bool:
    """Whether one reader event is a verified frame rather than a measurement."""
    return (
        kind != "observations"
        and "partial_decode" not in item
        and item.get("certainty") not in _MEASURED_CERTAINTIES
    )


class PacketOverlap:
    """Match checked packets one-to-one in consecutive cuts of one request."""

    def __init__(self, rate: int, mode: str) -> None:
        from airsweeper.listen_metadata import packet_tolerance

        self.mode = mode
        self.tolerance = packet_tolerance(rate, mode)
        self.bounds = (0, 0)
        self.row: Result | None = None
        self.counted = False
        self.previous: dict[tuple, list[dict]] = {}

    def reconcile(
        self, first, stop, row, reports, *, identities=None, counted=False, retain=True
    ) -> None:
        from airsweeper.listen_metadata import packet_identity

        current = defaultdict(list)
        for kind, item in reports:
            if not item.get("passed"):
                continue
            mode = item.get("mode", self.mode)
            key = (
                packet_identity(mode, item.get("decoded", {}))
                if identities is None
                else identities.get(id(item))
            )
            if key is not None:
                current[key].append((kind, item))

        before, end = self.bounds
        if self.row is not None and before < first <= end:
            # Sort only the two active cuts. The linear merge examines each
            # onset once and never matches two events from the same cut.

            def offset(entry):
                return entry[1]["sample_offset"]

            for key in self.previous.keys() & current.keys():
                earlier = iter(sorted(self.previous[key], key=offset))
                prior = next(earlier, None)
                for entry in sorted(current[key], key=offset):
                    sample = offset(entry)
                    if sample >= end + self.tolerance:
                        break
                    while prior is not None and sample - offset(prior) >= self.tolerance:
                        prior = next(earlier, None)
                    if prior is None:
                        break
                    if abs(sample - offset(prior)) < self.tolerance:
                        if retain:
                            # As with stored observation conflicts, the later cut owns the row.
                            prior[1]["_packet_copy"] = True
                        self.row.frames -= 1
                        self.row.checked_words -= int(self.counted)
                        if _decoded_frame(*prior) and _decoded_frame(*entry):
                            self.row.good_frames -= 1
                        prior = next(earlier, None)
        self.bounds, self.row, self.counted = (first, stop), row, counted
        self.previous = current


@dataclass
class Result:
    state: str = "skipped"
    sampled: bool = False
    visits: int = 0
    peak_db: float = -100
    certainty: Certainty = Certainty.UNKNOWN
    checked_words: int = 0
    frames: int = 0
    good_frames: int = 0
    failures: int | None = None
    protocol: str = ""
    output: list[events.Event] = field(default_factory=list)
    cuts: list[dict] = field(default_factory=list)
    restrictions: list[tuple[int, int]] = field(default_factory=list)
    attempts: list[tuple[int, int, str | None, str]] = field(default_factory=list)
    rejections: Counter[str] = field(default_factory=Counter)

    def drop_packet_copies(self) -> None:
        self.output = [
            (kind, row) for kind, row in self.output if not row.pop("_packet_copy", False)
        ]

    def add(self, evidence: Evidence) -> None:
        self.state = "found"
        # Overlapping windows can describe the same frame. Keep a lower
        # bound for the strongest type, never an inflated sum.
        if evidence.certainty > self.certainty or not self.protocol:
            self.protocol = evidence.type
            self.certainty = evidence.certainty
            self.checked_words = self.frames = self.good_frames = 0
        if evidence.type == self.protocol and evidence.certainty == self.certainty:
            for attribute in ("checked_words", "frames"):
                value = evidence.facts.get(attribute)
                if isinstance(value, int):
                    setattr(self, attribute, max(getattr(self, attribute), value))


type Errors = dict[Request, str]
type Results = dict[tuple[Request, int], Result]


_clock = None


def completed(*, window: bool = True) -> None:
    """Report a finished window or input block. A running thread alone is insufficient."""
    if _clock is not None:
        _clock[0] = progress.now()
        if window:
            _clock[1] += 1


def init_worker(clock=None) -> None:
    global _clock
    _clock = clock
    role = mp.current_process().name.rsplit("-", 1)[-1]
    telemetry.init(
        "radio-harvest",
        instance=f"worker-{role}",
        source=__file__,
        decoders=set(registry()) | EXTRA,
    )


def sampled(work: Work, tune: Tuning, minute: int) -> bool:
    """Draw once per channel and minute so all applicable decoders see the same sample."""
    key = f"{work.path}:{tune.centre}:{tune.width}:{minute}".encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8]) * 100 < work.audit * 2**64


def reader_minimum_rate(name: str, original_rate: int) -> int:
    """The rate needed by the reader in addition to its requested passband."""
    if name.startswith("packet-") and (rate := CLEAR_BROADCAST_RATES.get(name[7:])) is not None:
        return rate
    if name in {"packet-dme", "gen2-query"}:
        return 2_000_000
    if name == "packet-ais":
        from airsweeper.listen_ais import MIN_RATE

        return MIN_RATE
    if name == "packet-ramses2":
        # Resampling inside the reader cannot recover detail lost when cutting the clip.
        return min(250_000, original_rate)
    if name == "packet-mains-energy":
        from airsweeper.listen_mains import MIN_RATE

        return MIN_RATE
    if name in signalling.BROADCAST:
        return original_rate
    if name.startswith("packet-"):
        mode = name[7:]
        if mode in BEACON_CONTEXT:
            return DEVICES[mode][1]
        if mode in OFFLINE_PACKET_RATES:
            return OFFLINE_PACKET_RATES[mode]
    return satellite.RATES.get(name[7:], 0)


def _minimums(requests: tuple[Request, ...], rate: int) -> dict[Tuning, int]:
    minimum: dict[Tuning, int] = {}
    for req in requests:
        minimum[req.tuning] = max(
            minimum.get(req.tuning, 0), reader_minimum_rate(req.decoder, rate)
        )
    return minimum


def channel_passes(requests: tuple[Request, ...], rate: int) -> list[dict[Tuning, int]]:
    """The planner and the worker charge the same rate for a shared tuning."""
    minimum = _minimums(requests, rate)
    return passes(set(minimum), rate, minimum)


class _AcceleratorError(Exception):
    """Only a failed observer backend can request a fresh CPU attempt."""


@contextmanager
def _accelerated(work: Work, observer: BurstPass):
    # Keep provisional bursts off the sink and out of RAM until the backend
    # finishes. Do not mistake an input, decoder or sink error for a GPU fault.
    with TemporaryFile(dir=work.folder) as pending:
        eof = None

        def stage(path, meta, batch, count):
            nonlocal eof
            np.save(pending, batch, allow_pickle=False)
            eof = count

        in_backend = True
        try:
            with replace(observer, sink=stage)(work.path, work.meta) as take:

                def feed(block):
                    nonlocal in_backend
                    in_backend = True
                    take(block)
                    in_backend = False

                in_backend = False
                yield feed
                in_backend = True
        except (RuntimeError, ImportError, MemoryError) as exc:
            if not in_backend:
                raise
            raise _AcceleratorError from exc
        end = pending.tell()
        pending.seek(0)
        while pending.tell() < end:
            batch = np.load(pending, allow_pickle=False)
            observer.sink(work.path, work.meta, batch, eof if pending.tell() == end else None)


def source(
    work: Work, tunings: set[Tuning], on_bytes, on_disk, job=None, *, on_mobile=None, scratch=None
):
    if not work.saved:
        minimum = _minimums(work.requests, work.meta.rate_hz)
        if isinstance(work.observer, BurstPass) and work.observer.backend is not None:
            observer = _accelerated(work, work.observer)
        else:
            observer = work.observer(work.path, work.meta) if work.observer else nullcontext()
        with observer as observe:

            def observed(block):
                if observe is not None:
                    observe(block)
                if on_mobile is not None:
                    on_mobile(block)
                completed(window=False)

            yield from windows(
                work.input_path,
                work.meta,
                tunings,
                on_bytes,
                minimum=minimum,
                scratch=scratch,
                on_disk=on_disk,
                on_iq=observed if observe is not None or on_mobile is not None else None,
                job=job,
            )
        return
    from contextlib import closing

    with closing(slices.ReplayReads()) as replay:
        for saved in work.saved:
            tune = Tuning(saved["hz"], saved["width"])
            if tune in tunings:
                with job.input_read() if job is not None else nullcontext():
                    if "source_path" in saved:
                        restored = slices.recut(Path(saved["source_path"]), saved, replay)
                    else:
                        restored = events.restore(work.folder, saved)
                yield (
                    int(saved["start"] // 60),
                    tune,
                    restored,
                    round(saved["stop"] * work.meta.rate_hz),
                )


SENSOR = events.SENSOR


def _active(channel: Channel) -> bool:
    candidate = channel.candidate
    return candidate.snr_db >= 4 or candidate.peak_db >= 8


def _sensor_active(channel: Channel) -> bool:
    # A weak packet can occupy only one peak step. A short cut may
    # contain no idle samples at all, so always read it in full.
    return channel.seconds < 0.1 or channel.candidate.peak_db >= 3


def _sensor_windows(stream, work, by_tune, pool, width, errors, job):
    """Run external readers ahead of the writer, preserving bank order."""
    eligible = {
        tune
        for tune, requests in by_tune.items()
        if pool is not None and len(requests) == 1 and requests[0].decoder == SENSOR
    }

    def packets(channel, extra):
        token = diagnostics.reader_job.set(job)
        try:
            return events.packets(work.meta, channel, SENSOR, work.retain, extra=extra)
        finally:
            diagnostics.reader_job.reset(token)

    pending = deque()
    for frame, extra in stream:
        minute, tune, channel, _ = frame
        if (
            tune not in eligible
            or by_tune[tune][0] in errors
            or (
                work.gate_sensors
                and not _sensor_active(channel)
                and not sampled(work, tune, minute)
            )
        ):
            while pending:
                yield pending.popleft()
            yield frame, extra, None, None
            continue
        # Quantisation replaces IQ. The reader and any retained cut must
        # both see this version, even on a checkpoint hit.
        encoded = slices.quantise(channel) if work.retain and work.cache_limit else None
        task = checkpoint.submit(pool, packets, channel, extra)
        pending.append((frame, extra, encoded, task))
        if len(pending) == width:
            yield pending.popleft()
    yield from pending


def scan(work: Work, parent: dict | None) -> tuple[Results, Errors, float, str | None]:
    if (
        work.checkpoint
        and not work.retain
        and any(req.decoder == "listen-nxdn-data" for req in work.requests)
    ):
        # The control reader hands back private rows before summary reduction.
        # An internal summary may count them in memory but must not journal them.
        work = replace(work, checkpoint=False)
    try:
        return _attempt(work, parent)
    except _AcceleratorError:
        # The observer only runs in the first pass. The failed attempt has
        # closed its writers and has no completed passes to preserve.
        assert isinstance(work.observer, BurstPass)
        checkpoint.discard(work)
        cpu = replace(work.observer, backend=None)
    return _attempt(replace(work, observer=cpu), parent)


class _ScanFailure(Exception):
    """A bank failed outside a reader. Only the exception class may cross worker IPC."""


def _attempt(work: Work, parent: dict | None) -> tuple[Results, Errors, float, str | None]:
    # A narrow reader can finish before the wide classifier. Publish
    # nothing from an overlapping passband before the entire input is done.
    width = int(os.environ.get("AIRSWEEPER_SENSOR_WORKERS", "1"))
    if not 1 <= width <= 8:
        raise ValueError("expected 1 to 8 sensor workers per recording")
    parallel = (
        width > 1
        and not work.saved
        and not work.gated
        and sum(req.decoder == SENSOR for req in work.requests) > 1
    )
    voice_pool = nullcontext()
    if launcher := os.environ.get(decoder_programs.HARVEST_POOL_VARIABLE):
        from airsweeper.listen.pool import decoder_pool

        digital = {f"listen-{mode}" for mode in amateur.CALLS - events.ANALOGUE}
        if any(req.decoder in digital for req in work.requests):
            voice_pool = decoder_pool(
                Path(decoder_programs.find("dsd-pool") or launcher), forward_program=True
            )
    groups = [] if work.saved else channel_passes(work.requests, work.meta.rate_hz)
    with (
        voice_pool as voice_decoder,
        checkpoint.staging(work, groups=groups) as staging,
        ThreadPoolExecutor(max_workers=width) if parallel else nullcontext() as pool,
    ):
        if len(groups) > 1 and (joined := checkpoint.load_pass(0, work)):
            return joined[:4]
        neighbours = association.Neighbours(work)
        try:
            rows, errors, elapsed, digest = _passes(
                groups, work, parent, staging, pool, width, neighbours, voice_decoder
            )
        except _ScanFailure as exc:
            return {}, dict.fromkeys(work.requests, str(exc)), 0, None
        if work.helper:
            return rows, errors, elapsed, digest
        # Only now is every reading of a call known, and no audio has left the staging folder yet.
        # They are compared as the store will write them, where a run of headers is one row.
        heard = defaultdict(list)
        for (request, _), row in rows.items():
            heard[request] += [event for event in row.output if event[0] == "calls"]
        calls = [
            item
            for found in heard.values()
            for _, item in listen_dmr.summarise_headers(found, work.meta.rate_hz)
        ]
        readings = [copies.reading(item, work.meta.rate_hz) for item in calls]
        encrypted = copies.twins(readings)
        for place in copies.clear_copies(readings, encrypted):
            calls[place].update(encrypted=False, privacy_evidence="clear copy")
        for place in encrypted:
            # This is a derived publication restriction, not the observation's own verdict.
            # Keep clear audio and fields so a later reload can reverse the decision.
            calls[place]["privacy_evidence"] = "encrypted copy"
        private: dict[int, set[Tuning]] = defaultdict(set)
        for (request, minute), row in rows.items():
            for kind, item in row.output:
                if kind == "calls" and item.get("encrypted"):
                    end = item["sample_offset"] + item.get("length_samples", 0)
                    for m in range(minute, 1 + end // (60 * work.meta.rate_hz)):
                        private[m].add(request.tuning)
        for (request, minute), row in rows.items():
            tune = request.tuning
            # A second reader on the same passband must not publish the
            # sample cache for an encrypted call.
            if any(
                2 * abs(tune.centre - other.centre) < tune.width + other.width
                for other in private.get(minute, ())
            ):
                for cut in row.cuts:
                    cut.pop("sigmf", None)
                    cut["index_only"] = True
            for kind, item in row.output:
                if kind == "calls" and item.get("file"):
                    publish(staging, work.folder, "audio", item["file"])
                elif picture := events.picture_file(kind, item):
                    publish(staging, work.folder, "audio", picture)
            for cut in row.cuts:
                if cut.get("sigmf"):
                    publish_pair(staging, work, cut)
        neighbours.join(rows)
        if len(groups) > 1 and not errors:
            # Replace provisional passes and their private traces atomically.
            checkpoint.save_pass(0, work, rows, elapsed, digest)
        return rows, errors, elapsed, digest


def publish_pair(staging: Path, work: Work, cut: dict) -> None:
    import fcntl

    # A per-worker temporary folder can fit its budget while the shared
    # cache cannot. Recheck the combined limit under the publication lock.
    name = checkpoint.plain_name(cut.get("name"))
    names = [name + suffix for suffix in (".sigmf-meta", ".sigmf-data.zst")]
    folder = work.folder / "intervals"
    if any((staging / "intervals" / n).is_symlink() for n in names):
        raise ValueError("invalid retained file")
    with (work.folder / "intervals.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        used = sum(
            p.stat().st_size for p in folder.glob("*") if p.is_file() and p.name not in names
        )
        needed = sum((staging / "intervals" / n).stat().st_size for n in names)
        if used + needed > work.cache_limit:
            cut.pop("sigmf", None)
            cut["index_only"] = True
            return
        for name in names:
            publish(staging, work.folder, "intervals", name)


def recogniser(name: str) -> bool:
    return (
        name in signalling.BROADCAST
        or name in DECLARED
        or bool(set(getattr(registry().get(name), "types", ())) & events.METADATA)
    )


def publish(staging: Path, folder: Path, group: str, name: str) -> None:
    if group not in {"audio", "intervals"}:
        raise ValueError("invalid publication group")
    name = checkpoint.plain_name(name)
    source = staging / group / name
    target = folder / group / name
    if (folder / group).is_symlink() or source.is_symlink():
        raise ValueError("invalid retained file")
    if target.suffix == ".png" and not checkpoint.valid(source, target.stem):
        raise ValueError("invalid staged picture")
    target.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        os.link(source, target)
    except FileExistsError:
        if (
            target.is_symlink()
            or not target.is_file()
            or not target.stat().st_size
            or (target.suffix == ".ppm" and target.read_bytes() != source.read_bytes())
            or (target.suffix == ".png" and not checkpoint.valid(target, target.stem))
        ):
            raise ValueError("invalid retained file") from None


def _passes(groups, work, parent, staging, pool, width, neighbours, voice_decoder):
    if len(groups) <= 1:
        return _scan(work, parent, staging, pool, width, neighbours, voice_decoder)[:4]

    from .store import input_stamp

    stamp = input_stamp(work.input_path, work.meta)
    if work.stamp and work.stamp != stamp:
        raise RecordingError("recording changed before channel passes")
    rows: Results = {}
    errors: Errors = {}
    elapsed = 0.0
    digest = source_digest = None
    covered: Counter[Tuning] = Counter()
    from . import pass_exchange

    scratch = PowerBuffer()
    for index, group in enumerate(groups, 1):
        if work.helper and work.helper != index:
            continue
        part = replace(
            work,
            requests=tuple(r for r in work.requests if r.tuning in group),
            observer=work.observer if index == 1 else None,
        )
        saved = checkpoint.load_pass(index, part, neighbours=neighbours)
        restored = saved
        if work.exchange and not work.helper and index > 1:
            restored = pass_exchange.receive(
                work.exchange, staging, part, index, len(groups), source_digest, neighbours, saved
            )
        found, failed, seconds, checksum, actual = restored or _scan(
            part,
            parent,
            staging,
            pool,
            width,
            neighbours,
            voice_decoder,
            source_digest,
            scratch=scratch,
        )
        if work.helper and work.exchange:
            if not failed and stamp == input_stamp(work.input_path, work.meta):
                pass_exchange.publish(
                    work.exchange, staging, part, found, seconds, neighbours, actual
                )
            return found, failed, seconds, checksum
        if index == 1:
            digest, source_digest = checksum, actual
        elif actual != source_digest:
            raise RecordingError("recording changed between channel passes")
        if stamp != input_stamp(work.input_path, work.meta):
            raise RecordingError("recording changed between channel passes")
        # A pass with only failed readers still consumed its share of the input.
        # Keep the individual errors and continue with the other tunings.
        # A retired reader also completes its tuning without producing rows.
        retired = {r.tuning for r in part.requests if r.decoder == "widechirp"}
        covered.update({r.tuning for r, _ in found} | {r.tuning for r in failed} | retired)
        if not saved and not failed:
            checkpoint.save_pass(
                index, part, found, seconds, digest, source_digest, neighbours=neighbours
            )
        elapsed = max(elapsed, seconds)
        errors.update(failed)
        rows.update(found)
    if covered != Counter({r.tuning for r in work.requests}):
        raise RecordingError("missing or repeated tuning in channel passes")
    # A later pass can cover an earlier fallback on the same centre.
    if work.retain:
        events.remove_covered(rows.values(), work.meta.rate_hz)
    return rows, errors, elapsed, digest


def _scan(
    work: Work,
    parent: dict | None,
    staging: Path,
    pool,
    width: int,
    neighbours,
    voice_decoder,
    source_digest: str | None = None,
    *,
    scratch: PowerBuffer | None = None,
) -> tuple[Results, Errors, float, str | None, str | None]:
    job = telemetry.start(parent=parent, kind="worker")
    rows: Results = {}
    errors: Errors = {}
    window_errors: Errors = {}
    elapsed = 0.0
    transform = 0.0
    timings: dict[str, float] = defaultdict(float)
    good: Counter[str] = Counter()
    bad: Counter[str] = Counter()
    incomplete: set[str] = set()
    returned: Counter[str] = Counter()
    try:
        taxonomy = load()
        readers = registry()
        by_tune: dict[Tuning, list[Request]] = {}
        key_histories: dict[Tuning, signalling.KeyHistory] = defaultdict(signalling.KeyHistory)
        for request in work.requests:
            # Keep old plans valid. The sweep alone reports receiver images.
            if request.decoder == "widechirp":
                continue
            name = request.decoder
            if (name not in EXTRA and missing_programs(readers[name])) or (
                name.startswith("packet-")
                and name[7:] in OFFLINE_PACKET_RATES
                and any(
                    decoder_programs.find(tool) is None
                    for tool in decoder_programs.programs_for(name)
                )
            ):
                job.outcome(name, 0, failed=True)
                errors[request] = "MissingTool"
                continue
            by_tune.setdefault(request.tuning, []).append(request)
        fm_owner = {
            tune: next((name for name in broadcast.FM_READERS if name in names), None)
            for tune, requests in by_tune.items()
            if (names := {r.decoder for r in requests}).intersection(broadcast.FM_READERS)
        }
        # Even if every tool is missing, the first pass owns the observer
        # and both recording digests. Drain it without running any filters.
        job.phase("load")
        meta = work.meta
        started = time.monotonic()
        checksum = None
        if work.saved:
            checksum = work.saved[0].get("checksum")
        elif work.retain and source_digest is None:
            checksum = json.loads(work.input_path.read_bytes())["global"].get("core:sha512")
        identify = work.retain and not work.saved and source_digest is None
        digest = hashlib.sha256() if identify and not checksum else None
        # Every retained pass must read the same bytes, even on a different node.
        disk = hashlib.sha256() if work.retain and not work.saved else None
        retained = {(c["hz"], c["width"], c["start"]): c for c in work.saved}
        histories = {}
        sensor_history: dict[Request, events.SensorOverlap] = defaultdict(events.SensorOverlap)
        packet_overlaps: dict[Request, PacketOverlap] = {}
        mains_onsets: dict[Request, list[int]] = {}
        frames_before = {}
        future = {}
        long_future = {}
        calls = set()
        faxes = set()
        for req in work.requests:
            mode = req.decoder.removeprefix("packet-").removeprefix("listen-")
            if req.decoder in EXTRA and mode in events.PACKET_OVERLAPS:
                packet_overlaps[req] = PacketOverlap(meta.rate_hz, mode)
            ctx = reader_context(req.decoder)
            if ctx.packet_history is not None:
                histories[req] = ctx.packet_history()
            elif req.decoder == "listen-wefax":
                faxes.add(req.tuning)
                frames_before[req] = amateur.FrameHistory(ctx.before, ahead=ctx.ahead)
                continue
            elif ctx.before:
                frames_before[req] = amateur.FrameHistory(ctx.before, adjacent=ctx.adjacent)
            if ctx.adjacent:
                calls.add(req.tuning)
            if ctx.ahead:
                needs = (
                    long_future
                    if ctx.packet_history is not None
                    and issubclass(ctx.packet_history, events.LongPacketJoin)
                    else future
                )
                needs[req.tuning] = max(needs.get(req.tuning, 0.0), ctx.ahead)
        job.phase("process")
        planned = satellite.routes(work)
        tracks = {
            req: [satellite.Track(link, staging) for link in links]
            for req, links in planned.items()
        }
        untracked = satellite.untracked(work, planned)
        for req, collector in untracked.items():
            tracks[req] = [collector]
        whole = set(untracked)

        # A pass can need neighbouring cuts that backfill did not select.
        # Only publish packets that belong to requested samples.
        owned = (
            [
                (round(c["start"] * meta.rate_hz), round(c["stop"] * meta.rate_hz))
                for c in work.saved
                if not c.get("warm_up")
            ]
            if tracks and any(c.get("warm_up") for c in work.saved)
            else None
        )

        def follow(req, segments):
            name = req.decoder
            starts = []
            for cut, raw in segments:
                out = events.packet_events(meta, cut, name, work.retain, raw)
                if owned is not None:
                    out = [
                        (k, v) for k, v in out if any(a <= v["sample_offset"] < b for a, b in owned)
                    ]
                job.outcome(name, len(out))
                if not out:
                    continue
                span = cut.times[0]
                first_sample = round(span.start * meta.rate_hz)
                stop_sample = round(span.stop * meta.rate_hz)
                starts.append(first_sample)
                result = rows[req, int(span.start // 60)]
                result.state = "found"
                result.protocol = name[7:]
                result.frames += len(out)
                decoded = any(kind != "observations" for kind, _ in out)
                result.good_frames += len(out) if decoded else 0
                result.certainty = max(
                    result.certainty,
                    Certainty.DECODED if decoded else Certainty.MEASURED,
                )
                result.attempts = [
                    (a, b, c, "found" if a <= first_sample < b else state)
                    for a, b, c, state in result.attempts
                ]
                if work.retain:
                    events.annotate(
                        out, cut, name, build(name), first_sample, stop_sample, meta.rate_hz
                    )
                    result.output.extend(out)
            return starts

        declarations = {}
        broadcasts = {}
        searching = [
            req
            for req in work.requests
            if work.retain
            and not work.saved
            and req.decoder in mobile.MIN_WIDTH
            and mobile.bandwidth(meta) >= mobile.MIN_WIDTH[req.decoder]
        ]
        if searching:
            from airsweeper.sigmf import sequential_blocks

            # Only an unindexed compressed recording needs a counting pass.
            samples = meta.samples or sum(
                block.size
                for block in sequential_blocks(work.input_path.parent, meta, 1_000_000, job=job)
            )
            probes = mobile.Probes(samples, meta.rate_hz)

        attempted = Counter()
        fallback = {}

        def publish_mobile(req, cells, start, size):
            broadcasts[req] = {
                "transmitters": cells,
                "search_start_s": start / meta.rate_hz,
                "search_duration_s": size / meta.rate_hz,
            }
            searching.remove(req)

        def on_mobile(block):
            if not searching:
                return
            for start, iq in probes.feed(block):
                found = {}
                for req in searching.copy():
                    if req.decoder not in found:
                        before = time.monotonic()
                        with job.reader(req.decoder):
                            found[req.decoder] = mobile.search(iq, meta, None, req.decoder)
                        timings[req.decoder] += time.monotonic() - before
                    cells = mobile.in_tuning(found[req.decoder], req.tuning)
                    attempted[req] += 1
                    checked = any(cell.get("cell_id") is not None for cell in cells)
                    if cells and (checked or req not in fallback):
                        fallback[req] = (cells, start, iq.size)
                    if checked:
                        publish_mobile(req, cells, start, iq.size)
                    elif attempted[req] >= probes.total:
                        if req in fallback:
                            publish_mobile(req, *fallback[req])
                        elif req in searching:
                            searching.remove(req)

        frames = source(
            work,
            set(by_tune),
            digest.update if digest else None,
            disk.update if disk else None,
            job,
            on_mobile=on_mobile if searching else None,
            scratch=scratch,
        )
        joins = {
            r: assembly.Calls(meta, staging)
            for r in work.requests
            if reader_context(r.decoder).adjacent
        }
        targets = {int(c["start"] // 60) for c in work.saved if not c.get("warm_up")}
        needed = future | {
            tune: max(seconds, future.get(tune, 0.0)) for tune, seconds in long_future.items()
        }
        stream = amateur.extended(frames, needed, calls, staging, fax=faxes)
        for (minute, tune, channel, stop), extra, raw, task in _sensor_windows(
            stream, work, by_tune, pool, width, errors, job
        ):
            fax_extra = long_extra = extra
            if tune in faxes:
                long_extra = amateur.limit_context(
                    channel,
                    extra,
                    max(
                        long_future.get(tune, 0.0),
                        amateur.lookahead(channel, future.get(tune, 0.0), tune in calls),
                    ),
                )
            if tune in long_future or tune in faxes:
                extra = amateur.limit_context(
                    channel, extra, amateur.lookahead(channel, future.get(tune, 0.0), tune in calls)
                )
            widened = {
                req: frames_before[req].feed(
                    channel, fax_extra if req.decoder == "listen-wefax" else extra
                )
                for req in by_tune[tune]
                if req in frames_before
            }
            candidate = channel.candidate
            elapsed = elapsed + channel.seconds if work.saved else max(elapsed, stop / meta.rate_hz)
            transform += time.monotonic() - started
            active = _active(channel)
            forced = not work.gated or active or bool(work.saved)
            first = round(channel.times[0].start * meta.rate_hz)
            saved = retained.get((tune.centre, tune.width, channel.times[0].start))
            if (
                saved
                and saved.get("warm_up")
                and targets
                and minute > max(targets)
                and len(joins) == len(work.requests)
                and not any(c.open for c in joins.values())
            ):
                break
            # Keep pre-correction IQ so a revised pass can be replayed.
            passes = [
                track.link
                for req in by_tune[tune]
                for track in tracks.get(req, ())
                if isinstance(track, satellite.Track)
                and track.link["start"] < stop / meta.rate_hz
                and track.link["end"] > channel.times[0].start
            ]
            encoded = raw
            if (
                task is None
                and work.retain
                and work.cache_limit
                and not work.saved
                and (
                    forced
                    or passes
                    or sampled(work, tune, minute)
                    or any(r in whole for r in by_tune[tune])
                )
                and (
                    not any(r.decoder in signalling.BROADCAST for r in by_tune[tune])
                    or any(
                        r.decoder not in signalling.BROADCAST and r.decoder not in DECLARED
                        for r in by_tune[tune]
                    )
                )
            ):
                encoded = slices.quantise(channel)
            reported = set()
            audit = sampled(work, tune, minute)
            context = Context(meta.centre_hz, meta.rate_hz, meta.seconds or elapsed)
            # Metadata-only evidence belongs to its own observation. It must not
            # suppress another reader of the same passband.
            metadata_only: set[Request] = set()
            if work.retain and active:
                neighbours.hear(tune, channel, first)
            fm = fm_owner.get(tune)
            fm_reading = None
            for request in sorted(
                by_tune[tune],
                key=lambda r: (not recogniser(r.decoder), r.decoder != fm, r.decoder == "observe"),
            ):
                if request in errors:
                    continue
                packet_history = histories.get(request)
                if isinstance(packet_history, events.LongPacketJoin):
                    packet_history.feed(channel)
                    # Sigfox also needs the preceding cut's onset estimate.
                    if saved and saved.get("warm_up") and request.decoder != "packet-sigfox":
                        continue
                row = rows.setdefault((request, minute), Result(sampled=audit))
                row.peak_db = max(row.peak_db, candidate.peak_db)
                if forced:
                    row.sampled = False
                if request.decoder in DECLARED:
                    mode = request.decoder.removeprefix("metadata-")
                    evidence = Evidence(mode, Certainty.MEASURED)
                    row.add(evidence)
                    row.restrictions.append((first, stop))
                    row.visits += 1
                    name = request.decoder
                    if name in broadcast.READERS and saved and saved.get("warm_up"):
                        continue  # No broadcast reader needs context from an earlier window.
                    if name in broadcast.READERS and (
                        name not in broadcast.FM_READERS or name == fm
                    ):
                        before = time.monotonic()
                        try:
                            with job.reader(name):
                                reading = broadcast.read(meta, channel, name, context)
                            if name == fm:
                                fm_reading = reading
                            for item in reading.found:
                                row.add(item)
                            if reading.counts is not None:
                                passed, failed = reading.counts
                                row.checked_words += passed
                                row.failures = (row.failures or 0) + failed
                            row.frames += len(reading.observations)
                            job.outcome(name, len(reading.observations))
                            if work.retain:
                                events.annotate(
                                    reading.observations,
                                    channel,
                                    name,
                                    build(name),
                                    first,
                                    stop,
                                    meta.rate_hz,
                                )
                                row.output.extend(reading.observations)
                        except Exception as exc:  # noqa: BLE001 - same isolation as other readers
                            errors[request] = type(exc).__name__
                            continue
                        finally:
                            timings[name] += time.monotonic() - before
                    if work.retain:
                        if request not in declarations:
                            item = events.metadata(meta, channel, request.decoder, evidence)
                            item[1]["classification"] = "declared"
                            events.annotate(
                                [item],
                                channel,
                                request.decoder,
                                build(request.decoder),
                                first,
                                stop,
                                meta.rate_hz,
                            )
                            row.output.append(item)
                            if request.decoder in mobile.MIN_WIDTH and not work.saved:
                                declarations[request] = item[1]
                        row.attempts.append((first, stop, None, "found"))
                    continue
                if (
                    work.gate_sensors
                    and request.decoder == SENSOR
                    and not (audit or work.saved or _sensor_active(channel))
                ) or (
                    not (forced or audit)
                    and request.decoder not in signalling.BROADCAST
                    and request not in tracks
                ):
                    sensor_history.pop(request, None)
                    if overlap := packet_overlaps.get(request):
                        overlap.previous.clear()
                    row.attempts.append((first, stop, None, "skipped"))
                    continue
                if not row.visits:
                    row.state = "empty"
                row.visits += 1
                name = request.decoder
                before = time.monotonic()
                try:
                    out = []
                    best = None
                    counts = None
                    tracked_hit = False
                    overlap = packet_overlaps.get(request)
                    # Only packet_events drops decoded fields before overlap matching.
                    identities: dict[int, tuple] | None = (
                        {} if name in PACKETS and overlap is not None and not work.retain else None
                    )
                    with job.reader(name):
                        if request in tracks:
                            row.sampled = False
                            for track in tracks[request]:
                                starts = follow(request, track.feed(channel))
                                tracked_hit |= any(first <= a < stop for a in starts)
                        elif name.startswith("packet-") and name[7:] in SATELLITE_VARIANTS:
                            satellite_mode = name[7:]
                            band_context = (
                                {
                                    "centre": channel.candidate.centre_hz,
                                    "band_width": channel.candidate.width_hz,
                                }
                                if satellite_mode == "iridium"
                                else {}
                            )
                            raw = satellite.read(channel, satellite_mode, staging, **band_context)
                            out = events.packet_events(meta, channel, name, work.retain, raw)
                        elif name in signalling.MODULES:
                            if name in signalling.BROADCAST:
                                metadata_only.add(request)
                                row.restrictions.append((first, stop))
                            history = key_histories[tune] if name == "carrier-keying" else None
                            item, count = signalling.observation(meta, channel, name, history)
                            row.add(
                                Evidence(
                                    item[1]["mode"],
                                    Certainty.DECODED if count else Certainty.MEASURED,
                                    facts={"checked_words": count, "frames": count},
                                )
                            )
                            out.append(item)
                        elif name in PACKETS:
                            out, counts = (
                                task.result()
                                if task is not None
                                else events.packets(
                                    meta,
                                    channel,
                                    name,
                                    work.retain,
                                    history=packet_history,
                                    extra=long_extra
                                    if isinstance(packet_history, events.LongPacketJoin)
                                    else extra,
                                    **(
                                        {"identities": identities} if identities is not None else {}
                                    ),
                                )
                            )
                            # DMR warm-up cuts supply context, not independent checks.
                            if counts is not None and not (
                                name == "packet-dmr" and saved and saved.get("warm_up")
                            ):
                                row.checked_words += counts[0]
                                row.failures = (row.failures or 0) + counts[1]
                        elif name.startswith("listen-"):
                            mode = name[7:]
                            if mode in amateur.AMATEUR:
                                if saved and saved.get("warm_up"):
                                    continue
                                selected = channel
                                own = first
                                if request in widened:
                                    starts, selected = widened[request]
                                    own = round(starts * meta.rate_hz)
                                elif mode in amateur.FUTURE:
                                    selected = amateur.slots(
                                        extra, meta.start, mode, stop / meta.rate_hz
                                    )
                                if selected is None:
                                    rejected = "incomplete-slot"
                                else:
                                    out, rejected = amateur_policy.screen(
                                        mode,
                                        tune.centre,
                                        request.reason,
                                        selected,
                                        lambda part, mode=mode: events.voice(
                                            meta, part, mode, staging, work.path
                                        ),
                                    )
                                    out = [
                                        event
                                        for event in out
                                        if own <= event[1]["sample_offset"] < stop
                                    ]
                                if rejected:
                                    row.rejections[rejected] += 1
                                    if row.visits == sum(row.rejections.values()):
                                        row.state = "rejected"
                                    row.attempts.append((first, stop, None, "rejected"))
                                    timings[name] += time.monotonic() - before
                                    continue
                                if row.state == "rejected":
                                    row.state = "empty"
                            elif mode == amateur.WEFAX:
                                if saved and saved.get("warm_up"):
                                    continue
                                starts, selected = widened[request]
                                own = round(starts * meta.rate_hz)
                                out = [
                                    event
                                    for part in amateur.fax_parts(
                                        selected, meta, starts, stop / meta.rate_hz
                                    )
                                    for event in events.voice(meta, part, mode, staging, work.path)
                                    if own <= event[1]["sample_offset"] < stop
                                ]
                            elif request in joins:
                                if saved:
                                    joins[request].owned = not saved.get("warm_up")
                                if (
                                    saved
                                    and saved.get("warm_up")
                                    and not joins[request].open
                                    and minute not in targets
                                ):
                                    continue
                                starts, aligned = widened[request]
                                own = round(starts * meta.rate_hz)
                                if aligned is not None:
                                    out = events.call_window(
                                        joins[request],
                                        meta,
                                        channel,
                                        aligned,
                                        mode,
                                        staging,
                                        work.path,
                                        own,
                                        stop,
                                        decoder=voice_decoder
                                        if mode not in events.ANALOGUE
                                        else None,
                                    )
                            else:
                                out = list(events.voice(meta, channel, mode, staging, work.path))
                        elif name != "observe" and name not in DECLARED:
                            detector = readers[name]
                            onsets: list[int] = []
                            service: Service = {}
                            rds_checks = None
                            if isinstance(detector, BroadcastFm):
                                if fm is not None:
                                    # The same examination already ran for the declared owner.
                                    evidence_rows = (
                                        item
                                        for item in (fm_reading.found if fm_reading else ())
                                        if item.type == "wfm"
                                    )
                                else:
                                    rds_checks = RdsChecks()
                                    evidence_rows = detector.examine(
                                        channel, context, service=service, checks=rds_checks
                                    )
                            else:
                                evidence_rows = detector.examine(channel, context)
                            for item in evidence_rows:
                                keep = detector.types if work.retain else ()
                                evidence = check(
                                    item, detector.types, detector.facts, keep, taxonomy
                                )
                                row.add(evidence)
                                if best is None or evidence.certainty > best.certainty:
                                    best = evidence
                                if evidence.type in events.METADATA:
                                    metadata_only.add(request)
                                    row.restrictions.append((first, stop))
                                    observation = events.metadata(meta, channel, name, evidence)
                                    if (
                                        evidence.type == "rds"
                                        and evidence.certainty == Certainty.DECODED
                                    ):
                                        # Keep the checked service separate from an unchecked
                                        # metadata-rds declaration on the same sample.
                                        observation[1].update(
                                            service,
                                            event_index=1,
                                            passed=True,
                                            check=broadcast.RDS_CHECK,
                                            blocks=evidence.facts["rds_blocks"],
                                        )
                                    out.append(observation)
                                elif not (
                                    item.facts.get("encrypted") or item.facts.get("protected")
                                ):
                                    for kind, message in events.messages(
                                        meta, channel, name, evidence, work.retain
                                    ):
                                        if isinstance(item, MainsBurst):
                                            message.update(
                                                events.stamp(meta, channel, name, name, item.delay)
                                            )
                                            at = message["sample_offset"]
                                            onsets.append(at)
                                            # The previous window owns bursts it read in full.
                                            # A seam-crossing burst may only be readable here.
                                            if any(
                                                abs(at - old) < meta.rate_hz / 1000
                                                for old in mains_onsets.get(request, ())
                                            ):
                                                continue
                                            message.update(
                                                timing="measurement",
                                                duration_s=item.duration,
                                                event_index=len(out),
                                            )
                                        out.append((kind, message))
                            # Count the examination once, not once per FM and RDS observation.
                            if rds_checks is not None and rds_checks.counts is not None:
                                passed, failed = rds_checks.counts
                                row.checked_words += passed
                                row.failures = (row.failures or 0) + failed
                            if onsets:
                                mains_onsets[request] = onsets
                    # A stateful reader may require earlier input to verify a
                    # selected event. Never publish or checkpoint this prefix.
                    if saved and saved.get("warm_up"):
                        sensor_history.pop(request, None)
                        timings[request.decoder] += time.monotonic() - before
                        continue
                    # Selective DMR replay replaces only the owned part of a cut.
                    # Neither another checked burst nor fallback energy in the
                    # bank overlap belongs to that replacement.
                    owned_first = None
                    if name == "packet-dmr" and saved:
                        owned_first = round(histories[request].owned_since * meta.rate_hz)
                        out = [event for event in out if event[1]["sample_offset"] >= owned_first]
                    elif isinstance(packet_history, events.LongPacketJoin):
                        owned_first = round(packet_history.owned_since * meta.rate_hz)
                    # Uncertain pages stay local and cannot certify a find.
                    if name == "packet-pocsag":
                        found = sum(bool(r.get("passed")) for _, r in out)
                    elif name == "packet-pocsag-512-batch":
                        # Derived pages are not extra batch frames or BCH checks.
                        found = sum(r["mode"] == "pocsag-512-batch" for _, r in out)
                    else:
                        found = len(out)
                    present = bool(found) or (request in joins and joins[request].present)
                    if request not in tracks:
                        job.outcome(name, found or int(present or best is not None))
                    # Keep raw presence for the attempt ledger and fallback observations.
                    accepted = (
                        sensor_history[request].reconcile(first, stop, out)
                        if name == SENSOR
                        else out
                    )
                    if overlap is not None:
                        overlap.reconcile(
                            first,
                            stop,
                            row,
                            accepted,
                            identities=identities,
                            counted=counts is not None,
                            retain=work.retain,
                        )
                    if present and name in EXTRA and name not in signalling.MODULES:
                        row.state = "found"
                        row.protocol = (
                            name.removeprefix("listen-")
                            if name.startswith("listen-")
                            else name.removeprefix("packet-")
                        )
                        row.frames += len(accepted) if name == SENSOR else found
                        measured = row.protocol in events.ANALOGUE
                        decoded_frames = (
                            0
                            if measured
                            else sum(1 for kind, item in accepted if _decoded_frame(kind, item))
                        )
                        row.good_frames += decoded_frames
                        row.certainty = max(
                            row.certainty,
                            Certainty.MEASURED
                            if measured or not decoded_frames
                            else Certainty.DECODED,
                        )
                    if work.retain:
                        events.annotate(
                            accepted, channel, name, build(name), first, stop, meta.rate_hz
                        )
                        row.output.extend(accepted)
                        if (
                            active
                            or present
                            or best
                            or (request in tracks and passes)
                            or request in whole
                            or (name == "observe" and not work.gated)
                        ):
                            if not work.saved and request not in metadata_only:
                                cache = bool(
                                    {
                                        name,
                                        name[7:]
                                        if request in tracks
                                        else row.protocol
                                        if out
                                        else name,
                                        best.type if best else "unknown" if not out else name,
                                    }.intersection(work.cache_types)
                                )
                                if saved is None or (cache and saved.get("index_only")):
                                    assert encoded is not None or not work.cache_limit
                                    current = events.pack(
                                        staging,
                                        meta,
                                        channel,
                                        encoded,
                                        work.cache_limit if cache else 0,
                                    )
                                    # The last decimated sample can round one input
                                    # sample away from the actual end of the file.
                                    current["stop"] = stop / meta.rate_hz
                                    if passes:
                                        current["passes"] = passes
                                    if saved is None:
                                        saved = current
                                    else:
                                        saved.clear()
                                        saved.update(current)
                                row.cuts.append(saved)
                            evidence = None if present else best
                            kind = evidence.type if evidence else "unknown"
                            # A key-train measurement already describes the unknown
                            # pulses themselves. Do not count every key as another signal.
                            measured = name in signalling.MODULES and any(
                                k == "observations" and v.get("mode") == "unknown" for k, v in out
                            )
                            if (
                                not measured
                                and kind not in reported
                                and (present or request.reason is None)
                            ):
                                # Use only packets already accepted for this request. Other
                                # readers can fail, and calls and tracks can finish later.
                                unknown = list(
                                    events.observations(
                                        meta,
                                        channel,
                                        name,
                                        evidence,
                                        present=present,
                                        owned_first=owned_first,
                                        checked=accepted if name in PACKETS else [],
                                    )
                                )
                                events.annotate(
                                    unknown, channel, name, build(name), first, stop, meta.rate_hz
                                )
                                row.output.extend(unknown)
                                reported.add(kind)
                        row.attempts.append(
                            (
                                first,
                                stop,
                                saved["name"] if saved else None,
                                "found" if present or best or tracked_hit else "empty",
                            )
                        )
                except ReaderError as exc:
                    if not isinstance(exc.__context__, OSError) and (
                        MODULES.get(name.removeprefix("packet-")) == "listen_sensors"
                        or name == "packet-x3d"
                    ):
                        # A failed subprocess has no state shared with the next window.
                        # Report the failure only after scanning the remaining windows.
                        window_errors[request] = type(exc).__name__
                        row.attempts.append((first, stop, None, "error"))
                        sensor_history.pop(request, None)
                    else:
                        errors[request] = type(exc).__name__
                except Exception as exc:  # noqa: BLE001 - isolate detector failures without copying content
                    errors[request] = type(exc).__name__
                timings[request.decoder] += time.monotonic() - before
            completed()
            started = time.monotonic()
        for req, facts in broadcasts.items():
            declarations[req].update(classification="broadcast", facts=facts)
            protocol = req.decoder.removeprefix("metadata-")
            parties = []
            for cell in facts.get("transmitters", []):
                if not isinstance(cell, dict) or type(cell.get("cell_id")) is not int:
                    continue
                plmns = cell.get("plmns")
                plmn = plmns[0] if isinstance(plmns, list) and plmns else cell.get("plmn")
                if not isinstance(plmn, str):
                    continue
                tac = cell.get("tac")
                value = (
                    f"{plmn}/{tac}/{cell['cell_id']}"
                    if type(tac) is int
                    else f"{plmn}/{cell['cell_id']}"
                )
                if protocol == "lte":
                    parties.append({"scheme": "lte-cell", "role": "sender", "value": value})
                elif protocol == "nr":
                    parties.append({"scheme": "nr-cell", "role": "sender", "value": value})
            if parties:
                declarations[req]["parties"] = parties
        for req, group in tracks.items():
            if req not in errors:
                before = time.monotonic()
                try:
                    with job.reader(req.decoder):
                        for track in group:
                            follow(req, track.finish())
                except Exception as exc:  # noqa: BLE001 - isolate reader failures
                    errors[req] = type(exc).__name__
                timings[req.decoder] += time.monotonic() - before
        for req, collector in joins.items():
            if req not in errors:
                try:
                    with job.reader(req.decoder):
                        collector.finish()
                except Exception as exc:  # noqa: BLE001 - same request boundary as feed
                    errors[req] = type(exc).__name__
        if not rows and (by_tune or not work.requests):
            raise RecordingError("no complete samples")
        rows = {k: r for k, r in rows.items() if k[0] not in errors}
        errors = window_errors | errors
        if work.retain:
            for (request, _), row in rows.items():
                if request in packet_overlaps:
                    row.drop_packet_copies()
            events.remove_covered(rows.values(), meta.rate_hz)
        if disk:
            source_digest = disk.hexdigest()
        for (request, _), row in rows.items():
            if source_digest:
                for cut in row.cuts:
                    cut["source_sha256"] = source_digest
            name = request.decoder
            if row.failures is None:
                incomplete.add(name)
            if row.failures is not None:
                good[name] += row.checked_words
                bad[name] += row.failures
            elif name in PACKETS:
                good[name] += (
                    sum(1 for _, r in row.output if r.get("passed") and r.get("check"))
                    if work.retain
                    else row.good_frames
                )
            elif row.certainty == Certainty.DECODED:
                good[name] += row.checked_words or sum(
                    1 for _, r in row.output if r.get("passed") and r.get("check")
                )
            # Fallback observations keep an empty channel available for replay.
            # They are stored rows, but are not a successful reader result.
            returned[name] += (
                sum(
                    item.get("mode") != "unknown"
                    and (name != "packet-pocsag" or bool(item.get("passed")))
                    for _, item in row.output
                )
                if work.retain
                else row.frames
            )
        job.stage("load", job.input_seconds)
        job.stage("transform", max(0.0, transform - float(job.input_seconds)))
        versions = {r.decoder: r.version for r in work.requests}
        for name, seconds in timings.items():
            job.stage(
                "decode",
                seconds,
                decoder=name,
                passed=good[name],
                failed=None if name in incomplete else bad.get(name),
                build=build(name),
                results=returned[name],
                version=versions[name],
            )
        job.rows(sum(len(row.output) for row in rows.values()) if work.retain else len(rows))
        job.finish(seconds=elapsed, error=next(iter(errors.values()), None))
        return rows, errors, elapsed, digest.hexdigest() if digest else checksum, source_digest
    except Exception as exc:
        job.finish(error=exc)
        # A local recording worker can keep the original traceback. The
        # process pool must still return only error classes across IPC.
        if work.raise_scan_errors or isinstance(exc, _AcceleratorError):
            raise
        raise _ScanFailure(type(exc).__name__) from None
