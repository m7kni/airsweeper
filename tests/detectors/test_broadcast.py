"""Broadcast FM and RDS, on synthetic signals only."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper.catalogue import Observed
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, fm, speech, unit
from airsweeper.synth.broadcast import STATION, mono_fm
from airsweeper.synth.radar import MICROPHONE_PLAIN
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence

NAMES = ("broadcast-fm",)
OWN = {"wfm", "rds"}
CENTRE = 100_000_000
RATE = 48_000.0


def _fm_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(3_000 * speech(rng, round(seconds * RATE), RATE), RATE)


def _am_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return unit(1 + 0.8 * speech(rng, round(seconds * RATE), RATE).astype(complex))


def _carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * RATE), np.complex64)


PLAIN = (
    Generator("fm", RATE, 9_000.0, (0, 0), _fm_voice),
    Generator("am", RATE, 6_000.0, (0, 0), _am_voice),
    Generator("carrier", RATE, 200.0, (0, 0), _carrier),
)


def _surest(observations: tuple[Observed, ...]) -> Certainty:
    assert not [f.error for o in observations for f in o.findings if f.error]
    found = [f.evidence.certainty for o in observations for f in o.findings if f.evidence]
    return max(found, default=Certainty.UNKNOWN)


def test_stereo_is_measured_by_its_pilot() -> None:
    observed = assert_named("wfm", Certainty.MEASURED, detectors=NAMES)
    found = evidence(observed, "wfm")
    assert found is not None
    assert found.facts["stereo"] is True
    assert observed.named.type == "wfm"


def test_rds_is_decoded_and_keeps_the_station_name_out_of_the_facts() -> None:
    observed = assert_named("rds", Certainty.DECODED, detectors=NAMES)
    found = evidence(observed, "rds")
    assert found is not None
    assert float(found.facts["rds_blocks"]) >= 5
    assert not found.content
    assert STATION not in str(found)


def test_the_station_name_is_there_for_those_who_ask() -> None:
    place = Placement(generators()["rds"], CENTRE + 300_000, 25.0)
    seen = analyse([place], CENTRE, 1.5, detectors=NAMES, store_content_for=("wfm",))
    texts = [t for o in seen for f in o.findings if f.evidence for t in f.evidence.content]
    assert texts[:3] == [STATION, "PI FACE", "PTY 10"]
    assert any(text.startswith("RadioText TEST1") for text in texts)


def test_rds_checked_metadata():
    from airsweeper.detectors.broadcast import _aligned_blocks, metadata
    from airsweeper.synth.broadcast import _rds_bits

    _, _, good = _aligned_blocks(_rds_bits(16 * 104))
    assert metadata(good, include_text=True) == {
        "pi": "FACE",
        "pty": 10,
        "radiotext": "TEST1 RADIOTEXT ON AIRSWEEPER",
        "tp": False,
        "ta": False,
        "ms": True,
        "station": "TEST FM1",
        "di": 0,
        # #1643 AC2: checked clear RDS data words stay with the parsed fields.
        "frame_hex": (
            "face0148e0cd5445face214054455354face0149e0cd5354face214131205241face014ae0cd"
            "2046face214244494f54face014be0cd4d31face214345585420face0148e0cd5445face21444f"
            "4e2041face0149e0cd5354face214549525357face014ae0cd2046face214645455045face014b"
            "e0cd4d31face214752202020"
        ),
    }
    # A new PI, an AF list length followed by one VHF channel, then 2B with a text change.
    groups = [0xABCD, 0, 0xE101, 0, 0xABCD, 0x2800, 0xABCD, 0x4142, 0xABCD, 0x2811, 0xABCD, 0x4344]
    found = good + list(enumerate(groups, 64))
    assert metadata(found, include_text=True) == {
        "pi": "ABCD",
        "pty": 0,
        "af_khz": [87600],
        "tp": False,
        "ta": False,
        "ms": False,
        "frame_hex": "".join(f"{value:04x}" for _, value in sorted(found)),
    }


def test_rds_reader_default_metadata():
    from airsweeper.detectors.broadcast import _aligned_blocks, metadata
    from airsweeper.synth.broadcast import _rds_bits

    _, _, good = _aligned_blocks(_rds_bits(16 * 104))
    assert "radiotext" not in metadata(good), "RadioText requires explicit content opt-in"


def _service_signal(monkeypatch):
    """Pilot and service data only. Put one invented FM alternative in each 0A group."""
    from airsweeper.synth import broadcast
    from airsweeper.synth.base import bits_of, crc

    original = broadcast._rds_bits

    def with_frequency(count):
        bits = original(count)
        data = bits_of(0xE101, 16)
        check = bits_of(crc(data, 0x1B9, 10) ^ 0x168, 10)
        for offset in range(52, count - 25, 208):
            bits[offset : offset + 26] = np.concatenate([data, check])
        return bits

    monkeypatch.setattr(broadcast, "_rds_bits", with_frequency)
    rate = int(broadcast.RATE)
    phase = 2 * np.pi * 19000 * np.arange(2 * rate) / rate
    multiplex = 6800 * np.sin(phase) + 3000 * broadcast._rds(2)[: len(phase)] * np.cos(3 * phase)
    return fm(multiplex, rate), rate


@pytest.mark.parametrize("selected", [(), ("other",), ("rds",), ("wfm",)])
def test_rds_reader_content(tmp_path, monkeypatch, caplog, capsys, selected):
    from functools import partial

    from airsweeper import config, listen, listen_store
    from airsweeper.listen.recordings import Cut

    iq, rate = _service_signal(monkeypatch)
    cut = Cut(
        tmp_path / "example.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        rate,
        CENTRE,
        rate,
        "ci8",
        128,
        0,
        None,
        (),
    )
    mode = "rds"
    read = partial(listen.decode_channel, cut, CENTRE, mode=mode, work=tmp_path, channel_rate=rate)
    if selected:
        settings = tmp_path / "config.toml"
        settings.write_text(f"[content]\nstore_for = {json.dumps(selected)}\n")
        read = partial(read, content=config.load(settings).content)
    batch = read(iq)
    assert not batch.calls and not batch.observations and not batch.positions
    (row,) = batch.messages
    assert row["passed"] and row["check"]
    data = row["decoded"]
    assert (data["pi"], data["pty"], data["af_khz"]) == ("FACE", 10, [87600])
    allowed = selected in (("rds",), ("wfm",))
    expected = "TEST1 RADIOTEXT ON AIRSWEEPER" if allowed else None
    assert data.get("radiotext") == expected
    # #1643 AC2: checked clear RDS frames retain frame_hex regardless of text opt-in.
    assert data["frame_hex"] and bytes.fromhex(data["frame_hex"])
    if not allowed:
        assert "radiotext" not in json.dumps(row).lower()
    path = tmp_path / "private.db"
    with listen_store.run(path, {}) as store:
        listen_store.save_batch(store, tmp_path, {"path": str(cut.data)}, "example", vars(batch))
        db, _ = store
        text, fields, raw = db.execute(
            "SELECT text,fields,raw FROM messages WHERE passed=1"
        ).fetchone()
        assert (
            raw == bytes.fromhex(data["frame_hex"])
            and text == expected
            and json.loads(fields)["decoded"] == data
        )
        assert db.execute("SELECT count(*) FROM search WHERE search MATCH 'RADIOTEXT'").fetchone()[
            0
        ] == int(allowed)
        if not allowed:
            assert "radiotext" not in "".join(db.iterdump()).lower()
    assert "RADIOTEXT" not in caplog.text + str(capsys.readouterr())
    assert not list(tmp_path.glob("*.mp3"))
    damaged = np.random.default_rng(8).permutation(iq)
    assert not read(damaged).messages


def test_rds_harvest_retention_is_not_content_opt_in(tmp_path, monkeypatch, capsys, caplog):
    import sqlite3
    from contextlib import closing

    from airsweeper.cli import main
    from airsweeper.synth.scene import write_scene

    iq, rate = _service_signal(monkeypatch)
    write_scene(tmp_path, "example", iq, CENTRE, rate)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{CENTRE}:180000:broadcast-fm",
                str(tmp_path / "example.sigmf-meta"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute(
            "SELECT 1 FROM observations WHERE protocol='rds' AND json_extract(fields,'$.metadata_only')=1"
        ).fetchone()
        assert not db.execute("SELECT 1 FROM messages").fetchone()
        assert "radiotext" not in "".join(db.iterdump()).lower()
    assert "RADIOTEXT" not in caplog.text + str(capsys.readouterr())
    assert not (tmp_path / "audio").exists()


def test_mono_is_only_likely() -> None:
    mono = Generator("wfm", 480_000.0, 150_000.0, (0, 0), mono_fm)
    seen = analyse([Placement(mono, CENTRE + 300_000, 20.0)], CENTRE, 1.0, detectors=NAMES)
    assert _surest(seen) == Certainty.LIKELY


def test_noise_gives_nothing() -> None:
    assert _surest(analyse([], CENTRE, 2.0, detectors=NAMES)) == Certainty.UNKNOWN


def test_other_signals_are_not_broadcast() -> None:
    others = [g for g in generators().values() if g.type not in OWN and g.type != "radar-l"]
    others = [g for g in others if g.width_hz > 20_000]
    others += [MICROPHONE_PLAIN, *PLAIN]
    places = [Placement(g, CENTRE - 900_000 + 230_000 * i, 20.0) for i, g in enumerate(others[:8])]
    seen = analyse(places, CENTRE, 1.0, detectors=NAMES)
    assert len(seen) >= len(places)
    assert _surest(seen) < Certainty.MEASURED


def test_five_blocks_can_begin_at_any_offset_word() -> None:
    from airsweeper.detectors.broadcast import _aligned_blocks
    from airsweeper.synth.broadcast import _rds_bits

    bits = _rds_bits(8 * 26)
    for start in range(0, 4 * 26, 26):
        window = bits[start : start + 5 * 26].copy()
        longest, _, found = _aligned_blocks(window)
        assert (longest, len(found)) == (5, 5)
        window[47] ^= 1
        assert _aligned_blocks(window)[0] < 5


def test_short_cut_requires_a_checked_run() -> None:
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.broadcast import BroadcastFm
    from airsweeper.model import Candidate, Span

    reader = BroadcastFm()
    rng = np.random.default_rng(59)
    for kind in ("rds", "wfm"):
        g = generators()[kind]
        rate = int(g.rate_hz)
        wave = g.make(rng, 0.32)
        x = wave[rate // 20 : rate // 5]
        spans = (Span(0, len(x) / rate),)
        c = Candidate(0, CENTRE - 90000, CENTRE + 90000, CENTRE, 20, -30, 1, spans)
        assert reader.wants(c)
        for y, expected in [
            (x, kind == "rds"),
            (rng.permutation(x), False),
            (x[: rate // 10], False),
            (
                (x * np.exp(2j * np.pi * 30000 * np.arange(x.size) / rate)).astype(np.complex64),
                False,
            ),
        ]:
            ch = Channel(c, rate, y, (Span(0, len(y) / rate),), 0.001)
            hits = list(reader.examine(ch, Context(CENTRE, rate, len(y) / rate)))
            assert [h.type for h in hits] == (["rds"] if expected else [])
            if hits:
                assert hits[0].certainty == Certainty.DECODED
                assert int(hits[0].facts["rds_blocks"]) >= 5


def test_rds_extended_public_groups() -> None:
    from airsweeper.detectors.broadcast import metadata

    # 4A clock time with +60 minute local offset (MJD 60000, 12:30 UTC).
    mjd, hour, minute, half_hours = 60000, 12, 30, 2
    clock_b = (4 << 12) | ((mjd >> 15) & 3)
    clock_c = ((mjd & 0x7FFF) << 1) | (hour >> 4)
    clock_d = ((hour & 15) << 12) | (minute << 6) | half_hours
    # 3A ODA with AID CD46 and TMC system variant 0, location table 7.
    oda_b = (3 << 12) | 22
    oda_c = (0 << 14) | (7 << 6)
    oda_d = 0xCD46
    # 12A announced as RT+ ODA, carrying two content tags (11A is TMC ODA above).
    plus_oda_b = (3 << 12) | 24
    plus_b = (12 << 12) | 0x18 | 1
    plus_c = (5 << 7) | (1 << 1)
    plus_d = (4 << 11) | (10 << 5) | 2
    # 8A clear TMC alert with event code 101, extent 2 and location 0x1234.
    alert_b = (8 << 12) | 0x08
    alert_c = (2 << 11) | 101
    alert_d = 0x1234
    # 14A EON AFs, transmitter frequency, linkage, PTY/TA, PIN and broadcaster data.
    eon = 0xFADE
    groups = [
        (0xFACE, clock_b, clock_c, clock_d),
        (0xFACE, oda_b, oda_c, oda_d),
        (0xFACE, plus_oda_b, 0x0000, 0x4BD7),
        (0xFACE, plus_b, plus_c, plus_d),
        (0xFACE, alert_b, alert_c, alert_d),
        (0xFACE, (14 << 12) | 4, 0x0102, eon),
        (0xFACE, (14 << 12) | 5, 0x0003, eon),
        (0xFACE, (14 << 12) | 12, 0x8000 | 123, eon),
        (0xFACE, (14 << 12) | 13, (22 << 11) | 1, eon),
        (0xFACE, (14 << 12) | 14, (5 << 11) | (12 << 6) | 9, eon),
        (0xFACE, (14 << 12) | 15, 0xABCD, eon),
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    stamp = datetime(1858, 11, 17, tzinfo=UTC)
    from datetime import timedelta

    utc = (stamp + timedelta(days=mjd, hours=hour, minutes=minute)).isoformat()
    assert fields["ct_utc"] == utc and fields["lto_minutes"] == 60
    assert fields["ct_local"] == "2023-02-25T13:30:00+01:00"
    assert datetime.fromisoformat(fields["ct_local"]) == datetime.fromisoformat(fields["ct_utc"])
    assert fields["oda"] == [
        {"group": "11A", "aid": "CD46", "message": oda_c},
        {"group": "12A", "aid": "4BD7", "message": 0},
    ]
    assert fields["tmc_system"] == {
        "encrypted": False,
        "is_on_alt_freqs": False,
        "location_table": 7,
    }
    assert fields["rt_plus"] == [
        {
            "item_running": True,
            "item_toggle": 1,
            "tags": [
                {"content_type": 8, "start": 5, "length": 2},
                {"content_type": 4, "start": 10, "length": 3},
            ],
        }
    ]
    assert fields["tmc_alerts"] == [
        {
            "duration": 0,
            "diversion": False,
            "direction": "+",
            "extent": 2,
            "event_codes": [101],
            "location": 0x1234,
        }
    ]
    assert fields["eon"] == [
        {
            "pi": "FADE",
            "tp": False,
            "af_khz": [87600, 87700],
            "kilohertz": 87800,
            "has_linkage": True,
            "linkage_set": 123,
            "pty": 22,
            "ta": True,
            "pin": {"day": 5, "hour": 12, "minute": 9},
            "broadcaster_data": "ABCD",
        }
    ]


def test_oda_assignment_claiming_8a_suppresses_legacy_tmc() -> None:
    from airsweeper.detectors.broadcast import metadata

    # 3A announces 8A as an RT+ (AID 4BD7) ODA group; the following 8A group has
    # the shape of a legacy TMC alert and must not be published as one.
    groups = [
        (0xFACE, 0x3010, 0x0000, 0x4BD7),
        (0xFACE, 0x8009, 0x0282, 0x2142),
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert fields["oda"] == [{"group": "8A", "aid": "4BD7", "message": 0}]
    assert "tmc_alerts" not in fields
    assert "tmc_system" not in fields


def test_legacy_8a_tmc_decodes_without_oda_claim() -> None:
    from airsweeper.detectors.broadcast import metadata

    groups = [(0xFACE, 0x8009, 0x0282, 0x2142)]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert "oda" not in fields
    assert fields["tmc_alerts"] == [
        {
            "duration": 1,
            "diversion": False,
            "direction": "+",
            "extent": 0,
            "event_codes": [0x282],
            "location": 0x2142,
        }
    ]


def test_announced_tmc_oda_group_decodes_alerts() -> None:
    from airsweeper.detectors.broadcast import metadata

    # 3A announces 11A as RDS-TMC (AID CD46 or CD47, location table 7); its
    # user-group payload carries a clear alert dispatched through that group.
    for aid in (0xCD46, 0xCD47):
        groups = [
            (0xFACE, (3 << 12) | 22, 7 << 6, aid),
            (0xFACE, (11 << 12) | 0x09, 0x0282, 0x2142),
        ]
        fields = metadata(
            list(enumerate(value for group in groups for value in group)), public_fields=True
        )
        assert fields["oda"] == [{"group": "11A", "aid": f"{aid:04X}", "message": 7 << 6}]
        assert fields["tmc_system"] == {
            "encrypted": False,
            "is_on_alt_freqs": False,
            "location_table": 7,
        }
        assert fields["tmc_alerts"] == [
            {
                "duration": 1,
                "diversion": False,
                "direction": "+",
                "extent": 0,
                "event_codes": [0x282],
                "location": 0x2142,
            }
        ]


def test_announced_tmc_oda_group_keeps_unassigned_8a_fallback() -> None:
    from airsweeper.detectors.broadcast import metadata

    # 11A is announced for TMC while 8A stays unassigned and still decodes as
    # the legacy TMC user group.
    groups = [
        (0xFACE, (3 << 12) | 22, 7 << 6, 0xCD46),
        (0xFACE, (8 << 12) | 0x09, 0x0282, 0x2142),
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert fields["oda"] == [{"group": "11A", "aid": "CD46", "message": 7 << 6}]
    assert fields["tmc_alerts"] == [
        {
            "duration": 1,
            "diversion": False,
            "direction": "+",
            "extent": 0,
            "event_codes": [0x282],
            "location": 0x2142,
        }
    ]


def test_rt_plus_uses_announced_oda_group() -> None:
    from airsweeper.detectors.broadcast import metadata

    # 3A announces 13A as RT+ (AID 4BD7); its payload carries two content tags.
    groups = [
        (0xFACE, (3 << 12) | 26, 0x0000, 0x4BD7),
        (0xFACE, (13 << 12) | 0x18 | 1, (5 << 7) | (1 << 1), (4 << 11) | (10 << 5) | 2),
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert fields["oda"] == [{"group": "13A", "aid": "4BD7", "message": 0}]
    assert fields["rt_plus"] == [
        {
            "item_running": True,
            "item_toggle": 1,
            "tags": [
                {"content_type": 8, "start": 5, "length": 2},
                {"content_type": 4, "start": 10, "length": 3},
            ],
        }
    ]
    assert "tmc_alerts" not in fields and "tmc_system" not in fields


def test_unassigned_11a_does_not_fabricate_rt_plus_when_announced_on_13a() -> None:
    from airsweeper.detectors.broadcast import metadata

    groups = [
        (0xFACE, (3 << 12) | 26, 0x0000, 0x4BD7),
        (0xFACE, (11 << 12) | 0x18 | 1, (5 << 7) | (1 << 1), (4 << 11) | (10 << 5) | 2),
    ]
    fields = metadata(
        list(enumerate(value for group in groups for value in group)), public_fields=True
    )
    assert fields["oda"] == [{"group": "13A", "aid": "4BD7", "message": 0}]
    assert "rt_plus" not in fields


def test_announced_11a_and_12a_rt_plus_groups_still_decode() -> None:
    from airsweeper.detectors.broadcast import metadata

    plus_c = (5 << 7) | (1 << 1)
    plus_d = (4 << 11) | (10 << 5) | 2
    for group_number, name in ((11, "11A"), (12, "12A")):
        groups = [
            (0xFACE, (3 << 12) | (group_number * 2), 0x0000, 0x4BD7),
            (0xFACE, (group_number << 12) | 0x18 | 1, plus_c, plus_d),
        ]
        fields = metadata(
            list(enumerate(value for group in groups for value in group)), public_fields=True
        )
        assert fields["oda"] == [{"group": name, "aid": "4BD7", "message": 0}]
        assert fields["rt_plus"] == [
            {
                "item_running": True,
                "item_toggle": 1,
                "tags": [
                    {"content_type": 8, "start": 5, "length": 2},
                    {"content_type": 4, "start": 10, "length": 3},
                ],
            }
        ]


def test_rds2_streams_decode_type_c_groups(monkeypatch) -> None:
    from airsweeper.detectors.broadcast import rds2_streams
    from airsweeper.synth import broadcast as synth_broadcast
    from airsweeper.synth.base import bits_of, crc

    groups = [((1 << 14) | (5 << 8) | 0x41, 0x1234, 0x5678, 0x9ABC)] * 6

    def type_c_bits(count):
        out = []
        for a, b, c, d in groups:
            for value, offset in zip(
                (a, b, c, d),
                (
                    synth_broadcast.OFFSETS[0],
                    synth_broadcast.OFFSETS[1],
                    0x350,
                    synth_broadcast.OFFSETS[3],
                ),
                strict=True,
            ):
                data = bits_of(value, 16)
                check = crc(data, synth_broadcast.CHECK_POLYNOMIAL, 10) ^ offset
                out.append(np.concatenate((data, bits_of(check, 10))))
        bits = np.concatenate(out)
        while bits.size < count:
            bits = np.concatenate((bits, bits))
        return bits[:count]

    monkeypatch.setattr(synth_broadcast, "_rds_bits", type_c_bits)
    rds = synth_broadcast._rds(2.0)
    t = np.arange(rds.size) / synth_broadcast.RATE
    multiplex = sum(rds * np.cos(2 * np.pi * hz * t) for hz in (66500.0, 71250.0, 76000.0))
    iq = fm(multiplex, synth_broadcast.RATE)
    rows = rds2_streams(iq, int(synth_broadcast.RATE))
    assert {row["stream"] for row in rows} == {1, 2, 3}
    assert all(
        row["fid"] == 1 and row["channel"] == 5 and row["app_data"] == "41123456789abc"
        for row in rows
    )


def test_rds_at_128k_decodes_ordinary_rds_and_skips_rds2(monkeypatch):
    from scipy.signal import resample_poly

    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.broadcast import BroadcastFm, RdsChecks, Service, rds2_streams
    from airsweeper.model import Candidate, Span

    iq, rate = _service_signal(monkeypatch)
    narrow = resample_poly(iq, 4, 15).astype(np.complex64)
    assert narrow.size == 256_000
    rate = 128_000
    spans = (Span(0, narrow.size / rate),)
    candidate = Candidate(0, CENTRE - 90_000, CENTRE + 90_000, CENTRE, 20, -30, 1, spans)
    channel = Channel(candidate, rate, narrow, spans, 0.001)
    service: Service = {}
    checks = RdsChecks()
    evidence = list(
        BroadcastFm().examine(
            channel, Context(CENTRE, rate, narrow.size / rate), service=service, checks=checks
        )
    )
    assert any(item.type == "rds" and item.certainty == Certainty.DECODED for item in evidence)
    assert service["pi"] == "FACE" and service["station"] == "TEST FM1"
    assert service["af_khz"] == [87600] and "rds2" not in service
    assert checks.counts and checks.counts[0] >= 5
    assert rds2_streams(narrow, rate) == []


def test_rt_plus_content_type_extraction() -> None:
    from airsweeper.detectors.broadcast import _rt_plus

    # Second tag alone: C bit 0 is 0, D bits 15-11 encode content type 1.
    assert _rt_plus(0, 0, 0x0800) == {
        "item_running": False,
        "item_toggle": 0,
        "tags": [{"content_type": 1, "start": 0, "length": 1}],
    }
    first = {"content_type": 8, "start": 5, "length": 2}
    first_c = (5 << 7) | (1 << 1)
    assert _rt_plus(1, first_c, None)["tags"] == [first]
    assert _rt_plus(1, first_c, 0)["tags"] == [first]
    # Two tags: first type 8, second type 42 from C bit 0 and D bits 15-11.
    two_c = (5 << 7) | (2 << 1) | 1
    two_d = (10 << 11) | (10 << 5) | 2
    assert _rt_plus(1, two_c, two_d)["tags"] == [
        {"content_type": 8, "start": 5, "length": 3},
        {"content_type": 42, "start": 10, "length": 3},
    ]


def test_rds_clock_local_offset_keeps_instant() -> None:
    from datetime import UTC, datetime, timedelta

    from airsweeper.detectors.broadcast import metadata

    mjd = 60000
    stamp = datetime(1858, 11, 17, tzinfo=UTC) + timedelta(days=mjd, hours=12, minutes=30)
    for half_hours, negative, offset_minutes in ((2, False, 60), (1, True, -30)):
        b = (4 << 12) | ((mjd >> 15) & 3)
        c = ((mjd & 0x7FFF) << 1) | (12 >> 4)
        d = ((12 & 15) << 12) | (30 << 6) | half_hours | (0x20 if negative else 0)
        fields = metadata([(0, 0xFACE), (1, b), (2, c), (3, d)], public_fields=True)
        utc_value = datetime.fromisoformat(fields["ct_utc"])
        local_value = datetime.fromisoformat(fields["ct_local"])
        assert utc_value == local_value == stamp
        assert local_value.utcoffset() == timedelta(minutes=offset_minutes)
        assert fields["ct_local"].endswith("+01:00" if offset_minutes > 0 else "-00:30")
