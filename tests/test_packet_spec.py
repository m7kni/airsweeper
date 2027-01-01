"""One invented frame layout through both readers. No capture or payload is kept."""

import numpy as np
import pytest

from airsweeper import listen_pulses
from airsweeper.channel import Channel
from airsweeper.detectors import burst_formats
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.packet_spec import PacketTrials, parse_packet_spec
from airsweeper.synth.burst_formats import framed
from airsweeper.synth.pulses import fsk
from airsweeper.synth.scene import mix

SPEC = """
version = 1
format = "2-fsk-length-u8"
baud = 30000
deviation_hz = [14000, 26000]
max_offset_hz = 8000
burst_symbols = [265, 340]
preamble_symbols = [58, 70]
missed_transitions = 2
sync = "0abc"
lengths = [25, 28]
tail_tolerance_bits = 5
"""


@pytest.mark.parametrize(
    "invalid",
    [
        "version = true",
        "format = 'ook'",
        "baud = 0",
        "deviation_hz = [15000, 10000]",
        "max_offset_hz = 1.5",
        "burst_symbols = [265, 300]",
        "preamble_symbols = [60]",
        "missed_transitions = 58",
        "sync = 'abc'",
        "sync = 'gggg'",
        "lengths = []",
        "lengths = [256]",
        "tail_tolerance_bits = 8",
        "certainty = 'decoded'",
        "crc = 'unchecked'",
        "facts = ['address']",
    ],
)
def test_reject_unsupported_or_inconsistent_rules(invalid: str) -> None:
    key = invalid.split()[0]
    lines = [line for line in SPEC.splitlines() if not line.startswith(key + " =")]
    with pytest.raises(ValueError, match=key):
        parse_packet_spec("\n".join([*lines, invalid]))


def test_missing_sync_is_not_a_wildcard() -> None:
    with pytest.raises(ValueError, match="sync"):
        parse_packet_spec(SPEC.replace('sync = "0abc"', ""))


def test_readers_use_same_local_spec(tmp_path, monkeypatch) -> None:
    path = tmp_path / "test.toml"
    path.write_text(SPEC, encoding="utf-8")
    spec = parse_packet_spec(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(burst_formats, "LENGTH_FSK", spec)
    rate = 240000
    spans = (Span(0, 1),)
    candidate = Candidate(0, -37500, 37500, 0, 20, -30, 1, spans)
    for sync, extra in [(0x0ABC, 0), (0x0ABD, 0), (0x0ABC, 2)]:
        iq = framed(np.random.default_rng(19), 1, sync=sync, extra=extra)
        channel = Channel(candidate, rate, iq, spans, 0.0001)
        hits = list(burst_formats.BurstFormats().examine(channel, Context(0, rate, 1)))
        rows = list(listen_pulses.read(iq, rate, "fsk-30000"))
        if sync != 0x0ABC or extra:
            assert not hits and not rows
            continue
        assert [(hit.type, hit.certainty) for hit in hits] == [
            ("fsk-length-30k", Certainty.MEASURED)
        ]
        assert not hits[0].facts and not hits[0].content
        assert rows
        for _, check, row in rows:
            assert check is None
            assert row == {
                "modulation": "2-FSK",
                "symbol_rate": 30000,
                "sync": "0ABC",
                "length": row["length"],
                "offset_hz": row["offset_hz"],
                "certainty": "measured",
            }
            assert row["length"] in (25, 28)
            assert abs(row["offset_hz"]) < 8000


def _read_both(iq, expected, *, recording_seconds=None):
    rate = 240000
    duration = len(iq) / rate
    spans = (Span(0, duration),)
    candidate = Candidate(0, -37500, 37500, 0, 20, -30, duration, spans)
    channel = Channel(candidate, rate, iq.astype(np.complex64), spans, 0.0001)
    trials = PacketTrials()
    context = Context(0, rate, recording_seconds or duration, packet_trials=trials)
    hits = list(burst_formats.BurstFormats().examine(channel, context))
    rows = list(listen_pulses.read(iq, rate, "fsk-30000"))
    assert [hit.type for hit in hits] == (["fsk-length-30k"] if expected else [])
    for hit in hits:
        assert hit.certainty == Certainty.MEASURED and not hit.facts and not hit.content
    assert [row["length"] for _, _, row in rows] == expected
    for _, check, row in rows:
        if check is None:
            assert row["certainty"] == "measured"
            assert set(row) == {
                "modulation",
                "symbol_rate",
                "sync",
                "length",
                "offset_hz",
                "certainty",
            }
            continue
        assert check == "CRC-8/MAXIM-DOW"
        assert set(row) == {
            "modulation",
            "symbol_rate",
            "sync",
            "length",
            "offset_hz",
            "frame_hex",
            "payload_hex",
        }
        frame = bytes.fromhex(row["frame_hex"])
        payload = bytes.fromhex(row["payload_hex"])
        assert len(frame) == row["length"] + 1
        assert frame[2:-1] == payload and len(payload) == row["length"] - 2
    return trials


@pytest.mark.parametrize(
    ("length", "options", "sizes", "total"),
    [
        (25, {"flip": 8}, [25], 1),  # first covered bit
        (25, {"flip": -9}, [25], 1),  # last covered bit
        (25, {"flip": -1}, [25], 1),  # check itself
        (25, {"truncate": 5}, [25], 0),  # within tolerance, check unavailable
        (28, {}, [], 0),  # actual size 25
        (26, {"size": 26}, [], 0),  # consistent but not permitted
    ],
)
def test_preserve_framing_but_count_only_complete_trials(length, options, sizes, total):
    iq, _ = fsk(np.random.default_rng(15), length, **options)
    trials = _read_both(iq, sizes)
    assert (trials.matches, trials.total) == (0, total)


def test_checked_readers_measure_repeats_and_distinct_packets_separately():
    rng = np.random.default_rng(17)
    first, _ = fsk(rng, 25, flip=0)  # the octet after length is outside the check
    second, _ = fsk(rng, 28, size=28)
    rows = _read_both(np.tile(first, 3), [25, 25, 25])
    assert rows.matches == 1
    checked = list(listen_pulses.read(np.tile(first, 3), 240000, "fsk-30000"))
    assert all(check == "CRC-8/MAXIM-DOW" for _, check, _ in checked)
    assert len({row["frame_hex"] for _, _, row in checked}) == 1
    assert _read_both(np.concatenate([first, second]), [25, 28]).matches == 2


def test_count_distinct_complete_trials_before_filtering_matches():
    trials = PacketTrials()
    good, _ = fsk(np.random.default_rng(8), 25)
    changed_header, _ = fsk(np.random.default_rng(8), 25, flip=1)
    bad, _ = fsk(np.random.default_rng(8), 25, flip=-1)
    short, _ = fsk(np.random.default_rng(9), 25, truncate=5)
    other, _ = fsk(np.random.default_rng(10), 28, size=28)
    for window in ([good, bad, short], [changed_header, bad, other]):
        iq = np.concatenate(window).astype(np.complex64)
        list(burst_formats.LENGTH_FSK.bursts(iq, 240000, trials=trials))
    assert (trials.matches, trials.total) == (2, 3)


@pytest.mark.parametrize(
    ("failures", "certainty"),
    [(2, Certainty.DECODED), (3, Certainty.MEASURED), (48, Certainty.MEASURED)],
)
def test_whole_channel_counts_foreign_packets_after_good_prefix(failures, certainty):
    # Three matches: P(X >= 3) is 5.93e-7 for five trials but 1.18e-6 for six.
    rng = np.random.default_rng(501)
    good = [fsk(rng, 25)[0] for _ in range(3)]
    bad = [fsk(rng, 25, flip=-1)[0] for _ in range(failures)]
    # Repeat a failure and replay the first match with an unprotected bit
    # changed in a later window. Neither adds a trial.
    replay, _ = fsk(np.random.default_rng(501), 25, flip=1)
    iq = np.concatenate([*good, np.zeros(240000), *bad, bad[0], replay]).astype(np.complex64)

    # Verify the complete recording in one pass, independently of windowing.
    # Four physical matches must give k/n = 3/5, 3/6 or 3/51, respectively.
    trials = PacketTrials()
    sizes = [size for _, _, size in burst_formats.LENGTH_FSK.bursts(iq, 240000, trials=trials)]
    assert sizes == [25] * (5 + failures)
    assert (trials.matches, trials.total) == (3, 3 + failures)

    # The windowed sweep can use the result only with complete coverage.
    full = _read_both(iq, sizes)
    assert (full.matches, full.total) == (trials.matches, trials.total)
    assert bool(full.confirmed_channels()) == (certainty == Certainty.DECODED)
    assert not _read_both(iq, sizes, recording_seconds=10).confirmed_channels()


def test_live_first_cut_is_not_a_whole_recording_even_when_elapsed_matches():
    from airsweeper.harvest.decode import registry

    rng = np.random.default_rng(651)
    iq = np.concatenate([fsk(rng, 25)[0] for _ in range(3)]).astype(np.complex64)
    rate = 240000
    elapsed = len(iq) / rate
    spans = (Span(0, elapsed),)
    candidate = Candidate(0, -37500, 37500, 0, 20, -30, elapsed, spans)
    channel = Channel(candidate, rate, iq, spans, 0.0001)
    # The live reader gets three context arguments. Elapsed time can look
    # exactly like a final duration, even with complete coverage so far.
    detector = registry()["burst-formats"]
    hits = list(detector.examine(channel, Context(0, rate, elapsed)))
    assert [(hit.type, hit.certainty) for hit in hits] == [("fsk-length-30k", Certainty.MEASURED)]
    assert _read_both(iq, [25] * 3).matches == 3


@pytest.mark.parametrize("loss", [{"gaps": ((18000, 50),)}, {"dropped": 50}])
def test_offline_known_sample_loss_prevents_promotion(tmp_path, monkeypatch, loss):
    from dataclasses import replace

    from airsweeper import candidates
    from airsweeper.examine import Examiner
    from airsweeper.sigmf import Reader
    from airsweeper.synth.scene import write_scene

    rng = np.random.default_rng(651)
    iq = mix([], 440000000, 240000, 1, rng)
    packets = np.concatenate([fsk(rng, 25)[0] for _ in range(3)])
    iq[24000 : 24000 + len(packets)] += 0.2 * packets
    meta = write_scene(tmp_path, "scene", iq, 440000000, 240000)
    spans = (Span(0, meta.seconds),)
    hz = meta.centre_hz
    candidate = Candidate(0, hz - 37500, hz + 37500, hz, 20, -30, 1, spans)
    monkeypatch.setattr(candidates, "find", lambda survey: [candidate])
    for source, expected in [
        (meta, Certainty.DECODED),
        (replace(meta, **loss), Certainty.MEASURED),
    ]:
        with Reader(tmp_path, source) as reader:
            examiner = Examiner(reader, only=["burst-formats"])
            (observed,) = examiner.run().observations
        assert observed.named.certainty == expected
        assert examiner.context.packet_trials is None


def test_unprotected_changes_and_window_copies_do_not_add_matches():
    copies = [fsk(np.random.default_rng(40), 25, flip=i)[0] for i in range(8)]
    other, _ = fsk(np.random.default_rng(41), 25)
    iq = np.concatenate([*copies, other])
    trials = _read_both(np.concatenate([iq, np.zeros(240000), iq]), [25] * 18)
    assert (trials.matches, trials.total) == (2, 2)


def test_only_complete_permitted_packets_count_across_the_whole_channel():
    rng = np.random.default_rng(611)
    groups = []
    for size in (25, 28, 25):
        good, _ = fsk(rng, size, size=size)
        incomplete, _ = fsk(rng, 25, truncate=5)
        forbidden, _ = fsk(rng, 26, size=26)
        groups.extend([good, incomplete, forbidden, np.zeros(240000)])
    # No single window has enough good packets. Counting the incomplete or
    # unsupported frames as trials would also put this above the threshold.
    trials = _read_both(np.concatenate(groups), [25, 25, 28, 25, 25, 25])
    assert (trials.matches, trials.total) == (3, 3)


def test_distinct_wrong_terminal_bytes_are_trials():
    # Vary only the check on one body. Three distinct misses must all count.
    good = [fsk(np.random.default_rng(i), 25)[0] for i in range(3)]
    bad = [fsk(np.random.default_rng(0), 25, flip=-i)[0] for i in (1, 2, 3)]
    trials = _read_both(np.concatenate([*good, *bad]), [25] * 6)
    assert (trials.matches, trials.total) == (3, 6)


@pytest.mark.parametrize("seed", range(16))
def test_checked_readers_noise(seed):
    # Keep the whole four-second channel, including both readers' window overlaps.
    _read_both(mix([], 0, 240000, 4, np.random.default_rng(seed)), [])


def test_checked_readers_across_windows():
    rng = np.random.default_rng(40)
    iq = mix([], 0, 240000, 4, rng)
    # Centre one burst on a window boundary and put the other in the last window.
    # Listening should not report the overlapping burst twice.
    for centre, size in [(240000, 25), (840000, 28)]:
        packet, _ = fsk(rng, size, size=size)
        start = centre - len(packet) // 2
        iq[start : start + len(packet)] += packet
    _read_both(iq, [25, 28])
