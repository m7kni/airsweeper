"""Invented clear pages carried by one 512 baud batch."""

import numpy as np
import pytest

from airsweeper import listen_fields, listen_paging_batch
from airsweeper.synth import paging

MODE = "pocsag-512-batch"
IDLE = 0x7A89C197
PAGES = [
    (2, 0x1FFFF9, 0, "Numeric", "10293"),
    (5, 0x120002, 3, "Alpha", "BATCH WORD CHECK ROW"),
    (13, 0x12A006, 2, None, ""),
]


def _address(ric, function):
    return int.from_bytes(np.packbits(paging._bch(paging.bits_of((ric >> 3) * 4 + function, 21))))


def _message(text, width):
    values = (int(c) if width == 4 else ord(c) for c in text)
    bits = [(value >> k) & 1 for value in values for k in range(width)]
    return [
        int.from_bytes(np.packbits(paging._bch(np.array([1, *bits[i : i + 20]], np.uint8))))
        for i in range(0, len(bits), 20)
    ]


def invented_words():
    numeric, alpha, tone = (_address(ric, fn) for _, ric, fn, _, _ in PAGES)
    orphan = _message("11111", 4)[0]
    return [
        IDLE,
        orphan,
        numeric,
        *_message(PAGES[0][-1], 4),
        IDLE,
        alpha,
        *_message(PAGES[1][-1], 7),
        tone,
        IDLE,
        orphan,
    ]


def invented_iq(words, sync_errors=0, *, baud=512):
    sync = 0x7CD215D8 ^ ((1 << sync_errors) - 1)
    bits = np.concatenate(
        [np.tile([1, 0], 288), *(paging.bits_of(w, 32) for w in [sync, *words]), np.zeros(5)]
    )
    return paging.fm(paging._hold(3800 * (1 - 2 * bits), baud), paging.RATE)


def damaged_words():
    words = invented_words()
    # Lose the first message word, the alpha terminator, and the last page's end.
    for slot in (3, 13):
        words[slot] ^= 3
    words[-1] = _address(0x12A007, 1)
    return words


def test_paging_batch_assembles_checked_pages():
    words = invented_words()
    (batch,) = list(listen_fields.packets(invented_iq(words), paging.RATE, MODE))
    _, check, payload = batch
    assert check == "BCH and even parity"
    assert payload["words"] == [
        {"index": index, "word_hex": f"{word:08x}"} for index, word in enumerate(words)
    ]
    assert "pages" in payload, "checked batch must expose completed pages"
    pages = payload["pages"]
    assert [
        (p["words"][0]["index"], p["address"], p["function"], p["type"], p["text"]) for p in pages
    ] == PAGES
    for page, (start, stop) in zip(pages, [(2, 5), (5, 14), (13, 15)], strict=True):
        assert page["words"] == payload["words"][start:stop]
        assert page["frame_hex"] == "".join(f"{word:08x}" for word in words[start:stop])
        assert page["speed"] == 512 and page["corrected_bits"] == 0
    assert pages == listen_paging_batch.assemble_words(payload["words"], sync_errors=0)


def test_paging_batch_does_not_bridge_damage_or_eof():
    words = damaged_words()
    ((_, check, payload),) = list(listen_fields.packets(invented_iq(words), paging.RATE, MODE))
    assert check and payload["valid_words"] == 14
    assert [w["index"] for w in payload["words"]] == [i for i in range(16) if i not in (3, 13)]
    assert not payload.get("pages")
    # A persisted word list is independently checked rather than trusted.
    checked = [{"index": i, "word_hex": f"{w:08x}"} for i, w in enumerate(words)]
    assert not listen_paging_batch.assemble_words(checked, sync_errors=0)


def test_paging_batch_keeps_one_sync_error_with_pages():
    ((_, check, batch),) = list(
        listen_fields.packets(invented_iq(invented_words(), sync_errors=1), paging.RATE, MODE)
    )
    assert check and batch["valid_words"] == 16 and batch["sync_errors"] == 1
    assert batch["pages"] == listen_paging_batch.assemble_words(batch["words"], sync_errors=1)
    assert [p["text"] for p in batch["pages"]] == [p[-1] for p in PAGES]


def test_paging_batch_repairs_one_bit_codewords():
    canonical = invented_words()
    words = invented_words()
    words[3] ^= 1  # one bit wrong in the numeric message word
    ((_, check, batch),) = list(listen_fields_packets(words))
    assert check
    page = batch["pages"][0]
    assert (page["text"], page["type"]) == ("10293", "Numeric")
    assert (page["corrected_words"], page["corrected_bits"]) == (1, 1)
    assert page["address_corrected"] is False
    assert page["words"] == [
        {"index": index, "word_hex": f"{word:08x}"} for index, word in enumerate(words[2:5], 2)
    ]
    assert page["frame_hex"] == "".join(f"{word:08x}" for word in canonical[2:5])


def listen_fields_packets(words):
    return listen_fields.packets(invented_iq(words), paging.RATE, MODE)


def _batches_iq(*batches):
    sync = paging.bits_of(0x7CD215D8, 32)
    bits = [np.tile([1, 0], 288)]
    for words in batches:
        bits.extend([sync, *(paging.bits_of(word, 32) for word in words)])
    bits.append(np.zeros(5))
    return paging.fm(
        paging._hold(3800 * (1 - 2 * np.concatenate(bits).astype(float)), 512), paging.RATE
    )


def test_paging_batch_carries_pages_across_adjacent_batches():
    numeric = _address(0x1FFFF9, 0)
    data = _message("1029384756", 4)
    first = [IDLE] * 14 + [numeric, data[0]]
    second = [data[1], IDLE] + [IDLE] * 14
    (batch1, batch2) = list(listen_fields.packets(_batches_iq(first, second), paging.RATE, MODE))
    pages = batch1[2].get("pages", [])
    assert [(page["text"], page["type"]) for page in pages] == [("1029384756", "Numeric")]
    assert [word["index"] for word in pages[0]["words"]] == [14, 15, 16, 17]
    assert not batch2[2].get("pages")


def test_paging_batch_flushes_slot_fifteen_page():
    numeric = _address(0x1FFFF9, 0)
    data = _message("1029384756", 4)
    words = [IDLE] * 14 + [numeric, data[0]]
    ((_, check, batch),) = list(listen_fields.packets(invented_iq(words), paging.RATE, MODE))
    assert check
    assert [(page["text"], page["type"]) for page in batch["pages"]] == [("10293", "Numeric")]
    assert [word["index"] for word in batch["pages"][0]["words"]] == [14, 15]


@pytest.mark.parametrize("sync_errors", [0, 1, 2])
def test_paging_batch_keeps_admission_gates(sync_errors):
    rng = np.random.default_rng(1477)
    words = invented_words()
    assert not list(listen_fields.packets(rng.permutation(invented_iq(words)), paging.RATE, MODE))
    # Three non-idle words are not enough; four exact words require exact sync.
    for slot in range(16):
        if slot not in (1, 2, 3, 4):
            words[slot] ^= 3
    rows, counts = listen_paging_batch.read_counted(
        invented_iq(words, sync_errors), paging.RATE, MODE
    )
    assert counts == ((4, 12) if sync_errors == 0 else (0, 0))
    if sync_errors == 0:
        ((_, _, payload),) = rows
        assert [p["text"] for p in payload["pages"]] == ["10293"]
    else:
        assert not rows
