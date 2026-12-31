"""Run the installed counts command with invented SigMF data, never an off-air capture."""

import json
import os
import shlex
import subprocess
import sys
from compression import zstd
from dataclasses import replace
from pathlib import Path

import numpy as np

from airsweeper.sigmf import write_meta
from airsweeper.synth import analogue, modes
from airsweeper.synth.dmr_data import packet
from airsweeper.synth.scene import mix, write_scene

RATE = 48_000
CENTRE = 444_022_000  # tuning of the invented recordings only
READER = "packet-dmr"


def _manifest(root: Path, *rows):
    path = root / "invented-manifest.json"
    path.write_text(json.dumps({"version": 1, "items": rows}), "utf-8")
    return path


def _command(action, root, path, *args, env=None):
    return subprocess.run(
        [sys.executable, "-m", "airsweeper.corpus", action, str(root), str(path), *args],
        cwd=root,
        env=env or dict(os.environ, TMPDIR=str(root)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _scene(root: Path):
    rng = np.random.default_rng(12)
    pulse = packet(rng, 7, confirmed=True)
    iq = mix([], CENTRE, RATE, 2, rng, noise_rms=0.005)
    first = RATE // 4
    iq[first : first + len(pulse)] += 0.5 * pulse
    write_scene(root, "invented-packet", iq, CENTRE, RATE)
    return {
        "recording": "invented-packet.sigmf-meta",
        "reader": READER,
        "hz": CENTRE,
        "width_hz": 15000,
    }


def test_check_counts_in_manifest_order_and_does_not_rebaseline(tmp_path):
    row = _scene(tmp_path)
    fail = row | {"reader": "invented-unavailable-reader", "expected": {"frames_passing": 0}}
    equal = row | {"expected": {"frames_passing": 1, "window_frames": 1, "checked_messages": 1}}
    lower = row | {"expected": {"frames_passing": 2}}
    higher = row | {"expected": {"frames_passing": 0}}
    tolerated = lower | {"tolerance": {"frames_passing": 1}}
    missing = row | {"recording": "invented-missing.sigmf-meta", "expected": {"frames_passing": 0}}
    uncovered = row | {"hz": CENTRE + RATE, "expected": {"frames_passing": 0}}
    write_scene(
        tmp_path,
        "invented-quiet",
        mix([], CENTRE, RATE, 2, np.random.default_rng(24)),
        CENTRE,
        RATE,
    )
    quiet = row | {"recording": "invented-quiet.sigmf-meta", "expected": {"frames_passing": 1}}
    path = _manifest(tmp_path, fail, equal, lower, higher, tolerated, missing, uncovered, quiet)
    before = path.read_bytes()
    original = set(tmp_path.iterdir())
    got = _command("check", tmp_path, path, "--jobs", "3")
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        (
            "1 failed\n"
            "2 ok frames_passing=1/1 window_frames=1/1 checked_messages=1/1\n"
            "3 different frames_passing=1/2\n"
            "4 different frames_passing=1/0\n"
            "5 ok frames_passing=1/2\n"
            "6 missing\n"
            "7 missing\n"
            "8 different frames_passing=0/1\n"
            "8 checked, 2 ok, 6 failed\n"
        ),
    )
    got = _command("check", tmp_path, path, "--reader", fail["reader"])
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "1 failed\n1 checked, 0 ok, 1 failed\n",
    )
    got = _command("check", tmp_path, path, "--reader", "invented-no-match")
    assert (got.returncode, got.stderr, got.stdout) == (1, "", "0 checked, 0 ok, 0 failed\n")
    assert path.read_bytes() == before
    assert set(tmp_path.iterdir()) == original


def test_update_only_changes_the_selected_baseline_and_keeps_reason(tmp_path):
    row = _scene(tmp_path) | {"expected": {"frames_passing": 2}, "tolerance": {"frames_passing": 0}}
    other = row | {"reader": "invented-unavailable-reader"}
    path = _manifest(tmp_path, other, row)
    before = path.read_bytes()
    reason = "invented private reason"
    got = _command("check", tmp_path, path, "--reader", READER)
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "2 different frames_passing=1/2\n1 checked, 0 ok, 1 failed\n",
    )
    got = _command("update", tmp_path, path, "1", "--reason", reason)
    assert (got.returncode, got.stderr, got.stdout) == (1, "", "1 failed\n")
    got = _command("update", tmp_path, path, "2", "--reason", "  ")
    assert (got.returncode, got.stderr, got.stdout) == (2, "invalid update\n", "")
    assert path.read_bytes() == before
    got = _command("update", tmp_path, path, "2", "--reason", reason)
    assert (got.returncode, got.stderr, got.stdout) == (0, "", "2 updated frames_passing=1/2\n")
    expected = {"frames_passing": 1}
    assert json.loads(path.read_bytes()) == {
        "version": 1,
        "items": [other, row | {"expected": expected}],
        "updates": [{"item": 2, "before": row["expected"], "after": expected, "reason": reason}],
    }
    assert path.stat().st_mode & 0o777 == 0o600
    got = _command("check", tmp_path, path, "--reader", READER)
    assert (got.returncode, got.stderr, got.stdout) == (
        0,
        "",
        "2 ok frames_passing=1/1\n1 checked, 1 ok, 0 failed\n",
    )


def test_compare_calls_and_duration_from_real_reader(tmp_path):
    iq = analogue.nfm(np.random.default_rng(2), 2)
    write_scene(tmp_path, "invented-call", iq, CENTRE, RATE)
    row = {
        "recording": "invented-call.sigmf-meta",
        "reader": "nfm",
        "engine": "listen",
        "hz": CENTRE,
        "expected": {"calls": 1, "call_seconds": 2.3},
    }
    path = _manifest(tmp_path, row | {"tolerance": {"call_seconds": 0.3}}, row)
    got = _command("check", tmp_path, path, "--jobs", "2")
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        (
            "1 ok calls=1/1 call_seconds=2.0/2.3\n"
            "2 different calls=1/1 call_seconds=2.0/2.3\n2 checked, 1 ok, 1 failed\n"
        ),
    )


def test_listen_corpus_uses_reader_metadata(tmp_path):
    root = tmp_path / "invented-recordings"
    root.mkdir()
    iq = analogue.nfm(np.random.default_rng(2), 2)
    listen = {"reader": "nfm", "engine": "listen", "hz": CENTRE}

    def recording(name):
        meta = write_scene(root, name, iq, CENTRE, RATE)
        header = root / f"{name}.sigmf-meta"
        return header, root / meta.file, json.loads(header.read_text("utf-8"))

    named, data, doc = recording("invented-named-dataset")
    renamed = data.rename(root / "invented-samples.raw")
    del doc["global"]["airsweeper:file"]
    doc["global"]["core:dataset"] = renamed.name
    named.write_text(json.dumps(doc), "utf-8")

    retuned, _, doc = recording("invented-retuned")
    doc["captures"].append({"core:sample_start": RATE, "core:frequency": CENTRE + RATE})
    retuned.write_text(json.dumps(doc), "utf-8")

    escaped, fallback, doc = recording("invented-unconfined")
    outside = tmp_path / "invented-outside.raw"
    outside.write_bytes(fallback.read_bytes())
    (root / "invented-alias.raw").symlink_to(outside)
    del doc["global"]["airsweeper:file"]
    doc["global"]["core:dataset"] = "invented-alias.raw"
    escaped.write_text(json.dumps(doc), "utf-8")

    path = _manifest(
        root,
        listen | {"recording": named.name, "expected": {"calls": 1, "call_seconds": 2.0}},
        listen | {"recording": retuned.name, "expected": {"calls": 1, "call_seconds": 1.0}},
        listen | {"recording": escaped.name, "expected": {"calls": 1}},
    )
    got = _command("check", root, path)
    first, second, third, summary = got.stdout.splitlines()
    assert first == "1 ok calls=1/1 call_seconds=2.0/2.0"
    assert second == "2 ok calls=1/1 call_seconds=1.0/1.0"
    assert third == "3 failed"
    assert (got.returncode, got.stderr, summary) == (1, "", "3 checked, 2 ok, 1 failed")


def test_survey_counts_invented_mode_s_frames(tmp_path):
    rate = 8_000_000
    hz = 1_090_000_000
    iq = mix([], hz, rate, 0.4, np.random.default_rng(3), noise_rms=0.005)
    pulses = modes._pulses(modes._acquisition(0xF00001))
    for milliseconds in (11, 35, 86, 144, 179):
        start = milliseconds * rate // 1000
        iq[start : start + len(pulses)] += 0.5 * pulses
    write_scene(tmp_path, "invented-transponder", iq, hz, rate)
    path = _manifest(
        tmp_path,
        {
            "recording": "invented-transponder.sigmf-meta",
            "reader": "mode-s",
            "expected": {"frames_passing": 5},
        },
    )
    got = _command("check", tmp_path, path)
    assert (got.returncode, got.stderr, got.stdout) == (
        0,
        "",
        "1 ok frames_passing=5/5\n1 checked, 1 ok, 0 failed\n",
    )


def test_survey_counts_overlapping_mode_s_findings_once(tmp_path):
    rate, hz = 8_000_000, 1_090_000_000
    rng = np.random.default_rng(3)
    iq = mix([], hz, rate, 0.8, rng, noise_rms=0.005)
    all_call = modes._pulses(modes._acquisition(0xF00001))
    squitter = modes._pulses(modes._squitter(rng, 0xF00001))
    # Both findings describe the first five frames. The gap makes the last
    # four frames a distinct Mode S observation, which still needs counting.
    for ms, frame in [
        (11, squitter),
        (35, squitter),
        (86, squitter),
        (144, all_call),
        (179, all_call),
        (411, all_call),
        (435, all_call),
        (486, all_call),
        (544, all_call),
    ]:
        start = ms * rate // 1000
        iq[start : start + len(frame)] += 0.5 * frame
    name = "invented-separated-transponders"
    meta = write_scene(tmp_path, name, iq, hz, rate)
    meta = replace(meta, gaps=((2 * rate // 5, rate // 10),), dropped=rate // 10)
    write_meta(tmp_path, meta)
    packed = replace(meta, name="invented-packed", file="invented-packed.sigmf-data.zst")
    (tmp_path / packed.file).write_bytes(zstd.compress((tmp_path / meta.file).read_bytes()))
    write_meta(tmp_path, packed)
    row = {"reader": "mode-s", "expected": {"frames_passing": 9}}
    path = _manifest(
        tmp_path,
        row | {"recording": name + ".sigmf-meta"},
        row | {"recording": packed.name + ".sigmf-meta"},
    )
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    got = _command("check", tmp_path, path)
    plain_item, packed_item, summary = got.stdout.splitlines()
    assert plain_item == "1 ok frames_passing=9/9"
    assert packed_item == "2 ok frames_passing=9/9"
    assert (got.returncode, got.stderr, summary) == (0, "", "2 checked, 2 ok, 0 failed")
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_survey_rejects_invalid_unindexed_mode_s_streams(tmp_path):
    root = tmp_path / "invented-recordings"
    root.mkdir()
    rate, hz = 8_000_000, 1_090_000_000
    iq = np.zeros(rate // 20, np.complex64)
    meta = write_scene(root, "invented-quiet", iq, hz, rate)
    plain = (root / meta.file).read_bytes()
    packed = zstd.compress(plain, options={zstd.CompressionParameter.checksum_flag: 1})
    outside = tmp_path / "invented-outside.sigmf-data.zst"
    outside.write_bytes(packed)
    row = {"reader": "mode-s", "expected": {"frames_passing": 0}}
    rows = []
    for name, payload in (
        ("invented-truncated", packed[:-1]),
        ("invented-oversized", packed + zstd.compress(plain)),
        ("invented-escaped", None),
        ("invented-uncovered", packed[:-1]),
    ):
        cut = replace(meta, name=name, file=name + ".sigmf-data.zst")
        if name == "invented-uncovered":
            cut = replace(cut, centre_hz=hz + rate)
        data = root / cut.file
        if payload is None:
            data.symlink_to(outside)
        else:
            data.write_bytes(payload)
        write_meta(root, cut)
        rows.append(row | {"recording": name + ".sigmf-meta"})
    path = _manifest(root, *rows)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    got = _command("check", root, path)
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "1 failed\n2 failed\n3 failed\n4 missing\n4 checked, 0 ok, 4 failed\n",
    )
    assert (root / "invented-escaped.sigmf-data.zst").is_symlink()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert not list(root.glob("airsweeper-counts-*"))


def test_decoder_failure_is_not_an_empty_result_or_a_diagnostic(tmp_path):
    row = _scene(tmp_path)
    marker = tmp_path / "invented-decoder-ran"
    decoder = tmp_path / "acarsdec"
    decoder.write_text(
        '#!/bin/sh\nfor arg do\n  if [ "$arg" = -V ]; then echo "acarsdec 4.7"; exit; fi\ndone\n'
        f"printf invoked > {shlex.quote(str(marker))}\n"
        'echo "invented message payload and identity"\n'
        'echo "invented path and tuning" >&2\nexit 7\n',
        "utf-8",
    )
    decoder.chmod(0o700)
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}", TMPDIR=str(tmp_path))
    path = _manifest(
        tmp_path,
        {
            "recording": row["recording"],
            "reader": "acarsdec",
            "engine": "listen",
            "hz": CENTRE,
            "expected": {"checked_messages": 0},
        },
    )
    got = _command("check", tmp_path, path, env=env)
    assert marker.read_text("utf-8") == "invoked"
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "1 failed\n1 checked, 0 ok, 1 failed\n",
    )
    decoder.write_text('#!/bin/sh\necho "invented slow reader output" >&2\nsleep 8\n', "utf-8")
    got = _command("check", tmp_path, path, "--timeout", "1", env=env)
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "1 timeout\n1 checked, 0 ok, 1 failed\n",
    )
    assert not list(tmp_path.glob("airsweeper-counts-*"))


def test_diagnostics_never_echo_private_values(tmp_path):
    root = tmp_path / "invented-recordings"
    root.mkdir()
    row = _scene(root) | {"expected": {"frames_passing": 1}}
    corrupt = root / "invented-corrupted.sigmf-meta"
    corrupt.write_text("invented private payload", "utf-8")
    samples = next(root.glob("*.sigmf-data"))
    escaped = tmp_path / "invented-escaped.sigmf-data"
    samples.rename(escaped)
    samples.symlink_to(escaped)
    survey = {"reader": "mode-s", "recording": row["recording"], "expected": {"frames_passing": 0}}
    path = _manifest(
        root,
        row | {"recording": corrupt.name},
        row,
        survey,
        row | {"tolerance": {"invented-field": 0}},
    )
    got = _command("check", root, path)
    assert (got.returncode, got.stderr, got.stdout) == (
        1,
        "",
        "1 failed\n2 failed\n3 failed\n4 invalid\n4 checked, 0 ok, 4 failed\n",
    )
    got = _command("check", root, path, "--jobs", "invented-argument")
    assert (got.returncode, got.stderr, got.stdout) == (2, "invalid arguments; see help\n", "")
    got = _command("invented-action", root, path)
    assert (got.returncode, got.stderr, got.stdout) == (2, "invalid arguments; see help\n", "")
    path.write_text("invented private manifest text", "utf-8")
    got = _command("check", root, path)
    assert (got.returncode, got.stderr, got.stdout) == (2, "invalid corpus or manifest\n", "")
