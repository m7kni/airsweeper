"""Optional offline outputs. MPT1327 sections 3 and 5, ETSI TS 102 361-1/-4,
ITU-R M.584. No plain bytes from failed checks or protected control blocks.
"""

import binascii
import re
from collections.abc import Iterator

import numpy as np
from scipy import signal

from airsweeper.listen_devices import CONTEXT_MODES
from airsweeper.listen_mpt import mpt, mpt_word
from airsweeper.listen_readers import MEASUREMENT_READERS, PACKET_READERS, reader

__all__ = [
    "LAYOUT",
    "MEASUREMENT_READERS",
    "PACKET_MODES",
    "PACKET_READERS",
    "am_channel",
    "clear_headers",
    "dmr",
    "fields",
    "mpt",
    "mpt_word",
    "narrow",
    "packets",
    "packets_with_checks",
    "page",
]

LAYOUT = {
    "zwave_r2": "home, source, flags, length, destination, body, XOR",
    "ramses2": "header, addresses, parameters, opcode, length, body, sum",
}

# A protected payload leaves only its clear outer evidence. In particular, no
# frame, body, text, media or decoded reading is promoted by this projection.
_PROTECTED_FIELDS = frozenset(
    """
    encrypted protected protected_voice body_encrypted access_restricted access_label
    privacy_evidence payload_state payload_skipped payload_reason payload_checked
    type subtype variant frame_type message_type call_type pdu_type slot_type kind mode protocol
    source source_id destination destination_id sender receiver target talkgroup group address
    address_type addresses id parties home
    system system_id system_code network site model manufacturer medium version colour colour_code
    color nac ran mcc mnc location_area slot grant_slot rest_slot feature_set call_id
    service service_options opcode function sap extended_sap packet_format blocks sequence priority
    emergency cipher_type algorithm key_id encryption_mode air_interface_encryption security_mode
    utc start_utc onset_utc seconds duration_s time_basis time_window_s timing sample_offset
    sample_start length_samples event_index frequency_hz freq_hz control_hz mhz width_hz
    bandwidth_hz channel rf_channel main_carrier snr snr_db level_db dbfs
    modulation symbol_rate deviation_hz occupied_hz line_hz sync layout frame_bits repeat_seconds
    group_id factor coding_rate profile_hint check passed checked certainty crc corrected_bits
    corrected_words phase_corrected_bits phase_corrected_words address_corrected complete
    length control access ci header_hex header_only extended_link manufacturer_code device device_manufacturer
    device_version device_medium wize_version network_id counter l6_app
    latitude longitude altitude_m speed_kmh course_deg position_format fix_time
    packet_type packet_name aes_id ges_id q_no ref_no seq_no no_of_bytes_in_last_su
    direction registration label block_id ack more incomplete aircraft_address bit_rate
    channel_type ground_station flight flight_id call_details binary text_encoding application
    announcement station satellite les_id logical_channel mes_id mes_id_hex presentation
    message_reference_number number_of_packets sub_address downlink_mhz address_hex shape area
    service_name
    """.split()  # noqa: SIM905 - easier to read
)


def clear_headers(item: dict) -> dict:
    """Project a protected or encrypted row to its clear outer header fields."""
    return {key: value for key, value in item.items() if key in _PROTECTED_FIELDS}


def fields(mode: str, item: dict) -> dict:
    result = dict(item)
    if "frame_hex" not in result:
        return result
    b = bytes.fromhex(result["frame_hex"])
    result["layout"] = LAYOUT[mode]
    if mode == "ramses2":
        n = 1 + 3 * (3, 1, 2, 2)[b[0] >> 2 & 3]
        p = n + (b[0] & 3).bit_count()
        result.update(
            addresses=[b[i : i + 3].hex() for i in range(1, n, 3)],
            parameters=b[n:p].hex(),
            opcode=b[p : p + 2].hex(),
            body_length=b[p + 2],
            body_hex=b[p + 3 : -1].hex(),
        )
    elif mode == "zwave_r2":
        result.update(home=b[:4].hex(), source=b[4], flags=b[5:7].hex(), destination=b[8])
    return result


def page(line: str) -> dict:
    if match := re.fullmatch(
        r"POCSAG(\d+):\s+Address:\s*(\d+)\s+Function:\s*(\d+)\s*(?:(\w+):\s*)?(.*)", line
    ):
        return {
            "speed": int(match[1]),
            "address": int(match[2]),
            "function": int(match[3]),
            "type": match[4],
            "text": match[5],
        }
    if line.startswith("FLEX_NEXT|"):
        parts = line.split("|", 8)
        if len(parts) == 9:
            _, _, modulation, route, address, service, kind, flags, text = parts
            rate, _, levels = modulation.partition("/")
            if rate.isdecimal() and levels.isdecimal() and address.isdecimal():
                return {
                    "speed": int(rate),
                    "levels": int(levels),
                    "routing": route,
                    "address": address,
                    "service": service,
                    "type": kind,
                    "flags": flags,
                    "text": text,
                }
    if match := re.search(
        r"\b(1600|3200|6400)/(\d)\b(.*?)[| ](ALN|NUM|TON|BIN|HEX|SPN|INS|SIN|NNM|UNK)[| ](.*)", line
    ):
        return {
            "speed": int(match[1]),
            "levels": int(match[2]),
            "routing": match[3].strip(" |"),
            "type": match[4],
            "text": match[5],
        }
    return {"text": line}


def dmr(dibits: np.ndarray, kind: int) -> dict | None:
    """ETSI TS 102 361-1 systematic BPTC bits after slot type verification."""
    if kind not in (3, 4, 6) or len(dibits) != 98:
        return None
    air = np.unpackbits(dibits[:, None], axis=1)[:, -2:].ravel()
    v = air[np.arange(196) * 181 % 196]
    data = np.packbits(np.r_[v[4:12], v[16:136].reshape(8, 15)[:, :11].ravel()]).tobytes()
    mask = {3: 0xA5A5, 4: 0xAAAA, 6: 0xCCCC}[kind]
    if binascii.crc_hqx(data[:10], 0) ^ 0xFFFF ^ mask != int.from_bytes(data[10:], "big"):
        return None
    result = {
        "frame_hex": data.hex(),
        "layout": "80 information bits, masked CRC-16",
        "slot_type": kind,
    }
    if kind == 6:
        fmt = data[0] & 15
        if fmt not in (2, 3):
            return None
        result.update(
            type="packet header",
            group=bool(data[0] & 128),
            response=bool(data[0] & 64),
            packet_format=fmt,
            sap=data[1] >> 4,
            destination=int.from_bytes(data[2:5], "big"),
            source=int.from_bytes(data[5:8], "big"),
            blocks=data[8] & 127,
        )
    elif data[0] & 64:
        return None
    else:
        op = data[0] & 63
        result.update(
            type="CSBK" if kind == 3 else "MBC header",
            opcode=op,
            feature_set=data[1],
            last=bool(data[0] & 128),
        )
        if kind == 3 and data[1] == 0 and op in (48, 49, 50, 53):
            result.update(
                channel=int.from_bytes(data[2:4], "big") >> 4,
                slot=1 + (data[3] >> 3 & 1),
                destination=int.from_bytes(data[4:7], "big"),
                source=int.from_bytes(data[7:10], "big"),
            )
    return result


def am_channel(x: np.ndarray, fs: int) -> np.ndarray:
    """Limit complex IQ before AM detection, so adjacent carriers cannot self-demodulate."""
    return signal.oaconvolve(x, signal.firwin(151, 5700, fs=fs).astype("f4"), "same")


def narrow(iq: np.ndarray, rate: int, mode: str) -> Iterator[tuple[float, str, dict]]:
    """Return only checked frames. Bound working memory on long recordings."""
    from airsweeper.detectors import telemetry

    if mode == "mpt":
        from airsweeper.listen_mpt import read

        yield from read(iq, rate, mode)
        return

    for start in range(0, len(iq), 4 * rate):
        before = min(start, rate // 2)
        x = iq[start - before : start + 6 * rate]
        if x.size < rate // 16:
            continue
        if mode == "telemetry-4fsk":
            track = telemetry._discriminator(x, rate, 4500)
            frames = sorted(
                hit
                for symbols, positions in telemetry._decisions(track, rate)
                for hit in telemetry._frames(symbols, positions)
            )
            last = -rate
            for sample, body in frames:
                if not before <= sample < before + 4 * rate or sample - last < rate * 0.001:
                    continue
                last = sample
                yield (
                    (sample + start - before) / rate,
                    "X.25 FCS",
                    {
                        "type": "HDLC",
                        "frame_hex": body.hex(),
                        "layout": "unstuffed octets, LSB first, flags and FCS removed",
                    },
                )


PACKET_MODES = tuple(PACKET_READERS)
_PARTIAL_PAGES = {"pocsag", "flex"}
_PARTIAL_PACKETS = {"acars", "ax25", "vdl2", "sensor-rtl433"}


def packets(
    iq,
    rate,
    mode,
    *,
    centre=None,
    band_width=None,
    owned=None,
    partials=False,
    eep_context=None,
    dpt=None,
    context=None,
):
    """Yield a checked event or an explicitly unverified measurement for harvest."""
    module = reader(mode)
    if rate <= 0 or iq.ndim != 1:
        raise ValueError("expected one channel at a positive sample rate")
    options = {}
    if context is not None and mode in CONTEXT_MODES:
        options["context"] = context
    if mode == "ble-adv" and centre is not None:
        options["centre_hz"] = centre
    if mode == "iridium":
        if centre is not None:
            options["centre"] = centre
        if band_width is not None:
            options["band_width"] = band_width
    if (mode == "lora" or PACKET_READERS.get(mode) == "listen_waveforms") and owned is not None:
        options["owned"] = owned
    if partials and mode in _PARTIAL_PACKETS:
        options["partials"] = True
    if mode == "enocean" and eep_context is not None:
        options["eep_context"] = eep_context
    if mode == "knx-rf" and dpt is not None:
        options["dpt"] = dpt
    if mode == "flex":
        options["retry_on_tool_failure"] = True
    read = module.read_with_partials if partials and mode in _PARTIAL_PAGES else module.read
    result = read(iq, rate, mode, **options)
    yield from _visible(mode, result[0] if mode in _PARTIAL_PAGES else result)


def packets_with_checks(
    iq,
    rate,
    mode,
    *,
    centre=None,
    band_width=None,
    owned=None,
    partials=False,
    eep_context=None,
    dpt=None,
    context=None,
):
    """Return visible rows and independent check totals, or None when unavailable."""
    module = reader(mode)
    if mode not in getattr(module, "COUNTED_MODES", ()):
        return packets(
            iq,
            rate,
            mode,
            centre=centre,
            band_width=band_width,
            partials=partials,
            eep_context=eep_context,
            dpt=dpt,
            context=context,
        ), None
    if rate <= 0 or iq.ndim != 1:
        raise ValueError("expected one channel at a positive sample rate")
    options = {"owned": owned} if mode in ("dsc-vhf", "dsc-mf", "ffsk-3b28") else {}
    if context is not None and mode in CONTEXT_MODES:
        options["context"] = context
    if mode == "iridium":
        if centre is not None:
            options["centre"] = centre
        if band_width is not None:
            options["band_width"] = band_width
    if partials and mode in _PARTIAL_PACKETS:
        options["partials"] = True
    if mode == "enocean" and eep_context is not None:
        options["eep_context"] = eep_context
    if mode == "knx-rf" and dpt is not None:
        options["dpt"] = dpt
    rows, counts = module.read_counted(iq, rate, mode, **options)
    return _visible(mode, rows), counts


_MEASURED_PACKETS = frozenset({"iridium", "inmarsat-c", "sat-telemetry"})


def _visible(mode, rows):
    for delay, check, item in rows:
        if (item.get("encrypted") or item.get("protected")) and not (
            item.get("header_only") and check
        ):
            item = clear_headers(item)
        if "partial_decode" in item:
            if check is not None:
                raise ValueError("partial packet cannot pass a check")
            yield delay, None, item
        elif check or (mode == "pocsag" and item.get("certainty") == "uncertain"):
            yield delay, check, item
        elif (
            check is None
            and item.get("certainty") == "measured"
            and (mode in MEASUREMENT_READERS or mode in _MEASURED_PACKETS)
        ):
            yield delay, None, item
