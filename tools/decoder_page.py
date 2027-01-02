"""Generate the operator's decoder reference without probing any executable."""

from __future__ import annotations

import argparse
import io
import re
import tomllib
from collections import defaultdict
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

from airsweeper import cli, decoder_programs
from airsweeper.harvest import decode
from airsweeper.listen import MODES
from airsweeper.listen_devices import FLDIGI, LISTEN_DEVICES
from airsweeper.packet_protocols import registration
from airsweeper.taxonomy import load
from tools.decoder_manifest import programs as manifest_programs
from tools.decoder_page_programs import SOURCES

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs/decoders.md"
MANIFEST = ROOT / "deploy/decoder-sources/manifest.toml"
SOURCE_RELEASE = "https://github.com/m7kni/airsweeper/releases/tag/decoder-sources-20261231-7"


@dataclass(frozen=True)
class Detail:
    name: str
    stages: str
    saves: str
    proof: str = "No reader result established here"


SYNTH = "Synthetic"
STAND_IN = "Synthetic or stand-in; not an installed decoder check"
SENSOR_TESTS = "Synthetic reader checks; not a test of every device"
VOICE_SYNC = "Synthetic sync; not a voice result"
PACKET = "Private packet fields"
OBS = "Measurements only"
MODE_NOTES = {
    "listen-fm-signalling": Detail(
        "Narrow FM calling signals",
        "Checks double-packet MDC1200 calls and multi-block FleetSync fleet, status and text. Measures DTMF and five-tone sequences.",
        "Checked calling fields, known parties and text in private reads. No FleetSync GPS positions or audio. Tone sequences have no check.",
        SYNTH,
    ),
    "auto": Detail(
        "Automatic digital voice and APRS",
        "Built-in sync search and APRS; selects the voice chain for the detected mode",
        "Call rows, audio and checked positions",
        "Synthetic sync and export",
    ),
    "dmr": Detail(
        "Digital Mobile Radio voice",
        "Voice chain; built-in DMR checks can corroborate headers and timing",
        "Call rows, audio, checked data and positions",
        "Synthetic sync and retry checks",
    ),
    "m17": Detail(
        "M17 digital voice",
        "Voice chain with Codec2, not AMBE or IMBE; built-in setup and position checks",
        "Call rows, audio and checked positions",
        "Synthetic audio path",
    ),
    "ysf": Detail(
        "Yaesu System Fusion voice",
        "Voice chain; standalone Fusion override; built-in checks for position timing",
        "Call rows, audio and checked positions",
        VOICE_SYNC,
    ),
    "dstar": Detail(
        "D-STAR digital voice",
        "Voice chain; built-in checks for position timing",
        "Call rows, audio and checked positions",
        VOICE_SYNC,
    ),
    "p25-1": Detail(
        "Project 25 Phase 1 voice", "Voice chain; IMBE", "Call rows and audio", VOICE_SYNC
    ),
    "p25-2": Detail(
        "Project 25 Phase 2 voice",
        "Voice chain; AMBE; may need system parameters not present in the cut",
        "Call rows and audio",
        "Synthetic sync; no Phase 2 voice proof",
    ),
    "dpmr": Detail(
        "Digital private mobile radio voice", "Voice chain; AMBE", "Call rows and audio", VOICE_SYNC
    ),
    "nxdn48": Detail("NXDN digital voice", "Voice chain; AMBE", "Call rows and audio", VOICE_SYNC),
    "x2-tdma": Detail(
        "X2-TDMA digital voice", "Voice chain; AMBE", "Call rows and audio", VOICE_SYNC
    ),
    "dmr-data": Detail(
        "Digital Mobile Radio data",
        "Built-in burst, link, data and position checks",
        "Checked signalling, data and positions; some unverified announcements",
        SYNTH,
    ),
    "dpmr-data": Detail(
        "Digital private mobile radio signalling",
        "Built-in checked control headers",
        "Header fields; no speech",
        SYNTH,
    ),
    "dstar-data": Detail(
        "D-STAR data",
        "Built-in checked headers and slow data",
        "Checked fields and positions; no speech",
        SYNTH,
    ),
    "fusion-data": Detail(
        "Yaesu System Fusion data",
        "Built-in frame information and payload checks",
        "Checked fields and positions; no speech",
        SYNTH,
    ),
    "m17-data": Detail(
        "M17 data",
        "Built-in setup and packet checks",
        "Checked setup, messages and positions; no speech",
        SYNTH,
    ),
    "nxdn-data": Detail(
        "NXDN control and link data",
        "Built-in checked control and link fields",
        "Signalling; no speech",
        SYNTH,
    ),
    "p25-data": Detail(
        "Project 25 signalling",
        "Built-in checked signalling blocks",
        "Control, link and grant fields; no speech",
        SYNTH,
    ),
    "tetra-bsch": Detail(
        "TETRA broadcast synchronisation",
        "Built-in sync, error correction and CRC",
        "Broadcast timing and signalling; no speech",
        SYNTH,
    ),
    "smartnet": Detail(
        "SmartNet control channel",
        "Built-in checked control words",
        "Signalling and grants; no speech",
        SYNTH,
    ),
    "edacs": Detail(
        "EDACS control channel",
        "Built-in checked control words",
        "Signalling and grants; no speech",
        SYNTH,
    ),
    "mpt": Detail(
        "MPT 1327 control channel",
        "Built-in sync and word check",
        "System, access and assignment fields; no speech",
        SYNTH,
    ),
    "telemetry-4fsk": Detail(
        "Four-level FSK telemetry",
        "Built-in demodulation and HDLC frame check",
        "Unstuffed checked bytes",
        SYNTH,
    ),
    "dcs": Detail(
        "Digital coded squelch",
        "Built-in repeat and code checks",
        "Code, polarity and timing; no speech",
        SYNTH,
    ),
    "ble-adv": Detail(
        "Bluetooth LE primary advertisements",
        "Built-in LE 1M sync, dewhitening and CRC-24 on channels 37 to 39",
        "PDU type, advertiser address party, manufacturer ID, service UUIDs, local name, TX power and checked frame bytes; encrypted AD rejected",
        SYNTH,
    ),
    "ieee802154": Detail(
        "IEEE 802.15.4 2.4 GHz frames",
        "Built-in O-QPSK 32-chip DSSS symbol recovery and CRC-16 FCS",
        "MAC frame type, sequence, PAN ID, short and EUI-64 address parties and clear frame bytes; secured payloads are not interpreted or kept",
        SYNTH,
    ),
    "dect": Detail(
        "DECT fixed part broadcast",
        "Built-in short-slot sync and A-field R-CRC; no B-field",
        "RFPI party, PARI, class, EMC/EIC/POC, FPN, capabilities, multiframe timing and checked A-field bytes; never reads B-field or voice",
        SYNTH,
    ),
    "ermes": Detail(
        "ERMES paging batches",
        "Built-in four-level FSK and BCH(30,18) checks on system, address and interleaved message partitions",
        "System information, checked initial addresses, MD-framed message headers and checked frame bytes",
        SYNTH,
    ),
    "pocsag": Detail(
        "POCSAG paging",
        "Built-in discriminator, BCH and parity",
        "Checked pages and timing; a marked recipient-only row when the page check fails",
        "Real and synthetic",
    ),
    "pocsag-512-batch": Detail(
        "POCSAG 512 baud batch",
        "Built-in batch synchronisation, BCH and parity",
        "Batch and checked word fields",
        SYNTH,
    ),
    "flex": Detail(
        "FLEX paging",
        "Built-in FM, timing and BCH; optional FLEX_NEXT for installed-reader compatibility",
        "Checked single-part clear text, numbers, tones and idle frames; marked erasures",
        "Invented pages in four modes; installed-tool compatibility in image tests",
    ),
    "viewer-flex": Detail(
        "FLEX page clip in the viewer",
        "External FLEX_NEXT and built-in unique timing and polarity match",
        "Text from a matching checked page",
        STAND_IN,
    ),
    "aprs": Detail(
        "Automatic Packet Reporting System",
        "Built-in AX.25 frame and report checks",
        "Checked positions, or APRS report rows in the data path",
        SYNTH,
    ),
    "ax25": Detail(
        "AX.25 packet radio",
        "Built-in demodulation and frame check",
        "Checked frame bytes, addresses and APRS fields",
        SYNTH,
    ),
    "il2p": Detail(
        "IL2P packet radio",
        "Built-in frame correction and checks",
        "Packet fields and correction counts",
        SYNTH,
    ),
    "fx25": Detail(
        "FX.25 packet radio",
        "Built-in Reed-Solomon and AX.25 checks",
        "Packet fields and correction counts",
        SYNTH,
    ),
    "ais": Detail(
        "Marine AIS",
        "Built-in 9600-baud GMSK, AIS training and HDLC frame check",
        "Checked positions, vessel and voyage fields, safety text and payload bytes",
        SYNTH,
    ),
    "acars": Detail(
        "ACARS aviation data",
        "Built-in AM demodulation, block parity and check sequence",
        "Checked blocks, text and supported positions",
        SYNTH,
    ),
    "vdl2": Detail(
        "VHF Data Link Mode 2",
        "Built-in demodulation, error correction and frame check",
        "Checked clear AVLC bytes and supported applications; opaque envelopes stay link-only",
        "Real and synthetic",
    ),
    "dsc-mf": Detail(
        "MF maritime digital selective call",
        "Built-in FSK, symbol and end-to-end checks",
        "Call fields and checked positions",
        SYNTH,
    ),
    "dsc-vhf": Detail(
        "VHF maritime digital selective call",
        "Built-in FSK, symbol and end-to-end checks",
        "Call fields and checked positions",
        SYNTH,
    ),
    "rds": Detail(
        "FM Radio Data System",
        "Built-in FM multiplex and RDS block checks",
        "Service fields; RadioText only with explicit permission",
        SYNTH,
    ),
    "cw": Detail(
        "Morse code",
        "Built-in carrier or audio timing; no checksum",
        "Text, speed and score",
        "Real and synthetic",
    ),
    "cw-fm": Detail(
        "Morse code on FM",
        "Built-in FM and tone timing; no checksum",
        "Text, speed, tone and possible calls heard",
        "Real and synthetic",
    ),
    "rtty": Detail(
        "Radioteletype",
        "Built-in frequency-shift demodulation; framing only",
        "Text, baud, shift and score",
        SYNTH,
    ),
    "psk31": Detail(
        "31 baud phase-shift keying",
        "Built-in phase tracking; no checksum",
        "Text, baud and score",
        SYNTH,
    ),
    "wspr": Detail(
        "Weak Signal Propagation Reporter",
        "Built-in USB audio and slot extraction; external weak-signal decoder; output is an observation here",
        "Slot, text, offsets, power and drift",
        "No confirmed positive recording here",
    ),
    "ardop": Detail(
        "Amateur Radio Digital Open Protocol",
        "Built-in audio; external modem, Reed-Solomon and data CRC",
        "Frame type, session, corrections and checked payload",
        SYNTH,
    ),
    "sstv": Detail(
        "Slow-scan television",
        "Built-in audio, mode parity and line sync; no picture integrity check",
        "Private PPM and mode",
        "Synthetic: Martin M1, Scottie S1, Robot 36 and PD90",
    ),
    "feldhell": Detail(
        "Feld Hell keyboard raster",
        "Built-in raster timing; no checksum",
        "Private raster and column rate",
        SYNTH,
    ),
    "wefax": Detail(
        "Weather fax",
        "Built-in start, phasing and line timing; no picture integrity check",
        "Private PPM and stop-tone observation",
        SYNTH,
    ),
    "ft8-lib": Detail(
        "FT8 / FT4 via ft8_lib",
        "Built-in USB audio and slot extraction; external synchronisation, correction and CRC",
        "Checked slots; sync score is not signal-to-noise ratio",
        STAND_IN,
    ),
    "freedv-rade": Detail(
        "FreeDV RADE V2 modem",
        "Built-in input preparation; external modem; no speech or message checks",
        "Valid modem output counts, no features or speech",
        STAND_IN,
    ),
    "rds2": Detail(
        "Extended Radio Data System",
        "Built-in FM multiplex extraction; external group decoder",
        "Measured group and service fields, clock time, RadioText and transfer size; no Traffic Message Channel messages, audio or files",
        STAND_IN,
    ),
    "acars-apps": Detail(
        "ACARS application type",
        "Built-in ACARS block checks; external application CRC for ARINC 622",
        "Checked application type only",
        "Synthetic through the image helper check",
    ),
    "meshcore-soft": Detail(
        "MeshCore with soft decisions",
        "Built-in burst and symbol detection; external soft decisions; built-in payload CRC",
        "Checked SF8 frame measurements",
        "Synthetic through the image helper check",
    ),
    "dab-cli": Detail(
        "Digital Audio Broadcasting scan",
        "External ensemble reader; no programme selected",
        "Measured service count. With a single ensemble, IDs, label and signalled time when available. No dynamic programme labels",
        STAND_IN,
    ),
    "iridium-sniffer": Detail(
        "Iridium broadcast (explicit sniffer)",
        "External burst extraction and parser with built-in signalling filters; no voice",
        "Broadcast timing, satellite and beam fields, plus Ring Alert coordinates and geocentric radius when present; no paging or voice",
        STAND_IN,
    ),
    "inmarsat-sniffer": Detail(
        "Inmarsat SafetyNET headers (explicit sniffer)",
        "External demodulation; no checksum evidence in this output",
        "Public EGC header, text and area fields plus station fields when present; measured only",
        STAND_IN,
    ),
    "acarsdec": Detail(
        "ACARS measurement adapter",
        "Built-in AM input preparation; external message reader; no frames retained",
        "AM level and error count only",
        STAND_IN,
    ),
    "dumpvdl2": Detail(
        "VDL Mode 2 measurement adapter",
        "External frame reader; no frames retained",
        "Burst length only",
        STAND_IN,
    ),
    "dumphfdl": Detail(
        "HF Data Link measurement adapter",
        "External frame reader; no frames retained",
        "Bit rate only",
        STAND_IN,
    ),
    "readsb": Detail(
        "Mode S measurement adapter",
        "External raw frame reader; built-in zero-remainder CRC check",
        "Downlink format counts, not positions or messages",
        STAND_IN,
    ),
    "dfm": Detail(
        "DFM weather radiosonde",
        "Built-in FM discriminator; external Hamming check",
        "Weather fields, checked positions and `frame_hex` when supplied",
        "Synthetic or stand-in",
    ),
    "rs41": Detail(
        "RS41 weather radiosonde",
        "Built-in FM discriminator; external block CRC",
        "Weather fields, checked positions and `frame_hex`",
        "Synthetic or stand-in",
    ),
    "m10": Detail(
        "Meteomodem radiosonde",
        "Built-in FM discriminator; external Meteomodem checksum",
        "Weather fields, checked positions and `frame_hex` when supplied",
        "Synthetic or stand-in",
    ),
    "lrpt": Detail(
        "Low Rate Picture Transmission",
        "External demodulation and image products; built-in transfer-frame checks. Tries every compatible weather pipeline unless `SATDUMP_WEATHER` names one",
        "Private weather images, checked frame counts, and measured images below the checked threshold",
        "Fixture checks; no image reception proof",
    ),
    "hrpt": Detail(
        "High Resolution Picture Transmission",
        "External demodulation and image products; built-in transfer-frame checks. Tries every compatible weather pipeline unless `SATDUMP_WEATHER` names one",
        "Private weather images, checked frame counts, and measured images below the checked threshold",
        "Fixture checks; no image reception proof",
    ),
    "inmarsat-c": Detail(
        "Inmarsat-C marine satellite signalling",
        "SatDump first; shared STD-C packet parser for SatDump frames and weak native frames. "
        "Walks checksum-verified packets, joins messages by station, logical channel and sequence, "
        "links announcements and decodes IA5/ITA2 text. "
        "See [fallback limits](listen.md#writing-results-from-a-recording)",
        "Checked bulletin, EGC text and areas, FleetNET/system/group EGC, joined single-ship "
        "messages with announcements, non-EGC packets and `frame_hex`; binary keeps clear headers "
        "and `payload_hex`",
        "Synthetic headers at 1 dB Es/N0, joined packets and standalone frames",
    ),
    "inmarsat-aero-600": Detail(
        "Inmarsat Aero at 600 bit/s",
        "Choose a known Aero channel or accept the rate-named scan; external file-only demodulation on Linux with libseccomp; built-in CRC-16 on complete signal units and message joining with optional application helper",
        "Checked signal units with `frame_hex`, direction, channel type and aircraft address; joined ACARS, ADS-C positions/time and CPDLC messages; incomplete messages marked",
        "Synthetic unit, join and rate checks; Linux adapter stand-ins",
    ),
    "inmarsat-aero-1200": Detail(
        "Inmarsat Aero at 1200 bit/s",
        "Choose a known Aero channel or accept the rate-named scan; external file-only demodulation on Linux with libseccomp; built-in CRC-16 on complete signal units and message joining with optional application helper",
        "Checked signal units with `frame_hex`, direction, channel type and aircraft address; joined ACARS, ADS-C positions/time and CPDLC messages; incomplete messages marked",
        "Synthetic unit, join and rate checks; Linux adapter stand-ins",
    ),
    "inmarsat-aero-10500": Detail(
        "Inmarsat Aero at 10,500 bit/s",
        "Choose a known Aero channel or accept the rate-named scan; external file-only demodulation on Linux with libseccomp; built-in CRC-16 on complete signal units and message joining with optional application helper",
        "Checked signal units with `frame_hex`, direction, channel type and aircraft address; joined ACARS, ADS-C positions/time and CPDLC messages; incomplete messages marked",
        "Synthetic unit, join and rate checks; Linux adapter stand-ins",
    ),
    "inmarsat-aero-8400": Detail(
        "Inmarsat Aero C-channel at 8,400 bit/s",
        "Choose a known C-channel or accept the rate-named scan; external file-only demodulation on Linux with libseccomp; built-in CRC-16 on the three signal units in each C-channel frame. AMBE voice is not decoded because the codec licence does not allow redistribution here",
        "Checked C-channel signalling units and call details with `frame_hex`; no audio",
        "Synthetic C-channel checks and Linux adapter stand-ins",
    ),
    "orbcomm": Detail(
        "ORBCOMM satellite signalling",
        "External STX demodulation and deframing; built-in Fletcher-16 check and signalling filter",
        "Checked channel lists, gateway/network, ephemeris and element fields with `frame_hex`",
        "Fixture checks; no image reception proof",
    ),
    "iridium": Detail(
        "Iridium satellite signalling",
        "External burst extraction and parser; standalone listen reads the available band, including simplex",
        "Checked broadcast, clear messaging (`IMS`) and system info (`ISY`) fields, plus checked Ring Alert positions. No voice or private payloads",
        "Fixture checks; no image reception proof",
    ),
    "sat-telemetry": Detail(
        "Amateur satellite telemetry",
        "External SatYAML demodulation and deframing; built-in admission of known checked formats",
        "Checked fields, or measured lengths and `frame_hex` for other CCSDS transmitters. For GEOSCAN/USP/AX.25 only the checked payload is kept",
        "Fixture checks; no image reception proof",
    ),
    "sensor-rtl433": Detail(
        "Short-range sensors and meters",
        "External demodulation and integrity checks; built-in admission and filtering",
        "Checked device readings and measured exceptions",
        SENSOR_TESTS,
    ),
    "tyre-rtl433": Detail(
        "Tyre-pressure sensors",
        "External demodulation and checks; built-in corroboration and a separate BMW Gen 5 path",
        "Typed tyre readings and confidence",
        SENSOR_TESTS,
    ),
    "toyota-tpms": Detail(
        "Toyota tyre-pressure sensors",
        "External demodulation and checks; built-in model filter",
        "Checked tyre fields",
        SENSOR_TESTS,
    ),
    "eurochron": Detail(
        "Eurochron-compatible weather sensors",
        "Built-in pulse slicing and repeat agreement; external reader adds unmatched reports; no CRC claim",
        "Measured readings and partial reports",
        "Real and synthetic repeat evidence; readings are not checked messages",
    ),
    "x3d": Detail(
        "Delta Dore X3D home devices",
        "External demodulation and integrity checks; built-in model and privacy filter",
        "Checked device fields",
        SENSOR_TESTS,
    ),
    "telemetry-crc8": Detail(
        "Short CRC-8 telemetry",
        "Built-in burst slicing and CRC-8/MAXIM-DOW",
        "Checked bytes, sequence and symbol rate",
        "Real and synthetic",
    ),
    "dme": Detail(
        "Distance measuring equipment",
        "Built-in pulse-pair and Morse timing; no range calculation",
        "Pulse measurements and repeated station ident where supported",
        SYNTH,
    ),
    "nav-ident": Detail(
        "VOR, NDB and ILS station tones",
        "Built-in tone and Morse timing; no packet check",
        OBS,
        SYNTH,
    ),
    "navtex": Detail(
        "NAVTEX maritime bulletins",
        "Built-in SITOR-B time diversity and complete bulletin envelope checks",
        "Station, subject, serial and bulletin text only with data retention enabled",
        SYNTH,
    ),
    "mains-energy": Detail(
        "myenergi mains energy link",
        "Built-in FSK framing and CRC-16",
        "Checked RF frames, unmasked Eddi/Zappi/Harvi/Libbi readings, serial parties and frame bytes",
        SYNTH,
    ),
    "dvbt2-l1": Detail(
        "DVB-T2 L1 signalling",
        "Built-in P1 and L1 checks (CRC, BCH and LDPC)",
        "Transmission and checked physical layer pipe parameters; no programmes or retained IQ",
        SYNTH,
    ),
    "dvbt-tps": Detail(
        "DVB-T transmission parameters",
        "Built-in TPS search and BCH checks",
        "Transmission parameters only; no programmes",
        SYNTH,
    ),
    "gen2-query": Detail(
        "UHF RFID reader queries",
        "Built-in query timing and check bits",
        "Query counts only; no tag data",
        SYNTH,
    ),
    "carrier-keying": Detail(
        "Keyed carrier observation", "Built-in envelope timing; no message check", OBS, SYNTH
    ),
    "observe": Detail(
        "Unclassified channel observation", "Built-in power and timing measurements", OBS, SYNTH
    ),
    "ads-b": Detail(
        "ADS-B flight broadcasts",
        "Built-in Mode S pulse and CRC checks; position needs matching evidence",
        "Checked frame fields and positions",
        SYNTH,
    ),
    "mode-s": Detail(
        "Mode S transponder replies",
        "Built-in direct check or address parity with earlier evidence",
        "Checked frame fields and supported positions",
        SYNTH,
    ),
    "uat": Detail(
        "Universal Access Transceiver flight broadcasts",
        "Built-in Reed-Solomon and frame checks",
        "Checked frame fields and positions",
        SYNTH,
    ),
    "beacon-406": Detail(
        "406 MHz distress beacon",
        "Built-in frame sync and BCH checks",
        "Checked beacon fields and supported positions",
        SYNTH,
    ),
    "beacon-406-sgb": Detail(
        "Second-generation distress beacon",
        "Built-in frame sync and BCH checks",
        "Checked beacon fields and supported positions",
        SYNTH,
    ),
    "beacon-homing": Detail(
        "Distress beacon homing signal", "Built-in modulation and timing measurements", OBS, SYNTH
    ),
    "sigfox": Detail(
        "Sigfox uplink",
        "Built-in burst demodulation and CRC",
        "Private checked frame fields; no authentication claim",
        SYNTH,
    ),
    "lora": Detail(
        "LoRa physical frames",
        "Built-in chirp and header checks; payload CRC where present",
        PACKET,
        SYNTH,
    ),
    "lorawan": Detail(
        "LoRaWAN frames",
        "Built-in LoRa and frame layout; no network authentication claim",
        PACKET,
        SYNTH,
    ),
    "meshtastic": Detail(
        "Meshtastic LoRa frames",
        "Built-in chirp, frame and payload checks",
        "Frame metadata; no protected text",
        SYNTH,
    ),
    "meshcore": Detail(
        "MeshCore LoRa frames",
        "Built-in chirp, symbol and payload checks; optional soft-decision retry",
        "Frame metadata; no protected text",
        SYNTH,
    ),
    "ramses2": Detail(
        "RAMSES II heating controls",
        "Built-in slicing and sum8; partial frames stay unverified",
        "Checked fields and marked partial reports",
        SYNTH,
    ),
    "zwave": Detail(
        "Z-Wave home controls",
        "Built-in slicing, XOR-8 or CRC-16; protected commands omitted",
        "Checked frame fields",
        SYNTH,
    ),
    "wmbus": Detail(
        "Wireless M-Bus meters",
        "Built-in link checks; clear ELL unwrapped, Diehl PRIOS LFSR and published default AES keys decoded with provenance, standard VIFEs, manufacturer blocks and compact pairing; unknown-key data withheld",
        "Checked link, decoded readings, parties, records and frame bytes",
        SYNTH,
    ),
    "wize-ld1200": Detail(
        "Wize LD1200",
        "Built-in demodulation and format checks where available; clear `data` and `data-prio` (`key_id == 0`) also decode on `mbus-n-b`",
        "Private packet fields, clear L7 bytes, parties and frame bytes",
        SYNTH,
    ),
    "lj1200": Detail(
        "LJ1200 beacon and reply signalling",
        "Built-in FSK and BCH checks",
        "Checked frame fields",
        "Real and synthetic",
    ),
    "msf60": Detail(
        "MSF 60 kHz time signal",
        "Built-in AM; odd parity in each complete ordinary minute",
        "Measured civil time, DUT1 and summer-time fields, separate from the recording clock",
        SYNTH,
    ),
    "dcf77": Detail(
        "DCF77 time signal",
        "Built-in AM; even parity in each complete ordinary minute",
        "Measured civil time, weather, call, DST and leap announcement fields, separate from the recording clock",
        SYNTH,
    ),
    "tdf162": Detail(
        "TDF 162 kHz time signal",
        "Built-in phase modulation; even parity and Hamming-weight check in each complete minute",
        "Measured civil time, DST, leap warning, holiday and Hamming-weight fields, separate from the recording clock",
        SYNTH,
    ),
    "dgps": Detail(
        "Marine DGPS beacon",
        "Built-in MSK at 50, 100 or 200 bit/s; three linked RTCM messages with parity and sequence checks",
        "Checked station identity and party, Type 3 coordinates, Type 7 almanac, Type 16 safety text and `frame_hex`",
        SYNTH,
    ),
    "slowlink": Detail(
        "Slow FSK packet link",
        "Built-in demodulation and frame checks",
        PACKET,
        "Real and synthetic",
    ),
    "countdown-fsk": Detail(
        "Countdown FSK bursts",
        "Built-in burst sync, timing and partial check",
        "Partial report with countdown and timing; not checked payload",
        SYNTH,
    ),
    "repeated-block-fsk": Detail(
        "Repeated-block FSK bursts",
        "Built-in repeat and timing comparison; weekly heating programme schedule",
        "Partial report with repeat agreement, header fields and parsed schedule",
        SYNTH,
    ),
    "slotted-fsk": Detail(
        "Slotted FSK bursts",
        "Built-in burst and slot search with supported frame checks",
        "Checked light fields and frame bytes, or partial slot observations with raw bits",
        SYNTH,
    ),
    "short-sync-fsk": Detail(
        "Short sync FSK bursts",
        "Built-in burst timing and sync",
        "Partial frame and timing observations",
        SYNTH,
    ),
    "paired-mark-ook": Detail(
        "Paired-mark on-off keying",
        "Built-in burst timing and pulse shape",
        "Partial frame and timing observations",
        SYNTH,
    ),
    "fsk-30000": Detail(
        "30 kbaud FSK bursts",
        "Built-in sync, length and CRC-8/MAXIM-DOW checks",
        "Checked frame and protected payload bytes, or measured length and offset",
        SYNTH,
    ),
    "fsk-2504": Detail(
        "FSK telemetry with 2504 prefix",
        "Built-in preamble, sync and field relationship checks; no checksum",
        "Partial codewords with frame bytes and repeated fields",
        "See recognition evidence",
    ),
    "polled-20000": Detail(
        "20 kbaud polled FSK",
        "Built-in framing; no payload checksum",
        "Partial repeated codewords with frame bytes and timing, or measurements",
        "See recognition evidence",
    ),
    "repeated-ppm": Detail(
        "Repeated pulse-position modulation",
        "Built-in repeated-row comparison; not a checksum",
        "Partial repeated words with frame bytes and offset, or measurements",
        SYNTH,
    ),
    "pulse-12": Detail(
        "Repeated twelve-cell signalling",
        "Built-in waveform or frame measurements; no checksum",
        "Partial corroborated codewords with frame bytes and timing, or measurements",
        "See recognition evidence",
    ),
    "qam-10000": Detail(
        "10 kbaud QAM packet radio",
        "Built-in training and demodulation; BCH(127,71) and CRC-16/X-25 checks",
        "Checked QPSK, 16QAM and 64QAM frame bytes, lengths and measurements",
        SYNTH,
    ),
    "ffsk-3b28": Detail(
        "FFSK bursts with 3B28 sync",
        "Built-in sync and supported check counts",
        "Frame measurements",
        "See recognition evidence",
    ),
    "manchester-7812": Detail(
        "7812.5 bit/s Manchester packets",
        "Built-in framing and CRC-8 check",
        "Checked frame and payload bytes, or measured frame fields",
        SYNTH,
    ),
}

DETECTOR_NOTES = {
    "provoice": Detail(
        "ProVoice",
        "Built-in full-length traffic-channel sync measurement; no voice decoding",
        "Measured sync counts; no identities or audio",
        SYNTH,
    ),
    "tetrapol": Detail(
        "TETRAPOL",
        "Built-in repeated frame sync measurement; no traffic-frame check",
        "Measured frame timing only; no traffic or audio",
        SYNTH,
    ),
}

SAME_DETAIL = {"nxdn96": "nxdn48", "ft4-lib": "ft8-lib", "m20": "m10"}
PACKET_INFO = registration()


def listed_modes() -> dict[str, list[str]]:
    """Use the public offline CLI listing without starting any tools or readers."""
    output = io.StringIO()
    with redirect_stdout(output):
        if cli.main(["listen", "modes"]) != 0:
            raise ValueError("listen modes did not succeed")
    groups: dict[str, list[str]] = {}
    for line in output.getvalue().splitlines():
        if line.endswith(":") and not line.startswith(" "):
            modes = groups.setdefault(line[:-1], [])
        else:
            modes.extend(line.split())
    all_modes = [mode for modes in groups.values() for mode in modes]
    if not all_modes:
        raise ValueError("listen modes did not list any modes")
    if len(set(all_modes)) != len(all_modes):
        raise ValueError("listen modes listed a mode twice")
    return groups


KNOWN = load()
HARVEST_BROADCAST = {
    "rds": Detail(
        "FM Radio Data System",
        "Built-in FM multiplex and RDS block checks",
        "Checked public service fields, including station name and RadioText by default",
        SYNTH,
    ),
    "wfm": Detail(
        "FM broadcast metadata",
        "Built-in FM multiplex and RDS block checks",
        "Checked public RDS observations, not programme audio",
        SYNTH,
    ),
    "dab": Detail(
        "DAB metadata",
        "Built-in Mode I synchronisation and FIB CRC",
        "Checked ensemble, service and other public FIC fields, not programme audio",
        SYNTH,
    ),
    "gsm": Detail(
        "GSM and GSM-R metadata",
        "Built-in FCCH acquisition, SCH parity and SI3 Fire code",
        "Checked cell broadcast fields, not subscriber or traffic data",
        SYNTH,
    ),
}


def detail(mode: str, family: str) -> Detail:
    mode = SAME_DETAIL.get(mode, mode)
    if family == "metadata" and mode in HARVEST_BROADCAST:
        return HARVEST_BROADCAST[mode]
    if mode in MODE_NOTES:
        return MODE_NOTES[mode]
    if family == "analogue voice":
        return Detail(
            "Analogue audio",
            "Built-in carrier or squelch search and AM, FM or sideband audio; external audio encoding only",
            "Call rows and audio",
            SYNTH,
        )
    if mode in FLDIGI:
        prefix = re.sub(r"-?\d.*$", "", mode.removeprefix("8"))
        label = {"psk": "8PSK" if mode.startswith("8") else "PSK", "dominoex": "DominoEX"}
        return Detail(
            f"{label.get(prefix, prefix.upper())} keyboard modem",
            "Built-in audio input; external benchmark modem; no accepted message checksum",
            "Text, profile, printable fraction and contrast observations",
            SYNTH if mode == "psk63" else "No confirmed positive recording here",
        )
    if mode.startswith("js8") and family == "amateur":
        return Detail(
            "JS8 keyboard weak-signal mode",
            "Built-in USB and slot extraction; external correction and CRC-12, then JS8Py text parsing",
            "Slot, text, payload and available party fields",
            STAND_IN,
        )
    if mode.startswith("datv-") and family == "amateur":
        return Detail(
            "Digital amateur television (DVB-S)",
            "External QPSK demodulation at code rate 1/2; built-in PAT and PMT CRC; optional external video preview",
            "Programme tables and stream fields; optional unchecked first frame",
            "Synthetic at 1000 kBd; other rates not confirmed here",
        )
    if mode.startswith("atv-") and family == "amateur":
        return Detail(
            "625-line analogue television",
            "Built-in AM or FM, line and field sync; no picture integrity check",
            "Private monochrome field preview",
            "Synthetic AM; FM not confirmed here",
        )
    if mode.startswith("packet-") and family == "amateur":
        return Detail(
            "AX.25 packet radio (external modem)",
            "Built-in audio input; external modem checks FCS; built-in address and layout filters",
            "Checked bytes without FCS, addresses, path and data",
            "Synthetic except the alternate 2400-j mapping",
        )
    if family == "amateur" and mode in LISTEN_DEVICES:
        checked = mode in {"ft4", "ft8", "fst4", "fst4w", "msk144"}
        return Detail(
            f"{mode.upper()} weak-signal slots",
            "Built-in USB and slot extraction; external decoder; "
            + ("correction and CRC" if checked else "observations only in airsweeper"),
            "Private slot text, levels, timing and frequency offsets",
            SYNTH if mode in {"ft8", "fst4", "q65"} else "No confirmed positive recording here",
        )
    if family == "offline decoders" and mode in {"imet4", "imet54", "lms6", "meisei"}:
        return Detail(
            f"{mode.upper()} weather radiosonde (IQ adapter)",
            "External IQ decoder and its frame checks",
            "Weather fields and checked positions",
            STAND_IN,
        )
    if family == "digital voice":
        return Detail(
            mode.upper() + " digital voice", "Voice chain", "Call rows and audio", VOICE_SYNC
        )
    if family == "metadata":
        return Detail(
            ("FM broadcast" if mode == "wfm" else mode.upper()) + " metadata",
            "Built-in synchronisation, broadcast checks or measurements",
            "Measured broadcast facts, not user traffic, audio or message text",
            "See recognition evidence",
        )
    label = KNOWN[mode].label if mode in KNOWN else mode.replace("-", " ").capitalize()
    if mode in PACKET_INFO.measured or family in {"pulses", "pulse_train"}:
        return Detail(
            label, "Built-in waveform or frame measurements", OBS, "See recognition evidence"
        )
    fields = PACKET_INFO.named_fields.get(mode)
    proof = SYNTH if family in {"srd", "meters", "enocean"} else "No reader result established here"
    saves = f"Packet fields such as {code_list(fields)}" if fields else PACKET
    return Detail(label, "Built-in demodulation and format checks where available", saves, proof)


def code_list(items) -> str:
    return ", ".join(f"`{item}`" for item in items) or "None"


def helpers_for(mode: str, readers: set[str]) -> tuple[str, ...]:
    # A listen name can use a packet reader or have its own entry in the program registry.
    candidates = {mode, f"listen-{mode}", *readers}
    used = {
        name
        for reader in candidates
        for name in decoder_programs.programs_for(reader, include_optional=True)
    }
    return tuple(name for name in decoder_programs.PROGRAMS if name in used)


def image_for(detail: Detail, helpers: tuple[str, ...], bundle: dict[str, str]) -> str:
    if not helpers:
        return "Built in"
    optional = {"dsd-neo", "dsd-pool", "gnuradio-config-info"}
    if any(
        name not in bundle and not SOURCES[name].base_image
        for name in helpers
        if name not in optional
    ):
        return "No; supply missing tools"
    if detail.name.startswith("Digital amateur television"):
        return "Yes for tables; no preview with audio FFmpeg"
    return "Yes"


HEAD = """---
description: Find who decodes each radio signal, which tools you need, what each reader saves, and how its results were tested.
kind: reference
reader: operator
---

<!-- Generated by just decoder-page. Do not edit by hand. -->

# What decodes what

Pick a row to see which part reads your recording and whether you need to supply a program.
[What airsweeper can recognise](detectors.md) covers sweep recognition and its tests, not proof
that a reader can extract content. A recording or weak signal can fail to decode even if its type is known.

The **Default image** column describes the build recipe for Linux amd64 and arm64. The default build
includes the 23-program decoder bundle alongside audio-only FFmpeg, Python and the MeshCore and ACARS
application helpers. Its bundled `rtl_433` replaces Debian's program.

CI passed all 23 invented-sample checks on Linux amd64 and arm64 as the image's normal user, with
no network access or host mounts. All 23 checks also passed on the public arm64 digest of a
signed `:main` build.

A maintainer compared the signed amd64 image with the existing worker on 559 saved samples across
75 readers, offline and read-only. Without extra decoders, 555 samples matched. The four differences
were short Yaesu System Fusion samples: the image does not include `dsd-neo`. All 559 matched after
mounting [`dsd-neo` and its libraries](extra-decoders.md#build-dsd-neo-for-local-use) read-only.
The saved-sample comparison did not cover arm64. These checks do not prove reception for every mode.

Run `airsweeper decoder-programs` inside an image to check the registered programs it finds and the
versions it knows.

For local installs, **Built in** means no separate decoder program. Other rows name required
helpers or explicitly marked alternatives. Installing a tool does not replace the ordinary mode
or change a saved plan. A missing tool can stop a selected adapter or leave a harvest read
retryable. It is not evidence of silence. Radiosonde readers look on `PATH` first, then in the
configured `AUTORX_DIR`. A scan names both iMet waveforms `imet`, so the planner lists both readers.
Use `cluster-plan --reader` to keep only a known variant. The preview reports unavailable tools
without changing the plan. If the DATV preview step fails, the checked programme tables can still
be saved. Satellite telemetry retries an empty 1200 baud USP result with a narrower setting in the
same tool. It does not switch to another decoder.

`packet-meshcore` runs without `meshcore-phy`. If the worker can use the helper, record its verified
version under `packet-meshcore` in the [release inventory](operations.md#check-the-two-releases).
If you cannot verify the version of an available helper, omit the reader entry rather than reporting
that it uses no tools.

Choose [authorised recordings](law-and-privacy.md) only. Keep the private exports with their
recording provenance. An open-source licence is not a conclusion about patents, local listening
rules or permission to distribute a particular build.
"""

VOICE = """## Digital voice selection

The built-in reader looks for sync, cuts an interval and prepares discriminator audio. The selected
DSD reader handles voice framing, error correction, signalling and speech. Built-in checked data
paths remain separate. They can help with call headers, timing and positions, but do not synthesise
speech. FFmpeg encodes output audio; it is not the over-the-air codec. The CLI checks for FFmpeg
before voice export. Harvest stages WAV before final encoding.

{choices}

- `dsd-fme-neo` keeps FME's demodulation, correction and call handling. For AMBE and IMBE it
  uses [mbelib-neo](https://github.com/arancormonk/mbelib-neo) by default. `AIRSWEEPER_VOCODER=legacy`
  selects classic mbelib in that build and in a pool linked the same way. Start a fresh process.
- `dsd-fme` uses classic [mbelib](https://github.com/szechyjs/mbelib) (ISC, revision `9a04ed5c`)
  for AMBE and IMBE. M17 uses [Codec2](https://github.com/drowe67/codec2) (LGPL-2.1-or-later, library
  package `1.2.0-4`). The bundled FME builds replace the original D-STAR header reader with an MIT
  one. The combined-program licence and codec patent questions are separate.
- `dsd-neo` is a separate Fusion reader using mbelib-neo, not another name for `dsd-fme-neo`.
  It is tried first for Fusion because it can retain short fragments. It runs outside any FME pool.
- `dsd-pool` is an explicit Linux launcher for a warm FME build, not the next standalone fallback.
  Set `AIRSWEEPER_HARVEST_DECODER_POOL` for harvest, or choose the pool option for `listen`. A pool
  uses the decoder and codec it was linked with. The bundled pool links the Neo build without TETRA
  tables. A missing standalone choice leads to the normal missing-tool error; a pool failure does
  not trigger a standalone retry. DMR voice timeouts get one fresh attempt.

Call rows can include an encryption indication, checked position evidence and audio. An explicitly
encrypted call keeps metadata but not audio. An unknown indication stays unknown. Supported new
readers can put corrected speech frames in the private MP3. The frames are not raw samples or parity.

The image's tool check does not prove Phase 2 voice decoding, or reception on a live call.
"""


TABLE = (
    "| Signal | `listen` mode | Harvest reader | Work and checks | Outside programs | Default image | Saves | Reader evidence |",
    "| --- | --- | --- | --- | --- | --- | --- | --- |",
)


def mode_list(modes: list[str]) -> str:
    rates: dict[int | None, list[str]] = defaultdict(list)
    for mode in modes:
        # Standalone Iridium uses the recording rate, not the tuned reader's rate.
        rate = LISTEN_DEVICES[mode][1] if mode in LISTEN_DEVICES and mode != "iridium" else None
        rates[rate].append(mode)
    return (
        "; ".join(
            code_list(names) + (f" ({rate / 1000:g} kS/s)" if rate else "")
            for rate, names in rates.items()
        )
        or "None"
    )


def show_rows(rows: dict, bundle: dict[str, str]) -> list[str]:
    lines = [*TABLE]
    for (info, helpers), (modes, readers) in rows.items():
        lines.append(
            f"| {info.name} | {mode_list(modes)} | {code_list(readers)} | {info.stages} | "
            f"{code_list(helpers)} | {image_for(info, helpers, bundle)} | {info.saves} | {info.proof} |"
        )
    return [*lines, ""]


def add_row(rows, info, helpers, modes=(), readers=()):
    row = rows.setdefault((info, helpers), ([], []))
    row[0].extend(modes)
    row[1].extend(sorted(readers))


def mode_tables(bundle: dict[str, str]) -> list[str]:
    groups = listed_modes()
    aliases = {alias: name for name, alias in MODES.items()}
    harvest = set(decode.registry()) | decode.EXTRA
    covered = set()
    lines = []
    for family, modes in groups.items():
        rows = {}
        for mode in sorted(set(modes) - aliases.keys()):
            # The DMR packet reader shares the data path, not the voice path.
            packet = "packet-dmr" if mode == "dmr-data" else f"packet-{mode}"
            candidates = {f"listen-{mode}", mode}
            if mode != "dmr":
                candidates.add(packet)
            readers = candidates & decode.EXTRA
            covered.update(readers)
            info = detail(mode, family)
            helpers = helpers_for(mode, readers)
            add_row(
                rows,
                info,
                helpers,
                [
                    mode,
                    *sorted(
                        alias for alias in aliases if aliases[alias] == mode and alias in modes
                    ),
                ],
                readers,
            )
        title = {
            "srd": "Short-range devices",
            "ble": "Bluetooth LE",
            "802154": "IEEE 802.15.4",
            "dect": "DECT",
            "ermes": "ERMES",
            "sgb": "Second-generation beacons",
            "modes": "Mode S and ADS-B",
            "uat": "UAT",
            "dvbt": "DVB-T",
            "qam_packet": "QAM packets",
            "ffsk_sync": "FFSK sync",
            "dme": "DME",
            "nav_ident": "Navigation ident",
            "timebeacons": "Time beacons",
            "dgps": "DGPS",
        }.get(family, family.replace("_", " ").capitalize())
        lines += [f"### {title}", "", *show_rows(rows, bundle)]
    rows = {}
    for name in sorted(harvest - covered):
        if name in decode.EXTRA:
            helpers = helpers_for(name, {name})
            prefix, _, rest = name.partition("-")
            mode = rest if prefix in {"packet", "metadata"} else name
            info = detail("dmr-data" if mode == "dmr" else mode, prefix)
        else:
            detector = decode.registry()[name]
            labels = [KNOWN[k].label for k in detector.types if k in KNOWN]
            label = (labels or [name.replace("-", " ").capitalize()])[0]
            info = DETECTOR_NOTES.get(name) or Detail(
                label,
                "Sweep recognition and detector checks, not a private listen export",
                "Detector findings and evidence",
                "[Recognition tests](detectors.md)",
            )
            helpers = detector.needs
        add_row(rows, info, helpers, readers=[name])
    lines += ["### Other harvest readers", "", *show_rows(rows, bundle)]
    info = MODE_NOTES["viewer-flex"]
    lines += [
        "### Viewer clip reader",
        "",
        f"`viewer-flex`: {info.stages}. It saves {info.saves.lower()}.",
        f"It uses {code_list(helpers_for('viewer-flex', set()))}. Evidence: {info.proof.lower()}.",
        "",
    ]
    return lines


def program_table(names: set[str], bundle: dict[str, str]) -> list[str]:
    lines = [
        "| Program | Project | Listed licence | Pin or reference version | Default amd64 / arm64 | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name in sorted(names):
        item = SOURCES[name]
        program = decoder_programs.PROGRAMS[name]
        licence = program.licence or item.licence
        notes = [] if program.readers else ["No registered reader."]
        if item.note:
            notes.append(item.note)
        pin = bundle.get(name, item.pin)
        if program.reason:
            notes.append(program.reason)
        if program.pin:
            receipt = f"`{program.pin}` (extras receipt)"
            pin = receipt if pin == "No repository pin" else f"{pin}; {receipt}"
        present = "Yes / yes" if name in bundle or item.base_image else "No / no"
        if name == "gnuradio-config-info":
            present = "Runtime dependency; see note"
        lines.append(
            f"| `{name}` | [{item.project}]({item.url}) | {licence} | {pin} | {present} | {' '.join(notes) or 'None'} |"
        )
    return lines


def kit_table(kits: list[decoder_programs.Program]) -> list[str]:
    lines = [
        "| Kit | Supports | Vendor terms | Version | Default amd64 / arm64 | Limits |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for kit in kits:
        lines.append(
            f"| `{kit.name}` | {', '.join(kit.readers)} | [{kit.licence}]({kit.terms}) | "
            f"{kit.pin} | No / no | {kit.reason} |"
        )
    return lines


def render() -> str:
    programs = decoder_programs.PROGRAMS
    kits = [item for item in programs.values() if item.location == "kit"]
    names = programs.keys() - {kit.name for kit in kits}
    with MANIFEST.open("rb") as manifest:
        inventory = manifest_programs(tomllib.load(manifest)["programs"])
    bundle = {name: row["version"] for name, row in inventory.items() if row["path"] is not None}
    changed = (names ^ SOURCES.keys()) | (inventory.keys() - names)
    if changed:
        raise ValueError(
            f"Reconcile public decoder source annotations: {', '.join(sorted(changed))}"
        )
    choices: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for mode in listed_modes()["digital voice"]:
        name = next((name for name, alias in MODES.items() if alias == mode), mode)
        choices[decoder_programs.dsd_choices(name)].append(mode)
    selection = "\n".join(
        f"- {code_list(modes)}: " + " then ".join(f"`{name}`" for name in chain) + "."
        for chain, modes in choices.items()
    )
    versions_link = "https://github.com/m7kni/airsweeper/blob/main/THIRD_PARTY.md"
    lines = [
        HEAD,
        "## Modes and readers",
        "",
        "`airsweeper listen modes` lists these mode names. Harvest reader names are for a channel plan.",
        "If both read the same mode, they share a row. The sweep first finds candidate signals; explicit",
        "offline modes start from the channel you choose. Rates shown are the requested complex channel",
        "rates, which include room for filtering. See the [listening guide](listen.md) for storage options",
        "and [Outside programs](#outside-programs) for versions and upstream links.",
        "",
        "BLE advertisements, 2.4 GHz IEEE 802.15.4 frames, DECT system information and ERMES batches",
        "stay `measured` in listen and harvest, even when a frame check passes. A frame check alone",
        "does not prove that noise passes less than once in a million recordings.",
        "",
        "Use `--save-data` with a private `--database` for the listen-only Ring Alert fields and the",
        "optional DAB and RDS2 adapters below. RDS2 RadioText stays in that private store, not in",
        "the command summary or sweep output. Harvest without `--retain` does not keep message",
        "content.",
        "",
        "The [legacy Mode A/C interrogation detector](detectors.md#interrogation) measures pulse timing",
        "during a sweep only. It has no listen mode or harvest channel reader.",
        "",
        *mode_tables(bundle),
        VOICE.format(choices=selection),
        "## Outside programs",
        "",
        f"The [source release for set 20261231-7]({SOURCE_RELEASE}) covers the bundle on both architectures.",
        f"See the [third-party notes]({versions_link}) for component terms and how to verify the source archive.",
        "A version here identifies the bundled or named local build, not what your installed image reports.",
        "The bundle inventory in the image is `/usr/share/doc/airsweeper/decoder-manifest.json`.",
        "For operator builds with recipes, use",
        "[Build optional decoders](operator-decoders.md). For other missing tools use the upstream",
        "instructions for your architecture and check the same reader environment.",
        "",
        "Run `airsweeper decoder-programs list` to see excluded tools, locally supplied extras and",
        "any action reported for them. The list does not install anything or execute files it finds",
        "through the extras lookup. See [Extra decoder programs](extra-decoders.md) for the one-off",
        "`decoder-programs fetch` command for supported downloads and for manual builds. No service",
        "downloads tools on startup. Mount the installed folder read-only in each consumer.",
        "",
        "A ready extra `rtl_433` takes priority without an environment setting. To keep the image's",
        "copy, move the extra and its version receipt out of the mounted folder. For other signal",
        "decoders the installed copy wins unless you set the override shown by `list`. An unusable",
        "extra does not replace an installed copy.",
        "",
        *program_table(names, bundle),
        "",
        "## Receiver kits",
        "",
        "These kits let the recorder use radio hardware. They do not read signals from a recording",
        "and are not listen modes or harvest channel readers. The base build includes the open",
        "SDRplay module, not the vendor API library or service.",
        "",
        *kit_table(kits),
        "",
        "The [SDRplay kit guide](extra-decoders.md#add-the-sdrplay-api) describes the separate",
        "one-off fetch and licence consent. `fetch all` does not include the kit. Starting the",
        "vendor service requires its own explicit licence acceptance in the receiving container.",
        "The list checks kit files and architecture, not API compatibility or a working radio.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the checked-in page is stale")
    args = parser.parse_args()
    text = render()
    if args.check:
        if not PAGE.is_file() or PAGE.read_text(encoding="utf-8") != text:
            parser.exit(1, "docs/decoders.md is stale; run just decoder-page\n")
        print("docs/decoders.md matches decoder sources")
    else:
        PAGE.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
