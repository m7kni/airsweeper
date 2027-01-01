"""Invented single-channel IQ for the public payload reader entry points."""

from importlib import import_module
from uuid import UUID

import numpy as np
import pytest

from airsweeper.synth.base import gfsk


def _remainder(value, divisor):
    """Polynomial long division, independent of serial CRC/checker loops."""
    while value.bit_length() >= divisor.bit_length():
        value ^= divisor << (value.bit_length() - divisor.bit_length())
    return value


def _bits(value, width):
    return [int(bit) for bit in f"{value:0{width}b}"]


def _ble_frame(channel, ad, *, corrupt=False, kind=2):
    address = bytes(range(18, 24))
    pdu = bytes([kind | 0x40, len(address + ad)]) + address + ad
    data = np.unpackbits(np.frombuffer(pdu, np.uint8), bitorder="little").tolist()
    stream = int("".join(map(str, data)), 2)
    check = _remainder((stream << 24) ^ (0x555555 << len(data)), 0x100065B)
    crc = _bits(check, 24)
    checked = data + crc
    if corrupt:
        checked[-5] ^= 1
    register = [1, *_bits(channel, 6)]
    for k in range(len(checked)):
        out = register.pop()
        checked[k] ^= out
        register.insert(0, out)
        register[4] ^= out
    prefix = np.unpackbits(np.array([0xAA, 0xD6, 0xBE, 0x89, 0x8E], np.uint8), bitorder="little")
    iq = gfsk(np.array([*prefix, *checked], np.uint8), 4, 4_000_000, 250_000, 0.5)
    return np.pad(iq, (173, 4096)), pdu + np.packbits(crc, bitorder="little").tobytes()


@pytest.mark.parametrize(
    ("channel", "centre"), [(37, 2_402_000_000), (38, 2_426_000_000), (39, 2_480_000_000)]
)
def test_ble_public_advertisement(channel, centre):
    read = import_module("airsweeper.listen_ble").read
    vendor = b"\xff\xff"
    service128 = UUID(int=0x1020304050604070809000A0B0C0D0E0)
    ad = b"\x03\xff" + vendor + b"\x11\x07" + service128.bytes[::-1] + b"\x03\x09QA\x02\x0a\xfc"
    iq, _ = _ble_frame(channel, ad)
    [(delay, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=centre)
    assert delay == pytest.approx(173 / 4_000_000, abs=1e-6)
    assert check == "BLE CRC-24"
    assert row == {
        "certainty": "measured",
        "pdu_type": "ADV_NONCONN_IND",
        "channel": channel,
        "manufacturer_id": 0xFFFF,
        "tx_power_dbm": -4,
    }


def test_ble_omits_opaque_data_and_rejects_nonpublic_or_corrupt_frames():
    read = import_module("airsweeper.listen_ble").read

    def receive(*args, **kw):
        return list(
            read(_ble_frame(38, *args, **kw)[0], 4_000_000, "ble-adv", centre_hz=2_426_000_000)
        )

    [(_, _, row)] = receive(b"\x05\xff\xff\xff\x2a\x4a\x03\x03\x34\x12")
    assert row["manufacturer_id"] == 0xFFFF and "frame_hex" not in row
    assert row["service_uuids"] == ["1234"]
    assert not receive(b"\x03\x31\x00\x01")  # Encrypted Advertising Data
    assert not receive(b"\x06\x09QA")  # AD element extends past PDU
    assert not receive(b"", kind=5)  # connection request, not an advertisement
    assert not receive(b"", corrupt=True)
    assert not list(read(_ble_frame(38, b"")[0], 4_000_000, "ble-adv", centre_hz=2_402_000_000))
    iq = _ble_frame(38, b"")[0][: 173 + 4 * 83]
    assert not list(read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000))


# IEEE 802.15.4-2006 table 24, in c0-first order (each row is a PHY symbol).
_CHIPS = (
    0xD9C3522E,
    0xED9C3522,
    0x2ED9C352,
    0x22ED9C35,
    0x522ED9C3,
    0x3522ED9C,
    0xC3522ED9,
    0x9C3522ED,
    0x8C96077B,
    0xB8C96077,
    0x7B8C9607,
    0x77B8C960,
    0x077B8C96,
    0x6077B8C9,
    0x96077B8C,
    0xC96077B8,
)


def _wp_frame(control, fields, *, corrupt=False):
    mac = control.to_bytes(2, "little") + fields
    data = np.unpackbits(np.frombuffer(mac, np.uint8), bitorder="little")
    crc = _remainder(int("".join(map(str, data)), 2) << 16, 0x11021)
    frame = mac + np.packbits(_bits(crc, 16), bitorder="little").tobytes()
    octets = bytes([len(frame)]) + frame
    if corrupt:
        octets = octets[:-1] + bytes([octets[-1] ^ 1])
    nibbles = [0] * 8 + [7, 10] + [n for b in octets for n in (b & 15, b >> 4)]
    chips = np.array([b for s in nibbles for b in _bits(_CHIPS[s], 32)])
    pulses = np.zeros(len(chips) * 2, dtype=np.complex64)
    pulses[::4] = 2 * chips[::2] - 1
    pulses[2::4] = 1j * (2 * chips[1::2] - 1)
    iq = np.pad(np.convolve(pulses, np.sin(np.pi * np.arange(4) / 4)), (211, 1024))
    return iq * np.exp(2j * np.pi * 55_000 / 4_000_000 * np.arange(iq.size)), frame


@pytest.mark.parametrize("mode", [2, 3])
def test_802154_public_beacon(mode):
    read = import_module("airsweeper.listen_802154").read
    # Classic beacon with source PAN/address, no GTS, pending addresses or opaque payload.
    addr = bytes(range(18, 20 if mode == 2 else 26))
    control = (mode << 14) | 0x1000
    iq, _ = _wp_frame(control, b"\x2a\xcd\xab" + addr + b"\xff\x4f\x00\x00")
    [(delay, check, row)] = read(iq, 4_000_000, "ieee802154")
    assert delay == pytest.approx(211 / 4_000_000, abs=1e-6)
    assert check == "IEEE 802.15.4 FCS"
    assert row == {
        "certainty": "measured",
        "mac": {
            "frame_control": control,
            "frame_type": "beacon",
            "sequence": 42,
            "source_pan": "abcd",
        },
    }


def test_802154_rejects_security_private_and_bad_fcs():
    read = import_module("airsweeper.listen_802154").read
    fields = b"\x2a\xcd\xab\x12\x13\xff\x4f\x00\x00"
    for control, body, damaged in (
        (0x9000, fields, True),
        (0x9008, fields, False),
        (0x9001, fields, False),
        (0x9000, fields + b"\x01", False),
        (0x9000, fields[:-1], False),
        (0x9000, fields[:-1] + b"\x01", False),
    ):
        iq, _ = _wp_frame(control, body, corrupt=damaged)
        assert not list(read(iq, 4_000_000, "ieee802154"))
    iq, _ = _wp_frame(0x9000, fields)
    assert not list(read(iq[:-1300], 4_000_000, "ieee802154"))


def _dect_burst(header, tail, *, corrupt=False, extended=False):
    body = header << 40 | tail
    check = _remainder(body << 16, 0x10589) ^ 1
    bits = _bits(0xAAAAE98A, 32) + _bits(body, 48) + _bits(check ^ corrupt, 16)
    if extended:
        bits.extend([0, 1] * 160)
    return gfsk(np.array(bits, np.uint8), 4, 4_608_000, 288_000, 0.5)


def _dect_train(headers, *, corrupt=False, extended=False):
    samples = np.zeros(4_608_000 // 25, np.complex64)
    for i, (header, tail) in enumerate(headers):
        wave = _dect_burst(header, tail, corrupt=corrupt, extended=extended)
        start = 201 + i * 46_080
        samples[start : start + wave.size] = wave
    return samples


def test_dect_fixed_part_a_field_only():
    read = import_module("airsweeper.listen_dect").read
    emc, fpn, rpn = 0xFEDC, 0x1FFAA, 3
    pari = emc << 17 | fpn
    rfpi = 1 << 39 | pari << 3 | rpn
    headers = [(0x6E, rfpi), (0x8E, 3 << 36 | 1 << 30 | 0x1234), (0x8E, 0x6F0F345678)]
    rows = list(read(_dect_train(headers), 4_608_000, "dect"))
    assert len(rows) == 3 and all(check == "DECT A-field R-CRC" for _, check, _ in rows)
    identity, capabilities, timing = (row for _, _, row in rows)
    assert identity == {"certainty": "measured", "ari_class": "A", "emc": emc}
    assert capabilities == {
        "certainty": "measured",
        "physical_mac_capabilities": 1 << 14,
        "higher_layer_capabilities": 0x1234,
    }
    assert timing == {"certainty": "measured", "multiframe_number": 0x345678}


def test_dect_rejects_nonbroadcast_and_bad_crc():
    read = import_module("airsweeper.listen_dect").read
    headers = [(0x6E, 0xAB00000003)] * 3
    for iq in (
        _dect_train(headers, corrupt=True),
        _dect_train(headers, extended=True),
        _dect_train([(0xEE, 0xAB00000003)] * 3),
        _dect_train([(0x60, 0xAB00000003)] * 3),
        _dect_train(headers[:2]),
    ):
        assert not list(read(iq, 4_608_000, "dect"))


@pytest.mark.parametrize("first_frame", [0, 8])
def test_dect_keeps_interleaved_short_slots(first_frame):
    read = import_module("airsweeper.listen_dect").read
    rate, frame = 4_608_000, 46_080
    # Two valid three-frame runs in different slots. The second placement
    # crosses the 100 ms scan seam with its last frame on the far side.
    start = first_frame * frame
    expected = [
        (start + n * frame + slot + drift * n, value + n)
        for n in range(3)
        for slot, drift, value in [(203, 2, 1000), (2 * 1920 + 209, -2, 2000)]
    ]
    rng = np.random.default_rng(11)
    noise = rng.normal(size=(2, (first_frame + 4) * frame))
    iq = (0.015 * (noise[0] + 1j * noise[1])).astype(np.complex64)
    # Checked packets without a third consecutive frame must not borrow the
    # timing proof from either of the established slots.
    unproved = [(start + n * frame + 6 * 1920 + 211, 9000 + n) for n in (0, 1)]
    for at, value in expected + unproved:
        wave = _dect_burst(0x8E, 0x6F0F000000 | value)
        iq[at : at + len(wave)] += wave
    rows = list(read(iq, rate, "dect"))
    assert [row for _, _, row in rows] == [
        {"certainty": "measured", "multiframe_number": value} for _, value in expected
    ], "Interleaved DECT slots must each be reported once in sample order"
    assert all(check == "DECT A-field R-CRC" for _, check, _ in rows)
    assert [delay * rate for delay, _, _ in rows] == pytest.approx(
        [at for at, _ in expected], abs=4
    )


def _ermes_batch(errors=0, *, country=99):
    # ETS 300 133-4 clauses 5.2 and 5.3, with a public zone/date SSI word.
    sync = "001000100010001000100010001000100010100010000010100000101010"
    si = (
        (country << 29) | (7 << 26) | (62 << 20) | (1 << 19) | (18 << 13) | (59 << 7) | (4 << 4) | 8
    )
    out = [int(b) for b in sync]
    for i, word in enumerate((si >> 18, si & 0x3FFFF, 3 << 11 | 20 << 6 | 29 << 1)):
        value = (word << 12) | _remainder(word << 12, 0x1ACD)
        if i == 0:
            value ^= (1 << errors) - 1
        out.extend(_bits(value, 30))
    out.extend([0, 1, 1, 0] * 22)  # no readable addressing or text
    pairs = np.array(out).reshape(-1, 2) @ np.array([2, 1])
    hz = np.repeat(np.array([-4687.5, -1562.5, 4687.5, 1562.5])[pairs], 16)
    hz = np.r_[np.zeros(320), hz, np.zeros(320)]
    return np.exp(2j * np.pi / 50_000 * np.cumsum(hz + 300)).astype(np.complex64)


@pytest.mark.parametrize("errors", [0, 2])
def test_ermes_checked_public_system_words(errors):
    read = import_module("airsweeper.listen_ermes").read
    [(delay, check, row)] = read(_ermes_batch(errors), 50_000, "ermes")
    assert delay == pytest.approx(320 / 50_000, abs=0.0002)
    assert check == "ERMES BCH(30,18)"
    assert row == {
        "certainty": "measured",
        "country_code": 99,
        "operator_code": 7,
        "paging_area": 62,
        "external_traffic": True,
        "border_area": False,
        "frequency_subset": 18,
        "cycle": 59,
        "subsequence": 4,
        "batch": 8,
        "zone": 3,
        "corrected_bits": errors,
    }


def test_ermes_rejects_uncorrectable_invalid_or_short_system_words():
    read = import_module("airsweeper.listen_ermes").read
    for iq in (_ermes_batch(3), _ermes_batch(country=127), _ermes_batch()[:1280]):
        assert not list(read(iq, 50_000, "ermes"))


def clear_broadcast_iq(mode):
    """An invented broadcast with expected count and the receiver tuning."""
    if mode == "ble-adv":
        iq, _ = _ble_frame(38, b"\x05\xff\xff\xff\x2a\x4a\x03\x09QA")
        return iq, 4_000_000, 2_426_000_000, 1_000_000, 1
    if mode == "ieee802154":
        iq, _ = _wp_frame(0x9000, b"\x2a\xcd\xab\x12\x13\xff\x4f\x00\x00")
        return iq, 4_000_000, 2_405_000_000, 2_000_000, 1
    if mode == "dect":
        iq = _dect_train([(0x6E, 0x8FDDB0308A), (0x8E, 0x3040001234), (0x8E, 0x6F0F345678)])
        return iq, 4_608_000, 1_897_344_000, 1_728_000, 3
    if mode == "ermes":
        return _ermes_batch(1), 50_000, 169_412_500, 13_000, 1
    raise ValueError("no clear broadcast fixture for this mode")


@pytest.mark.parametrize(
    ("family", "mode", "rate", "context"),
    [
        ("ble", "ble-adv", 4_000_000, {"centre_hz": 2_402_000_000}),
        ("802154", "ieee802154", 4_000_000, {}),
        ("dect", "dect", 4_608_000, {}),
        ("ermes", "ermes", 50_000, {}),
    ],
)
def test_noise_yields_no_records(family, mode, rate, context):
    read = import_module(f"airsweeper.listen_{family}").read
    for seed in range(6):
        rng = np.random.default_rng(seed)
        iq = (rng.normal(size=(2, rate // 10)) * [1 if seed % 2 else 0.5]).astype(np.float32)
        assert not list(read(iq[0] + 1j * iq[1], rate, mode, **context))
