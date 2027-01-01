"""DMR blocks whose check also covers an access word. Every message and identity is invented.

The check values are fixed here, so an encoder that shares a mistake with the reader cannot hide it.
"""

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.synth import fourfsk

MARKED = (1, 0, 0)
GROUP, RADIO = fourfsk.TALKGROUP, fourfsk.SOURCE
ALOHA = "99100c07165555000000c30b"
# The same messages with a check under the invented word 0123456789abcd.
OTHER_WORD = {
    3: "99100c07165555000000d340",
    0: "2110070102030474cbb17773",
    6: "434074cbb112d6878358b34d",
    1: "00104074cbb112d68777c231",
    2: "00000074cbb112d6876a5550",
}


def _burst(kind, block, reserved=MARKED):
    bits = np.unpackbits(np.frombuffer(bytes.fromhex(block), np.uint8))
    return fourfsk.dmr_data(kind, bits, fourfsk.BS_DATA, reserved)


def _read(*bursts):
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    rng = np.random.default_rng(3)
    slots = [idle, *bursts, idle]
    iq = fourfsk.dmr_iq(fourfsk.dmr_downlink(rng, slots, [idle] * len(slots)))
    rows, counts = listen_dmr.read(iq, 48000)
    return [fields for _, _, fields in rows], counts


@pytest.mark.parametrize(
    ("kind", "block", "expected"),
    [
        (
            3,
            "99000c07165555000000c751",
            {"type": "CSBK", "variant": "Tier III", "opcode": 25, "system": 0x5555},
        ),
        (
            3,
            ALOHA,
            {"type": "CSBK", "variant": "Capacity Max", "opcode": 25, "backoff": 6},
        ),
        (
            3,
            "b100123874cbb112d6873b48",
            {"opcode": 49, "channel": 0x123, "destination": GROUP, "source": RADIO},
        ),
        (
            0,
            "2110070102030474cbb1f46b",
            {"type": "privacy header", "protected": True, "destination": GROUP},
        ),
        (
            6,
            "024074cbb112d6878300a57f",
            {"type": "packet header", "destination": GROUP, "source": RADIO, "blocks": 3},
        ),
        (
            6,
            "434074cbb112d6878358c335",
            {"type": "packet header", "response": True, "source": RADIO, "sequence": 5},
        ),
    ],
)
def test_a_restricted_block_is_checked_and_named(kind, block, expected):
    [fields], counts = _read(_burst(kind, block))
    assert counts == (1, 0)
    assert {name: fields.get(name) for name in expected} == expected
    assert (fields["crc"], fields["access_restricted"]) == ("pass", True)
    assert "restricted access" in fields["integrity"]
    # Restricted access is not encryption: only the privacy header says that something is hidden.
    assert ("frame_hex" in fields) == (kind != 0)


@pytest.mark.parametrize(
    ("kind", "block", "expected"),
    [
        (
            1,
            "00104074cbb112d68775a5ba",
            {"type": "voice link header", "group": True, "protected": True},
        ),
        (
            1,
            "03000074cbb112d687caf176",
            {"type": "voice link header", "group": False, "protected": False},
        ),
        (
            1,
            "03100074cbb112d6874143f1",
            {"type": "voice link header", "group": False, "protected": False},
        ),
        (
            2,
            "00000074cbb112d68771c6e5",
            {"type": "voice link terminator", "group": True, "protected": False},
        ),
    ],
)
def test_a_restricted_voice_header_names_its_radios_and_its_encryption(kind, block, expected):
    [fields], _ = _read(_burst(kind, block))
    assert {name: fields.get(name) for name in expected} == expected
    assert (fields["destination"], fields["source"]) == (GROUP, RADIO)
    assert fields["access_restricted"] is True
    assert ("frame_hex" in fields) == (not expected["protected"])


@pytest.mark.parametrize("kind", OTHER_WORD)
def test_a_check_under_another_word_is_unpacked_only_for_lc_and_csbk(kind):
    fields, counts = _read(_burst(kind, OTHER_WORD[kind]))
    if kind in (1, 2, 3):
        assert fields
        assert all(row["access_restricted"] is True and "access_label" not in row for row in fields)
        assert counts == ((1, 0) if kind == 3 else (0, 0))
    else:
        assert not fields
        assert counts == (0, int(kind not in (1, 2)))


@pytest.mark.parametrize("reserved", [(0, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (1, 1, 1)])
def test_a_block_without_the_mark_is_not_tried(reserved):
    voice = "00000074cbb112d68771c6e5"
    assert _read(_burst(3, ALOHA, reserved), _burst(2, voice, reserved)) == ([], (0, 1))


@pytest.mark.parametrize("reserved", [(0, 0, 0), MARKED])
def test_a_standard_block_is_read_as_before(reserved):
    message = fourfsk.csbk(61, fourfsk.bits_of(0x123456789A, 64))
    header = fourfsk.dmr_header(fourfsk.LC_HEADER, fourfsk.BS_DATA)
    [control, voice], counts = _read(
        fourfsk.dmr_data(3, message, fourfsk.BS_DATA, reserved), header
    )
    assert counts == (1, 0)
    assert (control["opcode"], control["crc"]) == (61, "pass")
    assert control["integrity"] == "DMR slot Golay and CRC-16"
    assert (voice["destination"], voice["source"]) == (GROUP, RADIO)
    assert not {"access_restricted"} & (control.keys() | voice.keys())


@pytest.mark.parametrize("bit", [0, 17, 40, 79, 80, 95])
def test_a_changed_on_air_bit_fails_the_restricted_check(bit):
    control = _burst(3, OTHER_WORD[3])
    voice = _burst(2, OTHER_WORD[2])
    control[bit % 98] ^= 1
    voice[bit % 98] ^= 1
    assert _read(control, voice) == ([], (0, 1))


def test_a_multi_block_header_is_not_tried():
    # The check is right for this form, but no source confirms that such headers use it.
    assert _read(_burst(4, "3100123874cbb112d6874f2f")) == ([], (0, 1))


def _damaged(block, cells):
    """Wrong bits on the air, by row and column of the product code."""
    burst = _burst(3, block)
    for row, column in cells:
        at = (row * 15 + column + 1) * 181 % 196
        burst[at + 68 * (at >= 98)] ^= 1
    return burst


@pytest.mark.parametrize(
    "cells",
    [
        [(0, 0)],  # the mark itself: only the corrected read has it
        [(4, 3)],  # one message bit: only the corrected read passes
        # Too much damage in the parity rows to correct: only the direct read passes.
        [(row, column) for row in range(9, 13) for column in (1, 4, 6, 9, 12)],
    ],
    ids=["mark", "message", "parity"],
)
def test_either_read_of_a_damaged_block_can_pass(cells):
    [fields], counts = _read(_damaged(ALOHA, cells))
    assert counts == (1, 0)
    assert (fields["frame_hex"], fields["access_restricted"]) == (ALOHA, True)


def test_the_standard_check_of_both_reads_comes_first():
    # Two wrong bits turn this standard block into one that passes the restricted check as received.
    # The corrected read passes the standard check, so it wins.
    sent = "bd00800200040c12d687b375"
    [fields], counts = _read(_damaged(sent, [(2, 9), (4, 5)]))
    assert counts == (1, 0)
    assert fields["frame_hex"] == sent
    assert "access_restricted" not in fields


def _standard_voice_header(opcode, feature_set, options, kind=fourfsk.LC_HEADER):
    mask = 0x96 if kind == fourfsk.LC_HEADER else 0x99
    control = [opcode, feature_set, options, *GROUP.to_bytes(3), *RADIO.to_bytes(3)]
    words = fourfsk.reed_solomon(control, 3, 8, 0x11D)
    words[9:] = [value ^ mask for value in words[9:]]
    bits = np.concatenate([fourfsk.bits_of(word, 8) for word in words])
    return fourfsk.dmr_data(kind, bits, fourfsk.BS_DATA)


@pytest.mark.parametrize(
    ("burst", "expected", "restricted"),
    [
        (
            _standard_voice_header(0, 0, 0x00),
            {"type": "voice link header", "group": True, "protected": False},
            False,
        ),
        (
            _standard_voice_header(0, 16, 0x40),
            {"type": "voice link header", "group": True, "protected": True},
            False,
        ),
        (
            _standard_voice_header(3, 16, 0x00),
            {"type": "voice link header", "group": False, "protected": False},
            False,
        ),
        (
            _burst(1, "00104074cbb112d68775a5ba"),
            {"type": "voice link header", "group": True, "protected": True},
            True,
        ),
        (
            _burst(1, "03100074cbb112d6874143f1"),
            {"type": "voice link header", "group": False, "protected": False},
            True,
        ),
    ],
    ids=[
        "standard-fid0",
        "standard-fid16-group-private",
        "standard-fid16-unit-clear",
        "restricted-fid16-group-private",
        "restricted-fid16-unit-clear",
    ],
)
def test_voice_header_with_repaired_slot_code_is_kept(burst, expected, restricted):
    damaged = burst.copy()
    damaged[99] ^= 1  # one wrong bit in the Golay(20,8) slot code
    [fields], _ = _read(damaged)
    assert fields["slot_check"] == "corrected"
    assert {name: fields.get(name) for name in expected} == expected
    assert (fields["destination"], fields["source"]) == (GROUP, RADIO)
    assert bool(fields.get("access_restricted")) is restricted


def test_unknown_feature_set_voice_header_with_repaired_slot_code_is_dropped():
    damaged = _standard_voice_header(0, 99, 0x00)
    damaged[99] ^= 1
    assert _read(damaged) == ([], (0, 0))
