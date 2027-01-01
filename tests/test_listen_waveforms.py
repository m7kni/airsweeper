"""Exercise private harvest rows with independently generated FSK and no on-air words."""

import json

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_fields, listen_store
from airsweeper.harvest import decode, parse
from airsweeper.model import Certainty
from airsweeper.synth import scene, srd
from airsweeper.synth.base import bits_of, crc, fm, gfsk, random_bits

HZ = 200_000_000


def _harvest(folder, iq, rate, width, mode, retain=True):
    meta = scene.write_scene(folder, "test", iq, HZ, rate)
    requests = parse([f"{HZ}:{width}:packet-{mode}"])
    work = decode.Work(
        folder / "test.sigmf-meta", meta, requests, 0, False, folder, retain, raise_scan_errors=True
    )
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    rows = []
    for result in results.values():
        assert result.checked_words == 0 and result.certainty <= Certainty.MEASURED
        for kind, row in result.output:
            if kind == "observations":
                assert row["mode"] == "unknown" and "partial_decode" not in row
                continue
            assert kind == "messages" and retain
            assert row["frequency_hz"] == HZ and row["utc"] and np.isfinite(row["level_db"])
            assert row["passed"] is None and row.get("check") is None
            assert row["certainty"] == "measured" and row["partial_decode"]["reason"] == "no_check"
            assert not ({"measurements", "parties", "position", "identity", "text"} & row.keys())
            assert 0 < row["decoded"]["confidence"] <= 1
            rows.append(row)
    return rows


def _noise(rate, seconds):
    return scene.mix([], HZ, rate, seconds, np.random.default_rng(3), noise_rms=0.004, tilt_db=0)


def _add(x, rate, start, wave):
    a = round(start * rate)
    x[a : a + len(wave)] += 0.25 * wave


def _slots(period, offsets, *, randomise=False):
    rate = 50000
    iq = _noise(rate, 0.2 + 8 * period / 1000)
    rng = np.random.default_rng(810)
    words = rng.integers(2, size=(4, 156))
    words[:, :29] = words[0, :29]
    words[:, 0] = 0
    words[0, 34] = 0
    for i in range(8):
        for slot, offset in enumerate(offsets):
            bits = words[slot].copy()
            if not slot and i >= 4 and period == 380:
                bits[[34, 38, 39, 52, 56, 68, 72, 92, 110]] ^= 1
            if randomise:
                bits[1:] = random_bits(rng, 155)
            hz = np.r_[
                np.zeros(18),
                np.tile([4200, 4200, -4200, -4200], 24),
                np.where(bits, 4200, -4200),
                np.zeros(6),
            ]
            clock = np.arange(int(len(hz) * rate / 9600)) * 9600 / rate
            wave = fm(hz[clock.astype(int)] + 270, rate)
            _add(iq, rate, 0.1 + (i * period + offset) / 1000, wave)
    return iq, words


@pytest.mark.parametrize(
    ("period", "offsets"), [(380, [0, 40, 119, 198]), (1220, [0, 169, 440, 779])]
)
def test_schedule_and_local_forms(tmp_path, period, offsets):
    iq, _ = _slots(period, offsets)
    rows = _harvest(tmp_path, iq, 50000, 22000, "slotted-fsk")
    data = [row["decoded"] for row in rows]
    assert len(data) == 30
    assert {v["schedule_ms"] for v in data} == {period}
    assert {v["slot"] for v in data} == set(range(4))
    assert {v["state"] for v in data if v["slot"] == 0} == ({0, 1} if period == 380 else {None})
    for v in data:
        assert v["mismatch_count"] == 0
        state = "" if v["state"] is None else f"/{v['state']}"
        assert v["nearest_form"] == f"{period}/{v['slot']}{state}"


def test_measured_slots_store_bits_and_measurements(tmp_path):
    iq, _ = _slots(380, [0, 40, 119, 198])
    rows = _harvest(tmp_path, iq, 50000, 22000, "slotted-fsk")
    assert len(rows) == 30
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        for _ in range(2):
            listen_store.write(db, run, tmp_path, [("messages", row) for row in rows])
        saved = db.execute(
            "SELECT sample_offset, raw, fields FROM messages ORDER BY sample_offset"
        ).fetchall()
    assert [at for at, _, _ in saved] == [row["sample_offset"] for row in rows]
    for _, raw, fields in saved:
        decoded = json.loads(fields)["decoded"]
        assert raw.hex() == decoded["frame_hex"]
        assert decoded["frame_bits"] == 156
        assert set(decoded) == {
            "type",
            "confidence",
            "frame_hex",
            "frame_bits",
            "schedule_ms",
            "slot",
            "nearest_form",
            "state",
            "mismatch_count",
        }


def _count(n, *, damage=False):
    word = random_bits(np.random.default_rng(n), 128)
    word[:16] = bits_of(0x2504, 16)
    word[23] = int(n % 4 == 3)
    word[24:28] = bits_of(n, 4)
    word[30:32] = bits_of((n + 1) % 4, 2)
    word[120:] = bits_of((crc(word[16:120], 0x1021, 16, 0xFFFF) >> 8) ^ int(damage), 8)
    return word, gfsk(np.r_[np.tile([0, 1], 16), word, 0, 0], 5, 500000, 45000, 0.5)


def test_countdown_crosses_windows_and_stays_private(tmp_path):
    rate = 500000
    iq = _noise(rate, 17.3)
    first, wave = _count(0)
    _add(iq, rate, 1.9995, wave)
    _add(iq, rate, 17.0125, _count(15, damage=True)[1])
    rows = _harvest(tmp_path, iq, rate, 180000, "countdown-fsk")
    assert [v["sample_offset"] / rate for v in rows] == pytest.approx(
        [1.9995, 17.0125], abs=0.00001
    )
    a, b = [row["decoded"] for row in rows]
    assert (a["countdown"], b["countdown"]) == (0, 15)
    assert a["crc_high_passed"] is True and b["crc_high_passed"] is False
    assert a["timing_error_ms"] == pytest.approx(13, abs=0.01) and b["timing_error_ms"] is None
    assert a["tail_bits"] == "".join(str(x) for x in first[86:])
    assert a["frame_hex"] == np.packbits(first).tobytes().hex()
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", v) for v in rows])
        saved = db.execute(
            "SELECT passed,check_kind,text,latitude,longitude,raw,fields FROM messages LEFT JOIN positions ON message=id ORDER BY id"
        ).fetchall()
        assert len(saved) == 2
        assert saved[0][:5] == (None,) * 5
        assert saved[0][5] == np.packbits(first).tobytes()
        assert json.loads(saved[0][6])["partial_decode"] == rows[0]["partial_decode"]
    assert not _harvest(tmp_path / "summary", iq[:2_000_000], rate, 180000, "countdown-fsk", False)


def _block(*, repeat=True, length=55, programme=None):
    body = random_bits(np.random.default_rng(32), 448).reshape(56, 8)
    body[0] = bits_of(length, 8)
    if repeat:
        body[20:50] = np.tile(body[20:26], (5, 1))
        body[50:] = body[14:20]
    if programme is not None:
        body[14:] = np.unpackbits(np.array(programme, dtype="u1")).reshape(42, 8)
    bits = np.r_[np.tile([1, 0], 32), bits_of(0x2DD4, 16), body.ravel()]
    return bits, gfsk(bits, 10, 100000, 20000, 0)


def test_repeated_blocks_across_the_bank_seam(tmp_path):
    iq = _noise(100000, 15.2)
    bits, wave = _block()
    for t in [3.98, 14.94]:
        _add(iq, 100000, t, wave)
    a, b = _harvest(tmp_path, iq, 100000, 49000, "repeated-block-fsk")
    assert a["sample_offset"] == pytest.approx(398000, abs=3)
    assert a["decoded"]["period_s"] == pytest.approx(10.96, abs=0.00005)
    assert b["decoded"]["period_s"] is None
    assert b["decoded"]["candidate_length"] == 55
    assert b["decoded"]["repeat_agreement"] == 1
    assert b["decoded"]["frame_hex"] == np.packbits(bits).tobytes().hex()


@pytest.mark.parametrize(
    ("mode", "rate"),
    [("slotted-fsk", 50000), ("countdown-fsk", 500000), ("repeated-block-fsk", 100000)],
)
def test_negative_controls(mode, rate):
    rng = np.random.default_rng(411)
    for x in (_noise(rate, 4), np.zeros(rate, "c8"), np.ones(rate, "c8")):
        assert not list(listen_fields.packets(x, rate, mode))
    if mode == "slotted-fsk":
        x, _ = _slots(380, [0, 40, 119, 198], randomise=True)
    elif mode == "countdown-fsk":
        x = _noise(rate, 1)
        word, _ = _count(7)
        word[23] ^= 1
        _add(x, rate, 0.2, gfsk(np.r_[np.tile([0, 1], 16), word], 5, 500000, 45000, 0))
        _add(x, rate, 0.6, gfsk(random_bits(rng, 160), 5, 500000, 45000, 0))
    else:
        x = _noise(rate, 1)
        _add(x, rate, 0.2, _block(repeat=False)[1])
        _add(x, rate, 0.6, _block(length=54)[1])
    assert not list(listen_fields.packets(x, rate, mode))


def test_weak_offset_repeats_keep_uncorrected_decisions():
    bits, wave = _block()
    iq = _noise(100000, 1)
    shift = np.exp(2j * np.pi * 350 * np.arange(len(wave)) / 100000)
    iq[5000:10280] += 0.002 * shift * wave
    [(delay, check, row)] = list(listen_fields.packets(iq, 100000, "repeated-block-fsk"))
    assert check is None and delay == pytest.approx(0.05, abs=0.00003)
    assert 0.6 < row["decoded"]["repeat_agreement"] < 1
    assert row["decoded"]["frame_hex"] != np.packbits(bits).tobytes().hex()
    assert row["partial_decode"]["corrected"] == 0


@pytest.mark.parametrize(
    ("mode", "rate", "offset"),
    [
        ("slotted-fsk", 50000, 15000),
        ("countdown-fsk", 500000, 120000),
        ("repeated-block-fsk", 100000, 16000),
    ],
)
def test_neighbour_does_not_report_on_the_tuned_channel(mode, rate, offset):
    if mode == "slotted-fsk":
        x, _ = _slots(380, [0, 40, 119, 198])
    else:
        x = _noise(rate, 1)
        _add(x, rate, 0.25, _count(5)[1] if mode == "countdown-fsk" else _block()[1])
    shifted = x * np.exp(2j * np.pi * offset * np.arange(len(x)) / rate)
    assert not list(listen_fields.packets(shifted.astype("c8"), rate, mode))


def _sync_burst(word=0x2DD4, *, trailing=9, seed=31):
    bits = np.r_[
        np.tile([1, 0], 40), bits_of(word, 16), random_bits(np.random.default_rng(seed), trailing)
    ]
    tones = np.r_[np.zeros(6), np.where(bits, 24000, -24000), 0]
    idx = np.arange(round(len(tones) * 250000 / 9600)) * 9600 / 250000
    return bits, fm(tones[idx.astype(int)] + 470, 250000)


def _keyed_burst(*, broken=False, seed=6):
    data = random_bits(np.random.default_rng(seed), 27)
    pairs = np.column_stack([data, 1 - data]).ravel()
    chips = np.r_[np.tile([1, 0], 6), 1, 1, 0, 0, pairs, 1]
    if broken:
        chips[39] = chips[38]
    idx = np.arange(round(len(chips) * 25.6)) / 25.6
    return chips, (
        chips[idx.astype(int)] * np.exp(2j * np.pi * 210 * np.arange(len(idx)) / 50000)
    ).astype("c8")


@pytest.mark.parametrize(
    ("mode", "rate", "width", "generate"),
    [
        ("short-sync-fsk", 250000, 100000, _sync_burst),
        ("paired-mark-ook", 50000, 20000, _keyed_burst),
    ],
)
def test_short_waveforms_preserve_distinct_bodies(tmp_path, mode, rate, width, generate):
    x = _noise(rate, 4.3)
    expected = []
    for seed, at in enumerate((0.2, 3.995), 1):
        bits, wave = generate(seed=seed)
        _add(x, rate, at, wave)
        expected.append(np.packbits(bits).tobytes().hex())
    rows = _harvest(tmp_path, x, rate, width, mode)
    assert [row["sample_offset"] / rate for row in rows] == pytest.approx([0.2, 3.995], abs=0.0008)
    assert [row["decoded"]["frame_hex"] for row in rows] == expected
    assert expected[0] != expected[1]
    for row in rows:
        fields = row["decoded"]
        if mode == "short-sync-fsk":
            assert fields["frame_bits"] == 105 and fields["tail_chips"] == 9
            assert fields["symbol_rate"] == 9600 and fields["alternating_chips"] == 80
        else:
            assert fields["frame_bits"] == 71 and fields["complete_pairs"] == 27
            assert fields["unit_us"] == pytest.approx(512, abs=3)


def test_reject_incomplete_or_similar_signals():
    for mode, rate, wave in [
        ("short-sync-fsk", 250000, _sync_burst(word=0x2DD5)[1]),
        ("short-sync-fsk", 250000, _sync_burst(trailing=19)[1]),
        ("paired-mark-ook", 50000, _keyed_burst(broken=True)[1]),
        ("paired-mark-ook", 50000, _keyed_burst()[1][:-70]),
    ]:
        x = _noise(rate, 0.2)
        _add(x, rate, 0.05, wave)
        assert not list(listen_fields.packets(x, rate, mode))


@pytest.mark.parametrize(
    ("mode", "rate", "wave", "shift"),
    [
        ("short-sync-fsk", 250000, _sync_burst()[1], 45000),
        ("paired-mark-ook", 50000, _keyed_burst()[1], 14000),
    ],
)
def test_burst_controls(mode, rate, wave, shift):
    x = _noise(rate, 2)
    assert not list(listen_fields.packets(x, rate, mode))
    _add(
        x,
        rate,
        0.15,
        wave * np.exp(2j * np.pi * shift * np.arange(len(wave)) / rate),
    )
    assert not list(listen_fields.packets(x, rate, mode))


@pytest.mark.parametrize("last", [235, 236, 240, 76, 3])
def test_weekly_programme_requires_every_day_in_order(last):
    day = [0, 5, 5, 34, 71, 235]
    bits, wave = _block(programme=day * 6 + day[:-1] + [last])
    iq = _noise(100000, 1)
    _add(iq, 100000, 0.2, wave)
    [(_, check, row)] = listen_fields.packets(iq, 100000, "repeated-block-fsk")
    assert check is None and row["certainty"] == "measured"
    decoded = row["decoded"]
    assert decoded["type"] == ("Weekly heating programmer" if last == 235 else "Repeated block FSK")
    assert decoded["sync"] == "2DD4"
    assert decoded["length"] == 55
    assert decoded["preamble_errors"] == 0
    assert decoded["header"] == np.packbits(bits[80:192]).tolist()
    assert len(decoded["header"]) == 14 and decoded["header"][0] == 55
    assert decoded["frame_hex"] == np.packbits(bits).tobytes().hex()
    if last == 235:
        schedule = decoded["schedule"]
        assert [day["day"] for day in schedule] == [
            "sunday",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
        ]
        assert schedule[0]["periods"] == [
            {"on": "00:00", "off": "00:50"},
            {"on": "00:50", "off": "03:40"},
            {"on": "07:10", "off": "23:50"},
        ]
        assert schedule[-1]["periods"] == schedule[0]["periods"]
    else:
        assert "schedule" not in decoded
    assert {
        "candidate_length",
        "repeat_agreement",
        "sync",
        "length",
        "header",
        "preamble_errors",
    } <= set(row["partial_decode"]["fields"])


def test_weekly_programme_labels_sunday_first_weekend():
    weekend = [73, 100, 120, 120, 170, 230]
    weekday = [63, 83, 120, 120, 163, 223]
    _, wave = _block(programme=weekend + weekday * 5 + weekend)
    iq = _noise(100000, 1)
    _add(iq, 100000, 0.2, wave)
    [(_, check, row)] = listen_fields.packets(iq, 100000, "repeated-block-fsk")
    assert check is None and row["decoded"]["type"] == "Weekly heating programmer"
    schedule = row["decoded"]["schedule"]
    assert [day["day"] for day in schedule] == [
        "sunday",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
    ]
    weekend_periods = [
        {"on": "07:30", "off": "10:00"},
        {"on": "12:00", "off": "12:00"},
        {"on": "17:00", "off": "23:00"},
    ]
    weekday_periods = [
        {"on": "06:30", "off": "08:30"},
        {"on": "12:00", "off": "12:00"},
        {"on": "16:30", "off": "22:30"},
    ]
    assert schedule[0]["periods"] == weekend_periods
    assert schedule[-1]["periods"] == weekend_periods
    assert all(day["periods"] == weekday_periods for day in schedule[1:6])


def test_weekly_programme_fields_persist_through_store(tmp_path):
    day = [0, 5, 5, 34, 71, 235]
    _, wave = _block(programme=day * 6 + day[:-1] + [235])
    iq = _noise(100000, 1)
    _add(iq, 100000, 0.2, wave)
    [row] = _harvest(tmp_path, iq, 100000, 49000, "repeated-block-fsk")
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", row)])
        [(raw, fields)] = db.execute("SELECT raw, fields FROM messages").fetchall()
    decoded = json.loads(fields)["decoded"]
    assert raw.hex() == decoded["frame_hex"] == row["decoded"]["frame_hex"]
    assert decoded["schedule"] == row["decoded"]["schedule"]
    assert decoded["header"] == row["decoded"]["header"]
    assert decoded["sync"] == "2DD4" and decoded["length"] == 55
    assert len(decoded["schedule"]) == 7
    assert all(len(item["periods"]) == 3 for item in decoded["schedule"])


def test_homematic_ip_needs_a_checked_header_and_a_recent_matching_pair():
    pair = bytes(range(6))
    reply = srd.homematic_ip(pair, reply=True)
    iq = _noise(240000, 1)
    for start, wave in [
        (0.05, reply),
        (0.15, srd.homematic_ip(pair)),
        (0.20, reply),
        (0.23, srd.homematic_ip(pair[:-1] + b"X", reply=True)),
        (0.35, reply),
        (0.45, srd.e9ca(np.random.default_rng(4))),
        (0.6, srd.homematic_ip(pair, bad=True)),
    ]:
        _add(iq, 240000, start, wave)
    rows = [row for _, check, row in listen_fields.packets(iq, 240000, "e9ca") if check]
    assert [r.get("type") for r in rows] == [None, "Homematic IP", "Homematic IP", None, None, None]
    assert rows[1]["body_encrypted"] is True and "body_encrypted" not in rows[2]
    assert rows[-1].keys() - rows[1].keys() == {"frame_hex", "body_hex", "check_hex"}
    assert "frame_hex" in rows[2]
    assert rows[1].keys() - rows[-1].keys() == {"type", "body_encrypted"}
    assert rows[2].keys() - rows[0].keys() == {"type"}


@pytest.mark.parametrize("mode", ["e9ca", "fhss-23000"])
def test_short_packet_noise(mode):
    assert not list(listen_fields.packets(_noise(100000, 2), 100000, mode))


def test_hopper_beside_a_louder_chirp():
    rate = 100000
    iq = _noise(rate, 1)
    rng = np.random.default_rng(40)
    wave = resample_poly(srd.hopper_packet(rng), 25, 46)
    _add(iq, rate, 0.2, wave)
    _add(iq, rate, 0.4, resample_poly(srd.hopper_packet(rng, bad=True), 25, 46))
    t = np.arange(5000) / rate
    _add(iq, rate, 0.6, 10 * np.exp(2j * np.pi * (600000 * t**2 - 30000 * t)))
    # Both gates see this louder repeat. It must appear exactly once.
    _add(iq, rate, 0.8, 10 * wave)
    rows = list(listen_fields.packets(iq, rate, "fhss-23000"))
    assert [t for t, _, _ in rows] == pytest.approx([0.2, 0.8], abs=0.001)
    assert all(check == "CRC-16/ARC" and row["body_length"] == 58 for _, check, row in rows)


def test_hopper_with_varied_data_at_offset():
    wave = srd.hopper_packet(np.random.default_rng(51), varied=True)
    iq = _noise(184000, 1)
    _add(iq, 184000, 0.2, wave * np.exp(2j * np.pi * 11500 * np.arange(len(wave)) / 184000))
    [(_, check, row)] = listen_fields.packets(iq, 184000, "fhss-23000")
    assert check == "CRC-16/ARC" and row["body_length"] == 58


def test_e9ca_recentres_a_displaced_transmission():
    iq = _noise(100000, 0.2)
    wave = resample_poly(srd.e9ca(np.random.default_rng(4)), 5, 12)
    _add(iq, 100000, 0.05, wave * np.exp(2j * np.pi * 27000 * np.arange(len(wave)) / 100000))
    [(_, check, row)] = listen_fields.packets(iq, 100000, "e9ca")
    assert check == "CRC-16/CMS" and row["body_length"] == 23 and "type" not in row


@pytest.mark.parametrize("errors", [84, 92, 93])
def test_noisy_factory_programme(errors):
    # R37-RF manual, default weekend and weekday programmes.
    weekend = [73, 100, 120, 120, 170, 230]
    weekday = [63, 83, 120, 120, 163, 223]
    bits, _ = _block(programme=weekend + weekday * 5 + weekend)
    # Repeat twelve wrong decisions per day so the repetition gate
    # still sees a strong signal. Add independent errors at the limit.
    days = bits[192:].reshape(7, 48)
    indexes = np.random.default_rng(54).permutation(48)
    days[:, indexes[:12]] ^= 1
    days[-1, indexes[12 : 12 + errors - 84]] ^= 1
    iq = _noise(100000, 1)
    _add(iq, 100000, 0.2, gfsk(bits, 10, 100000, 20000, 0))
    [(_, check, row)] = listen_fields.packets(iq, 100000, "repeated-block-fsk")
    assert check is None and row["certainty"] == "measured"
    assert row["decoded"]["type"] == (
        "Weekly heating programmer" if errors <= 92 else "Repeated block FSK"
    )
