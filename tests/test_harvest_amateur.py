"""Generated recordings through the private harvest policy and database writer."""

import sqlite3
from contextlib import closing

import numpy as np
import pytest
from scipy import signal

from airsweeper.cli import main
from airsweeper.harvest import amateur_policy, parse
from airsweeper.synth import amateur
from airsweeper.synth.scene import write_scene

# These profiles returned text on generated, low-pass Gaussian noise.
NOISY = [
    "psk125r",
    "contestia-4-125",
    "contestia-4-250",
    "contestia-4-500",
    "contestia-4-1000",
    "contestia-4-2000",
    "contestia-8-125",
    "contestia-8-250",
    "contestia-8-500",
    "contestia-8-1000",
    "contestia-8-2000",
    "contestia-16-250",
    "contestia-16-2000",
    "contestia-32-1000",
    "contestia-64-2000",
    "dominoex4",
    "dominoex5",
    "dominoex8",
    "dominoex44",
    "dominoex88",
    "mfsk8",
    "mfsk16",
    "mfsk32",
    "mfsk11",
    "mfsk22",
    "mfsk64",
    "mfsk64l",
    "psk63",
    "psk63f",
    "psk125",
    "psk250",
    "psk500",
    "qpsk31",
    "qpsk63",
    "qpsk125",
    "qpsk250",
    "qpsk500",
    "thor4",
    "thor5",
    "thor8",
    "thor11",
    "thor16",
    "thor25",
    "thor32",
    "thor44",
    "thor56",
    "thor100",
    "throb1",
    "throb2",
    "throb4",
    "throbx1",
    "throbx2",
    "throbx4",
]


def _run(folder, hz, x, modes):
    write_scene(folder, "sample", x, hz, 48000)
    args = ["harvest", "--data", str(folder), "--retain", "--jobs", "1"]
    for mode in modes:
        args.extend(["--channel", f"{hz}:15000:listen-{mode}"])
    assert main([*args, str(folder)]) == 0
    return closing(sqlite3.connect(folder / "harvest.db"))


@pytest.mark.parametrize("seed", [2400, 2401, 2402, 2403])
def test_filtered_noise_does_not_reach_store(tmp_path, seed):
    assert len(set(NOISY)) == 53
    with _run(tmp_path, 144144000, amateur.filtered_noise(seed, 60), NOISY) as db:
        for table in ("observations", "messages", "calls"):
            assert db.execute(f"select count(*) from {table}").fetchone() == (0,)
        assert db.execute(
            "select state,count(*),json_extract(settings,'$.admission_reason') from harvest group by state"
        ).fetchall() == [("rejected", 53, "band-plan")]
        assert db.execute(
            "select refusal,sum(attempts) from amateur_rejections group by refusal"
        ).fetchall() == [("no-modulation", 53)]
        assert db.execute("select distinct state from interval_work").fetchall() == [("rejected",)]


def test_keyed_interval_inside_full_minute(tmp_path):
    rng = np.random.default_rng(1)
    x = amateur.filtered_noise(9, 60) * 0.005
    start = 37 * 48000
    tone = signal.resample_poly(amateur.repeater_ident(rng, 8), 4, 1)
    x[start : start + len(tone)] += 0.7 * tone
    with _run(tmp_path, 145662500, x, ["cw-fm"]) as db:
        [(offset, text, reason)] = db.execute(
            "select sample_offset,json_extract(fields,'$.decoded.text'),json_extract(fields,'$.admission_reason') from observations where protocol='cw-fm'"
        )
        assert 36.8 < offset / 48000 < 37.5 and "CQ" in text and reason == "band-plan"


def test_reason_is_mode_and_channel_specific():
    [request] = parse(["144144000:15000:listen-psk63:rsid"])
    assert request.reason == "rsid"
    for name in ("144144000:15000:listen-psk63:guess", "144144000:15000:pocsag:detector"):
        with pytest.raises(ValueError):
            parse([name])
    assert not amateur_policy.refusal("ft8", 28074000, "band-plan")
    assert amateur_policy.refusal("ft8", 28180000, "band-plan")
    assert not amateur_policy.refusal("psk63", 144144000, "manual")
    assert amateur_policy.refusal("psk63", 200000000, "rsid")
    assert not amateur_policy.refusal("psk63", 144144000, "rsid")
    assert amateur_policy.refusal("rtty", 144600000, "checked-frame")


@pytest.mark.parametrize(
    "hz",
    [
        1_850_000,
        3_600_000,
        5_358_000,
        7_074_000,
        10_120_000,
        14_074_000,
        18_100_000,
        21_074_000,
        24_915_000,
    ],
)
def test_hf_amateur_bands_allow_manual_cuts(hz):
    assert amateur_policy.refusal("js8", hz, "manual") is None
    assert amateur_policy.refusal("feldhell", hz, "manual") is None


@pytest.mark.parametrize(
    ("mode", "hz"),
    [
        ("js8", 7_078_000),
        ("js8", 14_078_000),
        ("feldhell", 7_040_000),
        ("feldhell", 14_063_000),
        ("atv-625-am", 2_400_000_000),
        ("atv-625-fm", 5_665_000_000),
        ("datv-dvbs-1000", 10_368_000_000),
    ],
)
def test_expanded_modes_and_television_dials(mode, hz):
    assert amateur_policy.refusal(mode, hz, "band-plan") is None


@pytest.mark.parametrize("hz", [2_400_000_000, 5_665_000_000, 10_368_000_000])
def test_microwave_atv_datv_bands(hz):
    assert amateur_policy.refusal("datv-dvbs-1000", hz, "detector") is None


def test_shifted_text_and_manual_fldigi_are_retained(tmp_path, monkeypatch):
    from airsweeper.harvest import decode, events, store
    from airsweeper.synth.scene import write_scene

    def always(meta, channel, mode, folder, path):
        yield (
            "observations",
            {
                "sample_offset": 0,
                "frequency_hz": meta.centre_hz,
                "mode": mode,
                "decoded": {"text": "GENERATED"},
            },
        )

    monkeypatch.setattr(events, "voice", always)
    for reason, hz in (("rsid", 144144000), ("manual", 7_078_000), ("manual", 14_078_000)):
        folder = tmp_path / f"{reason}-{hz}"
        folder.mkdir(mode=0o700)
        write_scene(folder, "noise", amateur.filtered_noise(2400, 3), hz, 48000)
        path = folder / "noise.sigmf-meta"
        with store.connect(folder, {}) as (db, run):
            [req] = parse([f"{hz}:15000:listen-psk63:{reason}"])
            work = store.claim(db, path, (req,), 0, False, False, folder, True, False)
            assert work
            result = decode.scan(work, None)
            assert not result[1]
            store.finish(db, run, work, *result)
            assert not db.execute("select 1 from amateur_rejections").fetchall()
            assert [
                tuple(row)
                for row in db.execute(
                    """select protocol, json_extract(fields,'$.decoded.text'),
                    json_extract(fields,'$.admission_reason') from observations"""
                )
            ] == [("psk63", "GENERATED", reason)]


@pytest.mark.parametrize("hz", [7_040_000, 14_063_000])
def test_hf_amateur_cuts_are_retained(tmp_path, monkeypatch, hz):
    from airsweeper.harvest import decode, events, store
    from airsweeper.synth.scene import write_scene

    def always(meta, channel, mode, folder, path):
        yield (
            "observations",
            {
                "sample_offset": 0,
                "frequency_hz": meta.centre_hz,
                "mode": mode,
                "decoded": {"text": "GENERATED"},
            },
        )

    monkeypatch.setattr(events, "voice", always)
    folder = tmp_path / str(hz)
    folder.mkdir(mode=0o700)
    write_scene(folder, "noise", amateur.filtered_noise(2400, 3), hz, 48000)
    path = folder / "noise.sigmf-meta"
    with store.connect(folder, {}) as (db, run):
        [req] = parse([f"{hz}:15000:listen-feldhell"])
        work = store.claim(db, path, (req,), 0, False, False, folder, True, False)
        assert work
        result = decode.scan(work, None)
        assert not result[1]
        store.finish(db, run, work, *result)
        assert not db.execute("select 1 from amateur_rejections").fetchall()
        assert [
            tuple(row)
            for row in db.execute(
                """select protocol, json_extract(fields,'$.decoded.text'),
                json_extract(fields,'$.admission_reason') from observations"""
            )
        ] == [("feldhell", "GENERATED", "band-plan")]
