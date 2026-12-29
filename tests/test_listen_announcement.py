"""Unverified DMR data announcements, using invented signals only."""

from dataclasses import replace

import numpy as np
import pytest

from airsweeper import dmr_keyring, listen_dmr, listen_metadata
from airsweeper.synth import fourfsk as tx

MARKED = (1, 0, 0)
GROUP, RADIO = tx.TALKGROUP, tx.SOURCE
OTHER_WORD_KEY = "0123456789abcd"
# Invented preamble and confirmed IP packet header with a check under another access word
# (not standard CRC and not the vendor default word).
RESTRICTED_PREAMBLE = "bd00800174cbb112d6870000"
RESTRICTED_HEADER = "434874cbb112d68784080000"
# Invented data header checked under the vendor default word (must stay checked, never partial).
DEFAULT_RAS_HEADER = "434074cbb112d6878358c335"
# Invented data header checked under OTHER_WORD_KEY.
KEYED_RAS_HEADER = "434074cbb112d6878358b34d"


def _preamble(blocks=1, *, group=False):
    flags = 0xC0 if group else 0x80
    return tx.csbk(61, np.r_[tx.bits_of(flags << 8 | blocks, 16), tx.bits_of(0, 48)])


def _failed(blocks=1, *, group=False):
    info = _preamble(blocks, group=group)
    info[-1] ^= 1
    return info


def _header(*, fmt=2, blocks=2, group=False, sap=4, response=None, full=True):
    if response is None:
        response = fmt == 3
    byte0 = (0x80 if group else 0) | (0x40 if response else 0) | fmt
    byte1 = sap << 4
    byte8 = (0x80 if full else 0) | blocks
    byte9 = 0x08 if fmt == 3 else 0x00
    raw = bytes([byte0, byte1, 0, 0, 0, 0, 0, 0, byte8, byte9, 0, 0])
    return np.unpackbits(np.frombuffer(raw, np.uint8))


def partials(bursts, *, words=None):
    from airsweeper import listen_announcement

    return listen_announcement.partials(bursts, words=words)


def _burst(info, kind=3, sample=1000, *, reserved=(0, 0, 0)):
    from airsweeper.listen_announcement import PublicBurst

    bits = tx.dmr_data(kind, info, tx.BS_DATA, reserved)
    data = np.r_[bits[:98], bits[-98:]].reshape(-1, 2)
    dibits = data[:, 0] * 2 + data[:, 1]
    return PublicBurst(sample, 0, 1, tx.COLOUR, kind, "pass", 0, dibits)


def _hex_bits(block_hex):
    return np.unpackbits(np.frombuffer(bytes.fromhex(block_hex), np.uint8))


def _scene(*bursts):
    idle = tx.dmr_data(9, tx.IDLE, tx.BS_DATA)
    slots = [idle, *bursts, idle]
    return tx.dmr_iq(tx.dmr_downlink(np.random.default_rng(10), slots, [idle] * len(slots)))


def _analyse(iq):
    return listen_dmr.announcement_candidates(iq, tx.RATE)


@pytest.mark.parametrize("reserved", [(0, 0, 0), MARKED], ids=["clear", "restricted"])
def test_repeated_public_preamble_stays_failed(reserved):
    info = _failed(1)
    iq = _scene(
        tx.dmr_data(3, info, tx.BS_DATA, reserved),
        tx.dmr_data(3, info, tx.BS_DATA, reserved),
    )
    rows = _analyse(iq)
    assert len(rows) == 1
    row = listen_metadata.normalise(rows[0], "dmr", "messages")
    expected_decoded = {
        "type": "data preamble",
        "blocks": 1,
        "group": False,
        "slot": 1,
        "colour": tx.COLOUR,
    }
    if reserved == MARKED:
        expected_decoded["access_restricted"] = True
    assert row == {
        "sample_offset": row["sample_offset"],
        "passed": False,
        "certainty": "measured",
        "partial_decode": {"reason": "check_failed", "corrected": 0},
        "decoded": expected_decoded,
    }
    checked_pair = _scene(
        tx.dmr_data(3, info, tx.BS_DATA, reserved),
        tx.dmr_data(3, _preamble(1), tx.BS_DATA),
    )
    assert not _analyse(checked_pair)


def test_restricted_preamble_and_confirmed_header_pair():
    pre = tx.dmr_data(3, _hex_bits(RESTRICTED_PREAMBLE), tx.BS_DATA, MARKED)
    hdr = tx.dmr_data(6, _hex_bits(RESTRICTED_HEADER), tx.BS_DATA, MARKED)
    iq = _scene(pre, pre, hdr)
    rows = _analyse(iq)
    assert [row["decoded"] for row in rows] == [
        {
            "type": "data preamble",
            "blocks": 1,
            "group": False,
            "slot": 1,
            "colour": tx.COLOUR,
            "access_restricted": True,
        },
        {
            "type": "packet header",
            "blocks": 4,
            "group": False,
            "slot": 1,
            "colour": tx.COLOUR,
            "packet_format": 3,
            "sap": 4,
            "access_restricted": True,
        },
    ]
    assert all(row["passed"] is False for row in rows)
    assert all("frame_hex" not in row["decoded"] for row in rows)
    assert all(
        "source" not in row["decoded"] and "destination" not in row["decoded"] for row in rows
    )


@pytest.mark.parametrize(
    "reserved", [(0, 0, 1), (0, 1, 0), (0, 1, 1), (1, 0, 1), (1, 1, 0), (1, 1, 1)]
)
def test_other_reserved_bit_patterns_are_rejected(reserved):
    first = _burst(_failed(1), reserved=reserved)
    assert not partials([first, replace(first, sample=3880)])


def test_r3_bit_set_is_rejected():
    first = _burst(_failed(1), reserved=MARKED)
    # R(3) sits at deinterleaved bit 0, which maps to air bit 0 (dibit 0, high bit).
    bad = first.dibits.copy()
    bad[0] ^= 2
    marked = replace(first, dibits=bad)
    assert not partials([marked, replace(marked, sample=3880)])


def test_restricted_and_clear_bursts_do_not_corroborate_each_other():
    clear = _burst(_failed(1), reserved=(0, 0, 0))
    restricted = _burst(_failed(1), sample=3880, reserved=MARKED)
    assert not partials([clear, restricted])
    hdr = _burst(_header(fmt=3, blocks=4), 6, 3880, reserved=MARKED)
    assert not partials([clear, hdr])


def test_preamble_countdown_collapses_to_one_row():
    p3 = _burst(_failed(3), 3, 1000, reserved=MARKED)
    p2 = _burst(_failed(2), 3, 3880, reserved=MARKED)
    p1 = _burst(_failed(1), 3, 6760, reserved=MARKED)
    hdr = _burst(_header(fmt=3, blocks=4), 6, 9640, reserved=MARKED)
    rows = partials([p3, p2, p1, hdr])
    assert [(r["sample_offset"], r["decoded"]["type"], r["decoded"]["blocks"]) for r in rows] == [
        (1000, "data preamble", 3),
        (9640, "packet header", 4),
    ]


def test_partial_announcements_in_read_and_storage(tmp_path):
    from types import SimpleNamespace

    from airsweeper import listen_store
    from airsweeper.harvest.events import packet_events

    pre = tx.dmr_data(3, _hex_bits(RESTRICTED_PREAMBLE), tx.BS_DATA, MARKED)
    hdr = tx.dmr_data(6, _hex_bits(RESTRICTED_HEADER), tx.BS_DATA, MARKED)
    iq = _scene(pre, pre, hdr)
    disabled, disabled_counts = listen_dmr.read(iq, tx.RATE, partial_announcements=False)
    assert disabled == []
    assert disabled_counts == (0, 3)

    rows, counts = listen_dmr.read(iq, tx.RATE)
    assert counts == disabled_counts
    assert len(rows) == 2
    assert all(check is None for _, check, _ in rows)
    assert [data["decoded"]["type"] for _, _, data in rows] == ["data preamble", "packet header"]

    meta = SimpleNamespace(rate_hz=tx.RATE, start="2000-01-01T00:00:00Z")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=1)], candidate=SimpleNamespace(centre_hz=440_000_000)
    )
    assert packet_events(meta, channel, "packet-dmr", False, rows) == []
    events = packet_events(meta, channel, "packet-dmr", True, rows)
    assert len(events) == 2
    for kind, item in events:
        assert kind == "messages" and item["passed"] is False
        assert item["decoded"]["access_restricted"] is True
        assert not item.keys() & {"parties", "measurements", "position", "text"}
    with listen_store.run(tmp_path / "test.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, events, {"path": "generated", "start": meta.start})
        stored = [
            tuple(row) for row in db.execute("SELECT passed,check_kind,raw,text FROM messages")
        ]
        assert stored == [(0, None, None, None), (0, None, None, None)]

    # Checked bursts stay identical whether partial_announcements is on or off.
    good = _scene(
        tx.dmr_data(3, _preamble(1), tx.BS_DATA), tx.dmr_data(3, _preamble(1), tx.BS_DATA)
    )
    assert listen_dmr.read(good, tx.RATE) == listen_dmr.read(
        good, tx.RATE, partial_announcements=False
    )


def test_listen_dmr_data_mode_stores_partial_announcements(tmp_path):
    from datetime import UTC, datetime

    from airsweeper import listen, listen_store
    from airsweeper.listen.recordings import Cut

    pre = tx.dmr_data(3, _hex_bits(RESTRICTED_PREAMBLE), tx.BS_DATA, MARKED)
    hdr = tx.dmr_data(6, _hex_bits(RESTRICTED_HEADER), tx.BS_DATA, MARKED)
    iq = _scene(pre, pre, hdr)
    cut = Cut(
        tmp_path / "generated.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        tx.RATE,
        440_000_000,
        tx.RATE,
        "cf32_le",
        1.0,
        0,
        len(iq),
        (),
    )
    batch = listen.decode_channel(
        cut, 440_000_000, iq, "dmr-data", "mp3", work=tmp_path, database=True
    )
    assert len(batch.messages) == 2
    assert all(
        msg["passed"] is False and msg["partial_decode"]["reason"] == "check_failed"
        for msg in batch.messages
    )
    assert not batch.positions
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", m) for m in batch.messages])
        assert [tuple(row) for row in db.execute("SELECT passed,check_kind FROM messages")] == [
            (0, None),
            (0, None),
        ]


def test_data_owned_skips_overlap_partials():
    pre = tx.dmr_data(3, _hex_bits(RESTRICTED_PREAMBLE), tx.BS_DATA, MARKED)
    hdr = tx.dmr_data(6, _hex_bits(RESTRICTED_HEADER), tx.BS_DATA, MARKED)
    iq = _scene(pre, hdr)
    rows, _ = listen_dmr.read(iq, tx.RATE)
    assert len(rows) == 2
    later, _ = listen_dmr.read(iq, tx.RATE, data_owned=rows[1][0] - 0.001)
    assert [data["decoded"]["type"] for _, _, data in later] == ["packet header"]


def test_default_and_keyring_restricted_blocks_stay_checked(tmp_path, monkeypatch):
    # A header checked by Motorola's default word must never become a partial row.
    default_hdr = tx.dmr_data(6, _hex_bits(DEFAULT_RAS_HEADER), tx.BS_DATA, MARKED)
    iq = _scene(default_hdr, default_hdr)
    assert not _analyse(iq)
    rows, counts = listen_dmr.read(iq, tx.RATE)
    assert counts == (2, 0)
    assert all(check and "partial_decode" not in data for _, check, data in rows)

    # A header checked by the owner's keyring must also stay checked, never partial.
    keyring_file = tmp_path / "dmr-keyring.toml"
    keyring_file.write_text(
        'salt = "'
        + "ab" * 32
        + '"\n\n[[access]]\nlabel = "lab"\nvalue = "'
        + OTHER_WORD_KEY
        + '"\n'
    )
    keyring_file.chmod(0o600)
    monkeypatch.setenv(dmr_keyring.VARIABLE, str(keyring_file))
    dmr_keyring.load.cache_clear()
    try:
        # Three distinct blocks checked by the keyring bind the entry to this colour code.
        b1 = tx.dmr_data(3, _hex_bits("99100c07165555000000d340"), tx.BS_DATA, MARKED)
        b2 = tx.dmr_data(0, _hex_bits("2110070102030474cbb17773"), tx.BS_DATA, MARKED)
        b3 = tx.dmr_data(6, _hex_bits(KEYED_RAS_HEADER), tx.BS_DATA, MARKED)
        keyed_iq = _scene(b1, b2, b3, b3)
        rows, counts = listen_dmr.read(keyed_iq, tx.RATE)
        assert counts == (4, 0)
        assert all(check and "partial_decode" not in data for _, check, data in rows)
    finally:
        dmr_keyring.load.cache_clear()


def test_checked_copy_wins_even_after_two_failed_copies():
    first = _burst(_failed(3))
    pair = [first, replace(first, sample=3880)]
    assert not partials([*pair, _burst(_preamble(3), sample=3881)])
    assert not partials([*pair, _burst(_preamble(3), sample=6760)])
    assert len(partials([*pair, replace(first, sample=1001)])) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"sample": 1010},
        {"sample": 2440},
        {"sample": 10000},
        {"tuning": 1},
        {"slot": 2},
        {"colour": 0},
        {"slot_check": "corrected"},
        {"sync_errors": 1},
    ],
)
def test_no_other_read_of_one_burst_or_other_channel(change):
    first = _burst(_failed(1))
    assert not partials([first, replace(replace(first, sample=3880), **change)])


def test_no_repairs_or_approximate_repeats():
    first = _burst(_failed(1))
    for bit in (0, 7, 15, 20, 39, 95):
        other = _failed(1)
        other[bit] ^= 1
        assert not partials([first, _burst(other, sample=3880)])
    first.dibits[10] ^= 1
    assert not partials([first, replace(first, sample=3880)])


@pytest.mark.parametrize(
    ("kind", "bit"),
    [(3, 0), (3, 7), (3, 15), (3, 16), (3, 23), (6, 1), (6, 2), (6, 4), (6, 72)],
)
def test_no_invalid_repeat(kind, bit):
    info = _failed(1) if kind == 3 else _header(fmt=2, blocks=2)
    info[bit] ^= 1
    first = _burst(info, kind)
    assert not partials([first, replace(first, sample=3880)])


def test_matching_header_requires_order_count_group_and_same_announcement():
    first = _burst(_failed(3))
    header = _burst(_header(fmt=2, blocks=2), 6, 3880)
    rows = partials([header, first])
    assert [row["decoded"]["type"] for row in rows] == ["data preamble", "packet header"]
    assert rows[1]["decoded"] == {
        "type": "packet header",
        "blocks": 2,
        "group": False,
        "slot": 1,
        "colour": tx.COLOUR,
        "packet_format": 2,
        "sap": 4,
    }
    assert all(listen_metadata.partial_event(row)["passed"] is False for row in rows)
    assert not partials([header, replace(first, sample=6760)])
    # A preamble with blocks=5 cannot match a header with blocks=2 (neither 1 nor 2+1).
    assert not partials([_burst(_failed(5)), header])
    for bit in (0, 25, 60, 71):
        changed = _header(fmt=2, blocks=2)
        changed[bit] ^= 1
        assert not partials([first, _burst(changed, 6, 3880)])


def test_exact_header_repeat_never_projects_the_frame():
    first = _burst(_header(fmt=2, blocks=2), 6)
    (row,) = partials([first, replace(first, sample=3880)])
    assert row["passed"] is False
    assert set(row["decoded"]) == {
        "type",
        "blocks",
        "group",
        "slot",
        "colour",
        "packet_format",
        "sap",
    }


def test_checked_preambles_stay_checked():
    iq = _scene(tx.dmr_data(3, _preamble(1), tx.BS_DATA), tx.dmr_data(3, _preamble(1), tx.BS_DATA))

    def checked():
        return [
            listen_dmr._checked(d, 3)
            for _, a, d in listen_dmr._bursts(iq, tx.RATE)
            if a.get("slot_type") == 3
        ]

    expected = [np.packbits(_preamble(1)).tobytes()] * 2
    assert checked() == expected
    assert not _analyse(iq)
    assert checked() == expected


def test_noise_and_empty():
    assert not _analyse(np.empty(0, dtype=np.complex64))
    rng = np.random.default_rng(17)
    for _ in range(64):
        noise = rng.standard_normal((4800, 2), dtype=np.float32).view(np.complex64).ravel()
        assert not _analyse(noise)
        assert not _analyse(np.zeros_like(noise))
        assert not _analyse(tx.dmr_beacon(rng, 0.1))
