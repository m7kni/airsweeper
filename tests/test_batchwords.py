"""Check totals from invented batches and tower frames, before packet retention."""

import json

import numpy as np
import pytest

from airsweeper import listen_lj1200, listen_paging_batch
from airsweeper.synth import lj1200, paging
from tests.test_paging_batch import MODE, PAGES, damaged_words, invented_iq, invented_words


def _counts(reader, iq, mode):
    legacy = list(reader.read(iq, 48000, mode))
    rows, counts = reader.read_counted(iq, 48000, mode)
    assert mode in reader.COUNTED_MODES
    assert rows == legacy
    return rows, counts


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize("silent", [False, True])
def test_batchwords_in_result(tmp_path, retain, silent):
    from airsweeper.harvest import parse, store
    from airsweeper.harvest.decode import scan
    from airsweeper.synth import scene

    iq = np.pad(paging.weak_batch(np.random.default_rng(13), 6), 10000)
    if silent:
        iq.fill(0)
    hz = 200_000_000
    meta = scene.write_scene(tmp_path, "batch", iq, hz, paging.RATE)
    path = (tmp_path / meta.file).with_suffix(".sigmf-meta")
    plan = parse([f"{hz}:15000:packet-pocsag-512-batch"])
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(db, path, plan, 0, False, False, tmp_path, retain, False)
        assert work
        result = scan(work, None)
        assert not result[1]
        store.finish(db, run, work, *result)
        rows = db.execute("SELECT passed,failed FROM packet_checks")
        assert [tuple(row) for row in rows] == [(0, 0) if silent else (6, 10)]


@pytest.mark.parametrize("case", ["batch", "both", "summary", "damaged", "noise"])
def test_harvest_batch_pages(tmp_path, case):
    from airsweeper.harvest import parse, store
    from airsweeper.harvest.decode import build, scan
    from airsweeper.synth import scene

    iq = invented_iq(damaged_words() if case == "damaged" else invented_words())
    if case == "noise":
        iq = np.random.default_rng(1477).permutation(iq)
    hz = 200_000_000
    meta = scene.write_scene(tmp_path, "batch", iq, hz, paging.RATE)
    path = (tmp_path / meta.file).with_suffix(".sigmf-meta")
    requests = [f"{hz}:15000:packet-{MODE}"]
    if case == "both":
        requests.append(f"{hz}:15000:packet-pocsag")
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(
            db, path, parse(requests), 0, False, False, tmp_path, case != "summary", False
        )
        assert work
        result = scan(work, None)
        assert not result[1]
        store.finish(db, run, work, *result)
        checks = db.execute(
            "SELECT passed,failed,frames FROM packet_checks WHERE decoder=?", (f"packet-{MODE}",)
        ).fetchall()
        pages = db.execute(
            "SELECT fields,raw FROM messages WHERE protocol='pocsag' ORDER BY sample_offset"
        ).fetchall()
        batches = db.execute("SELECT fields,raw FROM messages WHERE protocol=?", (MODE,)).fetchall()
    expected_words = {"damaged": (14, 2, 1), "noise": (0, 0, 0)}.get(case, (16, 0, 1))
    assert [tuple(row) for row in checks] == [expected_words]
    if case in {"batch", "both"}:
        assert pages, "batch reader must write standard POCSAG pages"
        results = [json.loads(fields) for fields, _ in pages]
        assert [(p["decoded"]["address"], p["decoded"]["text"]) for p in results] == [
            (p[1], p[-1]) for p in PAGES
        ]
        assert all(
            raw is not None and bytes.fromhex(p["decoded"]["frame_hex"]) == raw
            for p, (_, raw) in zip(results, pages, strict=True)
        )
        if case == "batch":
            assert all(p["decoder_version"] == build(f"packet-{MODE}") for p in results)
    else:
        assert not pages
    if case in {"batch", "both", "damaged"}:
        [(fields, raw)] = batches
        batch = json.loads(fields)["decoded"]
        assert raw is None and len(batch["words"]) == expected_words[0] and "pages" not in batch
    else:
        assert not batches


def test_harvest_repaired_pocsag_page_reconciles_readers(tmp_path):
    from airsweeper.harvest import parse, store
    from airsweeper.harvest.decode import scan
    from airsweeper.synth import scene

    canonical = invented_words()
    words = invented_words()
    words[3] ^= 1  # one flipped parity bit in the numeric message word
    iq = invented_iq(words)
    hz = 200_000_000
    meta = scene.write_scene(tmp_path, "repaired", iq, hz, paging.RATE)
    path = (tmp_path / meta.file).with_suffix(".sigmf-meta")
    requests = [f"{hz}:15000:packet-{MODE}", f"{hz}:15000:packet-pocsag"]
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(db, path, parse(requests), 0, False, False, tmp_path, True, False)
        assert work
        result = scan(work, None)
        assert not result[1]
        store.finish(db, run, work, *result)
        pages = db.execute(
            "SELECT fields,raw FROM messages WHERE protocol='pocsag' ORDER BY sample_offset"
        ).fetchall()
    results = [json.loads(fields) for fields, _ in pages]
    assert [(p["decoded"]["address"], p["decoded"]["text"]) for p in results] == [
        (p[1], p[-1]) for p in PAGES
    ]
    expected = "".join(f"{word:08x}" for word in canonical[2:5])
    [numeric] = [
        (p, raw)
        for p, (_, raw) in zip(results, pages, strict=True)
        if p["decoded"]["text"] == PAGES[0][-1]
    ]
    assert numeric[0]["decoded"]["frame_hex"] == expected
    assert numeric[1] == bytes.fromhex(expected)
    assert (numeric[0]["decoded"]["corrected_words"], numeric[0]["decoded"]["corrected_bits"]) == (
        1,
        1,
    )


def test_batchwords_accepted_only():
    rng = np.random.default_rng(11)
    iq = np.concatenate([paging.weak_batch(rng, n) for n in (16, 2, 6)])
    rows, counts = _counts(listen_paging_batch, iq, "pocsag-512-batch")
    assert [(check, row["valid_words"]) for _, check, row in rows] == [
        ("BCH and even parity", 16),
        ("BCH and even parity", 6),
    ]
    assert counts == (22, 10)


@pytest.mark.parametrize("baud", [1200, 1190.25])
def test_batchwords_tower(baud):
    rng = np.random.default_rng(11)
    command = lj1200.command(rng, 4, lj1200.ADDRESS)
    bad = command[:-1] + bytes([command[-1] ^ 1])
    iq = lj1200.tower([command, bad, lj1200.protected(rng), command], baud)
    rows, counts = _counts(listen_lj1200, iq, "lj1200")
    assert [check for _, check, _ in rows] == [
        "CRC-16/0x6F63",
        "BCH(60,42) + odd parity",
        "CRC-16/0x6F63",
    ]
    assert counts == (3, 1)
    # Only a failed frame, close enough to the four-second seam for both windows.
    rejected = np.pad(lj1200.tower([bad], baud), (180000, 0))
    assert _counts(listen_lj1200, rejected, "lj1200") == ([], (0, 1))
    # At the seam, the two windows can place the sync on opposite sides.
    # A different phase can even recover the flipped last bit.
    for padding in (180820, 180823):
        seam = np.pad(lj1200.tower([bad], baud), (padding, 0))
        rows, counts = _counts(listen_lj1200, seam, "lj1200")
        assert counts == (len(rows), 1 - len(rows))


def test_batchwords_dual_check_is_one_frame():
    iq = lj1200.tower([bytes.fromhex("550ff000000000000000")])
    rows, counts = _counts(listen_lj1200, iq, "lj1200")
    assert rows[0][1] == "BCH(60,42) + odd parity and CRC-16/0x6F63"
    assert counts == (1, 0)


@pytest.mark.parametrize(
    ("reader", "mode"), [(listen_lj1200, "lj1200"), (listen_paging_batch, "pocsag-512-batch")]
)
def test_batchwords_silence_and_errors(reader, mode):
    silent = np.zeros(96000, dtype="c8")
    assert _counts(reader, silent, mode) == ([], (0, 0))
    with pytest.raises(ValueError):
        reader.read_counted(silent, 8000, mode)
