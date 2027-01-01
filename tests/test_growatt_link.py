"""Synthetic tests for the Growatt inverter radio link and 4,800-baud no-header Si443x."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli, listen_devices, listen_srd
from airsweeper.growatt_link import MASK, PRODUCT
from airsweeper.synth import srd
from airsweeper.synth.scene import write_scene

INVENTED_SERIALS = b"INVTEST001SHNTST0001"
INVENTED_HEADER = b"\x01\x02\x03\x04"
OTHER_HEADER = b"\x09\x08\x07\x06"
HZ = 434_216_000
RATE = 480_000


def _u32(value: int) -> tuple[int, int]:
    return (value >> 16) & 0xFFFF, value & 0xFFFF


def _telemetry_blocks() -> tuple[tuple[int, list[int]], ...]:
    """Invented Growatt SPA input register blocks (1000..1124, 1125..1249, 2000..2124)."""
    b0 = [0] * 125  # 1000..1124
    b1 = [0] * 125  # 1125..1249
    b2 = [0] * 125  # 2000..2124

    def put(reg: int, word: int) -> None:
        if 1000 <= reg <= 1124:
            b0[reg - 1000] = word & 0xFFFF
        elif 1125 <= reg <= 1249:
            b1[reg - 1125] = word & 0xFFFF
        elif 2000 <= reg <= 2124:
            b2[reg - 2000] = word & 0xFFFF
        else:
            raise ValueError(reg)

    def put32(reg: int, value: int) -> None:
        hi, lo = _u32(value)
        put(reg, hi)
        put(reg + 1, lo)

    # Proven registers with invented, physically consistent values.
    put32(1009, 15_600)  # 1560.0 W (52.00 V * 30.00 A)
    put(1013, 520)  # 52.0 V mirror
    put(1014, 65)  # 65 % SOC
    put32(1037, 15_000)  # 1500.0 W local load
    put(1040, 245)  # 24.5 C
    put32(1044, 12)  # 1.2 kWh import today
    put32(1046, 100_500)  # 10050.0 kWh import total (non-zero high word)
    put32(1048, 5)  # 0.5 kWh export today
    put32(1050, 20_000)  # 2000.0 kWh export total
    put32(1052, 34)  # 3.4 kWh discharge today
    put32(1054, 45_678)  # 4567.8 kWh discharge total
    put32(1056, 41)  # 4.1 kWh charge today
    put32(1058, 51_234)  # 5123.4 kWh charge total
    put32(1060, 68)  # 6.8 kWh local load today
    put32(1062, 145_000)  # 14500.0 kWh local load total
    put(1086, 65)  # BMS SOC mirror
    put(1087, 5200)  # 52.00 V BMS
    put(1088, (-3000) & 0xFFFF)  # -30.00 A BMS
    put(1089, 24)  # BMS temp floor mirror
    put(1091, 6500)  # 65.00 Ah remaining
    put(1092, 10000)  # 100.00 Ah full charge capacity
    put(1094, 12)  # 12 mV cell delta
    put(1095, 123)  # 123 cycles
    put(1096, 98)  # 98 % SOH
    put(1097, 5680)  # 56.80 V CV target
    put(1108, 3256)  # 3.256 V max cell
    put(1109, 3244)  # 3.244 V min cell
    put32(1124, 44)  # 4.4 kWh AC charge today (spans 1124..1125 across blocks!)
    put32(1126, 54_321)  # 5432.1 kWh AC charge total
    put32(1137, 75)  # 7.5 kWh system today
    put32(1139, 89_012)  # 8901.2 kWh system total
    put32(1141, 31)  # 3.1 kWh self-consumption today
    put32(1143, 40_123)  # 4012.3 kWh self-consumption total
    put(1200, 3256)
    put(1201, 3244)
    put(1206, 255)  # 25.5 C max cell temp
    put(1207, 235)  # 23.5 C min cell temp
    put32(2035, 14_800)  # 1480.0 W AC output
    put(2037, 5000)  # 50.00 Hz
    put(2038, 2350)  # 235.0 V
    put(2039, 65)  # 6.5 A
    put32(2053, 32)  # 3.2 kWh AC output today
    put32(2055, 43_210)  # 4321.0 kWh AC output total
    put32(2057, 1_000_000)  # 500000.0 s operating time
    put(2093, 340)  # 34.0 C inverter
    put(2094, 365)  # 36.5 C IPM
    put(2095, 350)  # 35.0 C boost
    put(2097, 521)  # DSP battery V mirror
    put(2098, 3800)  # 380.0 V +bus
    put(2099, 3800)  # 380.0 V -bus

    # Unverified / omitted registers populated with non-zero invented values.
    put(1000, 7)
    put32(1031, 2500)
    put(1090, 8000)
    put(1093, 1234)
    put32(2040, 14_200)
    put(2104, 100)
    for reg in range(1112, 1124):
        put(reg, 3250)
    return ((1000, b0), (1125, b1), (2000, b2))


def _masked_serial_hex(serials: bytes = INVENTED_SERIALS) -> str:
    return bytes(b ^ MASK[(6 + i) % len(MASK)] for i, b in enumerate(serials)).hex()


def _assert_no_serial_leak(blob: str, serials: bytes = INVENTED_SERIALS) -> None:
    lower = blob.lower()
    for needle in (
        serials.decode("ascii").lower(),
        serials[:10].decode("ascii").lower(),
        serials[10:].decode("ascii").lower(),
        serials.hex(),
        serials[:10].hex(),
        serials[10:].hex(),
        _masked_serial_hex(serials),
        _masked_serial_hex(serials)[:20],
        _masked_serial_hex(serials)[20:],
    ):
        assert needle not in lower, f"serial fragment leaked: {needle}"


def test_single_part_and_multipart_growatt_messages():
    # Single-part 32-byte message (no register table).
    short_msg = srd.growatt_message(b"\x20\x00\x01\x02", serials=INVENTED_SERIALS, sequence=42)
    assert len(short_msg) == 32
    short_iq = srd.growatt_wave(srd.growatt_parts(short_msg), header=INVENTED_HEADER)
    short_rows = list(listen_srd.read(short_iq, RATE, "si443x"))
    assert len(short_rows) == 1
    _, check, row = short_rows[0]
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert row["product"] == PRODUCT
    assert row["variant"] == "growatt"
    assert row["parts"] == 1
    assert row["sequence"] == 42
    assert row["payload_bytes"] == 32
    assert row["header_hex"] == INVENTED_HEADER.hex()
    assert "frame_hex" not in row and "body_hex" not in row and "measurements" not in row
    _assert_no_serial_leak(json.dumps(row))

    # Multi-part 801-byte telemetry message (4 parts: 250 + 250 + 250 + 51).
    payload = srd.growatt_register_payload(_telemetry_blocks())
    full_msg = srd.growatt_message(payload, serials=INVENTED_SERIALS, sequence=99)
    parts = srd.growatt_parts(full_msg)
    assert [len(p) for p in parts] == [250, 250, 250, 51]
    full_iq = srd.growatt_wave(parts, header=INVENTED_HEADER, gaps_s=(0.2, 0.2, 0.2))
    rows = list(listen_srd.read(full_iq, RATE, "si443x"))
    assert len(rows) == 1
    delay, check, row = rows[0]
    assert delay == pytest.approx(0.05, abs=0.01)
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert row["product"] == PRODUCT
    assert row["parts"] == 4
    assert row["sequence"] == 99
    assert row["payload_bytes"] == 801
    assert "frame_hex" not in row and "body_hex" not in row
    _assert_no_serial_leak(json.dumps(row))

    by_name = {m["name"]: (m["value"], m["unit"]) for m in row["measurements"]}
    assert by_name["battery_discharge_power"] == (1560.0, "W")
    assert by_name["battery_voltage"] == (52.0, "V")
    assert by_name["battery_current"] == (-30.0, "A")
    assert by_name["battery_soc"] == (65, "%")
    assert by_name["battery_temperature"] == (24.5, "°C")
    assert by_name["battery_remaining_capacity"] == (65.0, "Ah")
    assert by_name["battery_full_capacity"] == (100.0, "Ah")
    assert by_name["battery_cell_voltage_max"] == (3.256, "V")
    assert by_name["battery_cell_voltage_min"] == (3.244, "V")
    assert by_name["battery_cell_voltage_delta"] == (12, "mV")
    assert by_name["battery_cycle_count"] == (123, "cycles")
    assert by_name["battery_soh"] == (98, "%")
    assert by_name["battery_charge_voltage_target"] == (56.8, "V")
    assert by_name["battery_cell_temperature_max"] == (25.5, "°C")
    assert by_name["battery_cell_temperature_min"] == (23.5, "°C")
    assert by_name["local_load_power"] == (1500.0, "W")
    assert by_name["ac_output_power"] == (1480.0, "W")
    assert by_name["grid_frequency"] == (50.0, "Hz")
    assert by_name["ac_voltage"] == (235.0, "V")
    assert by_name["ac_current"] == (6.5, "A")
    assert by_name["grid_import_energy_total"] == (10050.0, "kWh")
    assert by_name["ac_charge_energy_today"] == (4.4, "kWh")
    assert by_name["ac_charge_energy_total"] == (5432.1, "kWh")
    assert by_name["system_energy_total"] == (8901.2, "kWh")
    assert by_name["operating_time_total"] == (500000.0, "s")
    assert by_name["inverter_temperature"] == (34.0, "°C")
    assert by_name["ipm_temperature"] == (36.5, "°C")
    assert by_name["boost_temperature"] == (35.0, "°C")
    assert by_name["dc_bus_voltage_positive"] == (380.0, "V")
    assert by_name["dc_bus_voltage_negative"] == (380.0, "V")
    assert len(by_name) == 44


@pytest.mark.parametrize(
    ("case", "expected_rows"),
    [
        ("missing", 3),
        ("repeated", 5),
        ("swapped", 4),
        ("bad_radio_crc", 3),
        ("bad_inner_crc", 4),
        ("different_header", 4),
        ("gap_too_large", 4),
    ],
)
def test_corrupt_or_incomplete_multipart_stays_unmatched_and_redacts_serials(case, expected_rows):
    payload = srd.growatt_register_payload(_telemetry_blocks())
    msg = srd.growatt_message(
        payload,
        serials=INVENTED_SERIALS,
        bad_inner_crc=(case == "bad_inner_crc"),
    )
    parts = srd.growatt_parts(msg)
    headers: bytes | list[bytes] = INVENTED_HEADER
    gaps: tuple[float, ...] = (0.15, 0.15, 0.15)
    bad_radio: tuple[int, ...] = ()

    if case == "missing":
        parts = [parts[0], parts[1], parts[3]]
    elif case == "repeated":
        parts = [parts[0], parts[1], parts[1], parts[2], parts[3]]
        gaps = (0.15, 0.15, 0.15, 0.15)
    elif case == "swapped":
        parts = [parts[0], parts[2], parts[1], parts[3]]
    elif case == "bad_radio_crc":
        bad_radio = (2,)
    elif case == "different_header":
        headers = [INVENTED_HEADER, OTHER_HEADER, INVENTED_HEADER, INVENTED_HEADER]
    elif case == "gap_too_large":
        gaps = (0.15, 1.8, 0.15)

    iq = srd.growatt_wave(parts, header=headers, gaps_s=gaps, bad_radio_parts=bad_radio)
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == expected_rows
    assert all(check == "CRC-16/BUYPASS" for _, check, _ in rows)
    assert all("product" not in data for _, _, data in rows)
    assert all(data["variant"] == "length" for _, _, data in rows)
    # Part 0 carries the masked serials and must never expose frame_hex or body_hex.
    assert "frame_hex" not in rows[0][2] and "body_hex" not in rows[0][2]
    assert rows[0][2]["body_length"] == 250
    # Continuation parts carry no serials and stay as normal packet-si443x rows.
    for _, _, data in rows[1:]:
        assert "frame_hex" in data and "body_hex" in data
    _assert_no_serial_leak(json.dumps([data for _, _, data in rows]))


def test_wrong_mask_and_part_count_bound():
    payload = srd.growatt_register_payload(_telemetry_blocks())
    msg = srd.growatt_message(payload, serials=INVENTED_SERIALS)
    wrong_parts = srd.growatt_parts(msg, mask=b"OTHERMASK!")
    iq = srd.growatt_wave(wrong_parts, header=INVENTED_HEADER)
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == 4
    assert all(check == "CRC-16/BUYPASS" and "product" not in data for _, check, data in rows)

    # Exceed MAX_PARTS (8) by splitting into 9 parts: must not join.
    nine_parts = srd.growatt_parts(msg, part_size=90)
    assert len(nine_parts) == 9
    iq_nine = srd.growatt_wave(nine_parts, header=INVENTED_HEADER, gaps_s=(0.08,) * 8)
    rows_nine = list(listen_srd.read(iq_nine, RATE, "si443x"))
    assert len(rows_nine) == 9
    assert all(check == "CRC-16/BUYPASS" and "product" not in data for _, check, data in rows_nine)
    assert "frame_hex" not in rows_nine[0][2] and "body_hex" not in rows_nine[0][2]
    _assert_no_serial_leak(json.dumps([data for _, _, data in rows_nine]))

    # Interleaved different radio header does not corrupt the valid Growatt link, and is never joined.
    short_msg = srd.growatt_message(b"\x20\x00\x01\x02", serials=INVENTED_SERIALS, sequence=11)
    two_parts = srd.growatt_parts(short_msg, part_size=16)
    other_body = bytes(range(20, 44))
    interleaved_iq = srd.growatt_wave(
        [two_parts[0], other_body, two_parts[1]],
        header=[INVENTED_HEADER, OTHER_HEADER, INVENTED_HEADER],
        gaps_s=(0.12, 0.12),
    )
    interleaved_rows = list(listen_srd.read(interleaved_iq, RATE, "si443x"))
    assert len(interleaved_rows) == 2
    assert interleaved_rows[0][2]["product"] == PRODUCT and interleaved_rows[0][2]["parts"] == 2
    assert "product" not in interleaved_rows[1][2]
    assert interleaved_rows[1][2]["header_hex"] == OTHER_HEADER.hex()
    assert interleaved_rows[1][2]["body_hex"] == other_body.hex()
    _assert_no_serial_leak(json.dumps([data for _, _, data in interleaved_rows]))

    # Truncated unmatched part 0 (only 16 bytes, containing the first serial) is also redacted.
    trunc_iq = srd.growatt_wave([two_parts[0]], header=INVENTED_HEADER)
    trunc_rows = list(listen_srd.read(trunc_iq, RATE, "si443x"))
    assert len(trunc_rows) == 1
    assert "frame_hex" not in trunc_rows[0][2] and "body_hex" not in trunc_rows[0][2]
    _assert_no_serial_leak(json.dumps(trunc_rows[0][2]))


def test_other_product_same_radio_framing_and_noise():
    rng = np.random.default_rng(19)
    # Another product with the exact same 9,600-baud 4-header Si443x framing stays untouched.
    other_iq = np.pad(srd.si443x(rng, baud=9600, length=True, payload=40), 12_000)
    rows = list(listen_srd.read(other_iq, RATE, "si443x"))
    assert len(rows) == 1
    _, check, data = rows[0]
    assert check == "CRC-16/BUYPASS"
    assert "product" not in data
    assert data["variant"] == "length"
    assert data["length"] == 40
    assert data["body_length"] == 40
    assert data["frame_hex"].endswith(data["body_hex"] + data["check_hex"])

    # Pure AWGN produces zero hits.
    noise = (rng.standard_normal(RATE) + 1j * rng.standard_normal(RATE)).astype(np.complex64)
    assert list(listen_srd.read(noise, RATE, "si443x")) == []


def test_4800_baud_no_header_variable_length():
    rng = np.random.default_rng(23)
    first = srd.si443x_no_header(rng, baud=4800, payload=12)
    second = srd.si443x_no_header(rng, baud=4800, payload=13)
    bad = srd.si443x_no_header(rng, baud=4800, payload=12, bad=True)
    gap = np.zeros(round(0.12 * RATE), np.complex64)
    iq = np.concatenate([gap, first, gap, second, gap, bad, gap])
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == 2
    assert [r[1] for r in rows] == ["CRC-16/BUYPASS", "CRC-16/BUYPASS"]
    assert [r[2]["variant"] for r in rows] == ["no-header", "no-header"]
    assert [r[2]["length"] for r in rows] == [12, 13]
    assert [r[2]["body_length"] for r in rows] == [12, 13]
    assert all("header_hex" not in r[2] and "product" not in r[2] for r in rows)
    assert all("measurements" not in r[2] for r in rows)
    for _, _, data in rows:
        assert data["frame_hex"].endswith(data["body_hex"] + data["check_hex"])


def test_harvest_and_listen_window_boundary(tmp_path):
    payload = srd.growatt_register_payload(_telemetry_blocks())
    full_msg = srd.growatt_message(payload, serials=INVENTED_SERIALS, sequence=7)
    parts = srd.growatt_parts(full_msg)

    # At 480 kS/s with 120 kHz width, harvest uses 240 kS/s and 4-second windows.
    # Start at t = 2.8 s with 0.55 s gaps so parts straddle the 4.0 s boundary
    # (~2.80 s, ~3.57 s, ~4.34 s, ~5.11 s).
    iq = srd.growatt_wave(
        parts,
        header=INVENTED_HEADER,
        gaps_s=(0.55, 0.55, 0.55),
        lead_s=2.8,
        tail_s=1.5,
    )
    rng = np.random.default_rng(31)
    iq = iq + np.complex64(0.002) * (
        rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)
    ).astype(np.complex64)
    write_scene(tmp_path, "crossing", iq, HZ, RATE)

    out_dir = tmp_path / "out"
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(out_dir),
                "--jobs",
                "1",
                "--retain",
                "--channel",
                f"{HZ}:120000:packet-si443x",
                str(tmp_path / "crossing.sigmf-meta"),
            ]
        )
        == 0
    )

    with closing(sqlite3.connect(out_dir / "harvest.db")) as db:
        rows = db.execute(
            "SELECT protocol, variant, check_kind, passed, raw, fields FROM messages"
        ).fetchall()
    # Emitted exactly once, with zero orphan trailing parts from the second window.
    assert len(rows) == 1
    protocol, variant, check_kind, passed, raw, fields_text = rows[0]
    assert (protocol, variant, check_kind, passed, raw) == (
        "si443x",
        "growatt",
        "CRC-16/BUYPASS and CRC-16/MODBUS",
        1,
        None,
    )
    stored = json.loads(fields_text)
    assert stored["decoded"]["product"] == PRODUCT
    assert stored["decoded"]["parts"] == 4
    assert stored["decoded"]["sequence"] == 7
    assert any(
        m["name"] == "battery_discharge_power" and m["value"] == 1560.0
        for m in stored["measurements"]
    )
    _assert_no_serial_leak(fields_text)

    # Also verify listen_devices.packets across its 8-second window boundary.
    long_iq = srd.growatt_wave(
        parts,
        header=INVENTED_HEADER,
        gaps_s=(0.55, 0.55, 0.55),
        lead_s=6.8,
        tail_s=1.5,
    )
    listen_rows = list(listen_devices.packets(long_iq, RATE, "si443x"))
    assert len(listen_rows) == 1
    delay, check, data, _, _ = listen_rows[0]
    assert delay == pytest.approx(6.8, abs=0.02)
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert data["product"] == PRODUCT and data["parts"] == 4
    _assert_no_serial_leak(json.dumps(data))


def _five_part_parts(sequence: int) -> list[bytes]:
    msg = srd.growatt_message(b"\x20" + bytes(1221), serials=INVENTED_SERIALS, sequence=sequence)
    parts = srd.growatt_parts(msg, part_size=250)
    assert [len(p) for p in parts] == [250, 250, 250, 250, 250]
    return parts


def test_harvest_span_limit_at_window_edge(tmp_path):
    # Five 250-byte parts at 9,600 baud (0.2175 s airtime, 0.2208 s burst).
    # Gap 1.20 s -> total start-to-end ~5.90 s <= 6.0 s; starts late at 3.92 s (4 s window).
    fits_parts = _five_part_parts(sequence=21)
    fits_iq = srd.growatt_wave(
        fits_parts, header=INVENTED_HEADER, gaps_s=(1.20,) * 4, lead_s=3.92, tail_s=1.0
    )
    rng = np.random.default_rng(41)
    fits_iq = fits_iq + np.complex64(0.002) * (
        rng.standard_normal(fits_iq.size) + 1j * rng.standard_normal(fits_iq.size)
    ).astype(np.complex64)
    write_scene(tmp_path, "fits", fits_iq, HZ, RATE)

    fits_out = tmp_path / "fits_out"
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(fits_out),
                "--jobs",
                "1",
                "--retain",
                "--channel",
                f"{HZ}:120000:packet-si443x",
                str(tmp_path / "fits.sigmf-meta"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(fits_out / "harvest.db")) as db:
        rows = db.execute("SELECT variant, check_kind, raw, fields FROM messages").fetchall()
    assert len(rows) == 1
    variant, check_kind, raw, fields_text = rows[0]
    assert (variant, check_kind, raw) == ("growatt", "CRC-16/BUYPASS and CRC-16/MODBUS", None)
    stored = json.loads(fields_text)
    assert stored["decoded"]["product"] == PRODUCT and stored["decoded"]["parts"] == 5
    _assert_no_serial_leak(fields_text)

    # Gap 1.26 s -> onset span ~5.92 s <= 6.0 s, but total start-to-end ~6.14 s > 6.0 s.
    # Never accepted as Growatt (whether starting early or late in a window), and no part is lost.
    long_parts = _five_part_parts(sequence=22)
    for stem, lead_s in (("too_long_early", 0.5), ("too_long_late", 3.92)):
        iq = srd.growatt_wave(
            long_parts, header=INVENTED_HEADER, gaps_s=(1.26,) * 4, lead_s=lead_s, tail_s=1.0
        )
        iq = iq + np.complex64(0.002) * (
            rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)
        ).astype(np.complex64)
        write_scene(tmp_path, stem, iq, HZ, RATE)
        out_dir = tmp_path / f"{stem}_out"
        assert (
            cli.main(
                [
                    "harvest",
                    "--data",
                    str(out_dir),
                    "--jobs",
                    "1",
                    "--retain",
                    "--channel",
                    f"{HZ}:120000:packet-si443x",
                    str(tmp_path / f"{stem}.sigmf-meta"),
                ]
            )
            == 0
        )
        with closing(sqlite3.connect(out_dir / "harvest.db")) as db:
            rows = db.execute("SELECT variant, check_kind, fields FROM messages").fetchall()
        assert len(rows) == 5, stem
        assert all(var == "length" and chk == "CRC-16/BUYPASS" for var, chk, _ in rows), stem
        assert all("product" not in json.loads(f)["decoded"] for _, _, f in rows), stem
        for _, _, f in rows:
            _assert_no_serial_leak(f)


def test_listen_span_limit_at_window_edge():
    # listen_devices._windows uses an 8 s step and 6 s lookahead (cutoff at 14.0 s).
    # Gap 1.20 s -> total ~5.90 s <= 6.0 s; starting late at 7.92 s finishes around 13.82 s.
    fits_parts = _five_part_parts(sequence=31)
    fits_iq = srd.growatt_wave(
        fits_parts, header=INVENTED_HEADER, gaps_s=(1.20,) * 4, lead_s=7.92, tail_s=1.0
    )
    fits_rows = list(listen_devices.packets(fits_iq, RATE, "si443x"))
    assert len(fits_rows) == 1
    delay, check, data, _, _ = fits_rows[0]
    assert delay == pytest.approx(7.92, abs=0.02)
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert data["product"] == PRODUCT and data["parts"] == 5
    _assert_no_serial_leak(json.dumps(data))

    # Gap 1.26 s -> onset span ~5.92 s <= 6.0 s, but total ~6.14 s > 6.0 s.
    long_parts = _five_part_parts(sequence=32)
    for label, lead_s in (("early", 0.5), ("late", 7.92)):
        iq = srd.growatt_wave(
            long_parts, header=INVENTED_HEADER, gaps_s=(1.26,) * 4, lead_s=lead_s, tail_s=1.0
        )
        rows = list(listen_devices.packets(iq, RATE, "si443x"))
        assert len(rows) == 5, label
        assert all(chk == "CRC-16/BUYPASS" and "product" not in d for _, chk, d, _, _ in rows), (
            label
        )
        _assert_no_serial_leak(json.dumps([d for _, _, d, _, _ in rows]))


def test_growatt_standard_pv_and_min_mod_blocks_with_function_04_and_payload_hex():
    pv = [0] * 125

    def put32(block, reg, value):
        block[reg] = (value >> 16) & 0xFFFF
        block[reg + 1] = value & 0xFFFF

    put32(pv, 1, 35000)  # 3500.0 W total PV
    pv[3:5] = [2300, 150]  # 230.0 V, 15.0 A
    put32(pv, 5, 34500)  # 3450.0 W
    put32(pv, 35, 34000)  # 3400.0 W
    pv[37:40] = [5000, 2300, 150]
    put32(pv, 53, 12)
    put32(pv, 55, 12345)
    put32(pv, 57, 1_000_000)
    pv[93] = 340
    pv[98:100] = [3800, 3800]

    min_mod = [0] * 125
    put32(min_mod, 1, 35000)
    min_mod[3:5] = [2300, 150]
    put32(min_mod, 5, 34500)
    put32(min_mod, 19, 33000)
    put32(min_mod, 21, -500)
    put32(min_mod, 23, 32000)
    min_mod[25:28] = [5000, 2300, 150]
    put32(min_mod, 47, 1_000_000)
    put32(min_mod, 49, 12)
    put32(min_mod, 51, 12345)
    put32(min_mod, 53, 12345)
    put32(min_mod, 83, 12)
    min_mod[93] = 340
    min_mod[98:100] = [3800, 3800]

    payload = srd.growatt_register_payload(((0, pv), (3000, min_mod)), function=0x04)
    message = srd.growatt_message(payload, serials=INVENTED_SERIALS, sequence=17)
    parts = srd.growatt_parts(message)
    iq = srd.growatt_wave(parts, header=INVENTED_HEADER, gaps_s=(0.2,) * (len(parts) - 1))
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == 1
    _, check, row = rows[0]
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert row["payload_hex"] == payload.hex()
    assert payload[0] == 0x04
    _assert_no_serial_leak(json.dumps(row))

    by_name = {m["name"]: (m["value"], m["unit"]) for m in row["measurements"]}
    assert by_name["total_pv_power"] == (3500.0, "W")
    assert by_name["pv1_voltage"] == (230.0, "V")
    assert by_name["pv1_current"] == (15.0, "A")
    assert by_name["pv1_power"] == (3450.0, "W")
    assert by_name["ac_output_power"] == (3400.0, "W")
    assert by_name["grid_frequency"] == (50.0, "Hz")
    assert by_name["ac_voltage"] == (230.0, "V")
    assert by_name["ac_current"] == (15.0, "A")
    assert by_name["ac_output_energy_today"] == (1.2, "kWh")
    assert by_name["ac_output_energy_total"] == (1234.5, "kWh")
    assert by_name["operating_time_total"] == (500000.0, "s")
    assert by_name["pv_energy_total"] == (1234.5, "kWh")
    assert by_name["pv_energy_today"] == (1.2, "kWh")
    assert by_name["inverter_temperature"] == (34.0, "°C")
    assert by_name["dc_bus_voltage_positive"] == (380.0, "V")
    assert by_name["system_output_power"] == (3300.0, "W")
    assert by_name["reactive_power"] == (-50.0, "var")


def test_growatt_function_03_holding_registers_stay_raw_without_input_readings():
    # Holding registers 3 and 4 are active/reactive power percentage settings,
    # not PV voltage/current input registers. The raw payload stays visible.
    payload = srd.growatt_register_payload(
        ((3, [100, 100]), (35, [34000, 5000, 2300, 150])), function=0x03
    )
    message = srd.growatt_message(payload, serials=INVENTED_SERIALS, sequence=18)
    parts = srd.growatt_parts(message)
    iq = srd.growatt_wave(parts, header=INVENTED_HEADER, gaps_s=(0.2,) * (len(parts) - 1))
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == 1
    _, check, row = rows[0]
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    assert row["payload_hex"] == payload.hex()
    assert row["payload_bytes"] == len(message)
    assert "measurements" not in row
    _assert_no_serial_leak(json.dumps(row))


def test_growatt_function_04_still_decodes_input_registers():
    payload = srd.growatt_register_payload(((3, [2300, 150]),), function=0x04)
    message = srd.growatt_message(payload, serials=INVENTED_SERIALS, sequence=19)
    parts = srd.growatt_parts(message)
    iq = srd.growatt_wave(parts, header=INVENTED_HEADER, gaps_s=(0.2,) * (len(parts) - 1))
    rows = list(listen_srd.read(iq, RATE, "si443x"))
    assert len(rows) == 1
    _, check, row = rows[0]
    assert check == "CRC-16/BUYPASS and CRC-16/MODBUS"
    by_name = {m["name"]: (m["value"], m["unit"]) for m in row["measurements"]}
    assert by_name == {"pv1_voltage": (230.0, "V"), "pv1_current": (15.0, "A")}
