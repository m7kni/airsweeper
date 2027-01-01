"""Exercise the reference check offline with invented telemetry and a mock origin."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np

from airsweeper.sigmf import read_meta, write_meta
from airsweeper.synth import analogue, modes, srd
from airsweeper.synth.dmr_data import packet
from airsweeper.synth.scene import mix, write_scene
from tools import reference_iq


class Reply(io.BytesIO):
    status = 200


class ReferenceCheck(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=folder))
        self.manifest = Path(folder) / "private-marker.toml"
        self.origin = self.enterContext(patch("http.client.HTTPSConnection")).return_value
        signal = srd.telemetry_series(np.random.default_rng(7), 0.3)
        values = signal.astype(np.complex64).view(np.float32)
        self.data = np.rint(values * 100 + 127.5).astype(np.uint8).tobytes()
        self.origin.getresponse.side_effect = lambda: Reply(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.row = f'''[[sample]]
url = "https://raw.githubusercontent.com/merbanan/rtl_433_tests/{"a" * 40}/tests/example/tone.cu8"
sha256 = "{self.digest}"
licence = "Invented example"
reader = "telemetry-crc8"
rate = 387240
expected = 1
'''
        self.manifest.write_text(self.row)

    def check(self, expected):
        logs = io.StringIO()
        with redirect_stdout(logs), redirect_stderr(logs):
            result = reference_iq.main(self.manifest)
        output = logs.getvalue()
        self.assertEqual(result, expected, output)
        for private in ("private-marker", self.digest, "https:", "tone.cu8", "Invented example"):
            self.assertNotIn(private, output)
        return output

    def test_each_count_must_match(self):
        second = self.data + bytes([128, 128])
        other = self.row.replace("tone", "other").replace(
            self.digest, hashlib.sha256(second).hexdigest()
        )
        for expected, status in ((1, 0), (2, 1)):
            with self.subTest(expected=expected):
                self.origin.getresponse.side_effect = [Reply(self.data), Reply(second)]
                self.manifest.write_text(
                    self.row + other.replace("expected = 1", f"expected = {expected}")
                )
                self.assertEqual(
                    self.check(status).splitlines(),
                    [
                        "Sample 1: telemetry-crc8 events: 1, expected 1",
                        f"Sample 2: telemetry-crc8 events: 1, expected {expected}",
                        (
                            "2 checked, 2 passed, 0 failed"
                            if expected == 1
                            else "2 checked, 1 passed, 1 failed"
                        ),
                    ],
                )

    def test_cold_warm_and_corrupt(self):
        self.assertIn("telemetry-crc8 events: 1", self.check(0))
        self.origin.request.assert_called_once_with(
            "GET", f"/merbanan/rtl_433_tests/{'a' * 40}/tests/example/tone.cu8"
        )
        (cached,) = self.manifest.parent.rglob(self.digest)
        self.assertEqual(cached.read_bytes(), self.data)
        self.assertEqual(cached.parent.name, hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.assertEqual(cached.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(cached.stat().st_mode & 0o777, 0o600)
        self.origin.getresponse.side_effect = OSError("private-marker")
        self.check(0)
        cached.write_bytes(self.data[::-1])
        self.check(1)
        cached.unlink()
        cached.symlink_to(self.manifest)
        self.check(1)
        self.assertEqual(self.origin.request.call_count, 1)

    def test_download_failure_never_populates_cache(self):
        denied = Reply(self.data)
        denied.status = 403
        self.origin.getresponse.side_effect = [
            OSError("private-marker"),
            denied,
            Reply(self.data[::-1]),
        ]
        for _ in range(3):
            self.check(1)
            self.assertFalse(list(self.manifest.parent.rglob(self.digest)))

    def test_no_fetch_on_missing_or_invalid_manifest(self):
        self.manifest.unlink()
        self.check(1)
        for raw in (
            "sample = []",
            self.row * 2,
            self.row.replace("a" * 40, "main"),
            self.row.replace("raw.githubusercontent.com", "example.invalid"),
            self.row.replace("telemetry-crc8", "not-a-reader"),
            self.row.replace("expected = 1", "expected = true"),
            self.row.replace("Invented example", ""),
            self.row.replace(self.digest, "abc"),
        ):
            self.manifest.write_text(raw)
            self.check(1)
        self.origin.request.assert_not_called()

    def test_missing_tool(self):
        self.manifest.write_text(self.row.replace("telemetry-crc8", "sensor-rtl433"))
        with patch.dict(os.environ, PATH=""):
            self.assertIn("sensor-rtl433 failed", self.check(1))

    def test_reader_error(self):
        with patch("airsweeper.listen_sensors.read", side_effect=ValueError("private-marker")):
            self.assertIn("telemetry-crc8 failed", self.check(1))


class GoldenIq(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.root / "private-marker.toml"

    def run_check(self, manifest=None):
        logs = io.StringIO()
        with redirect_stdout(logs), redirect_stderr(logs):
            result = reference_iq.main(manifest or self.manifest)
        return result, logs.getvalue()

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def telemetry(self, folder=None, name="telemetry", seconds=0.3, offset_hz=0):
        folder = folder or self.root
        rate = 387_240
        signal = srd.telemetry_series(np.random.default_rng(7), seconds)
        if offset_hz:
            turns = offset_hz * np.arange(signal.size) / rate
            signal = (signal * np.exp(2j * np.pi * turns)).astype(np.complex64)
        write_scene(folder, name, signal, 433_916_000, rate, radio="invented-radio")
        return folder / f"{name}.sigmf-meta"

    def test_local_validation_rejects_checkout_paths_hash_and_unknown_reader(self):
        checkout = self.root / "invented-checkout"
        checkout.mkdir()
        meta = self.telemetry(checkout)
        data = meta.with_name("telemetry.sigmf-data")
        digest = self.digest(data)
        outside = self.root / "private"
        outside.mkdir()
        local = self.telemetry(outside)
        local_digest = self.digest(local.with_name("telemetry.sigmf-data"))
        with patch.object(reference_iq, "ROOT", checkout):
            self.manifest.write_text(
                f'[[sample]]\npath = "invented-checkout/telemetry.sigmf-meta"\n'
                f'sha256 = "{digest}"\nreader = "telemetry-crc8"\nmin_measured = 1\n'
            )
            result, output = self.run_check()
            self.assertEqual(result, 1, output)
            (checkout / "inside.toml").write_text(
                f'[[sample]]\npath = "telemetry.sigmf-meta"\n'
                f'sha256 = "{digest}"\nreader = "telemetry-crc8"\nmin_measured = 1\n'
            )
            result, output = self.run_check(checkout / "inside.toml")
            self.assertEqual(result, 1, output)
        self.manifest.write_text(
            f'[[sample]]\npath = "private/telemetry.sigmf-meta"\n'
            f'sha256 = "{local_digest}"\nreader = "not-a-reader"\nmin_measured = 1\n'
        )
        result, output = self.run_check()
        self.assertEqual(result, 1, output)
        self.assertNotIn("not-a-reader", output)
        self.manifest.write_text(
            f'[[sample]]\npath = "private/telemetry.sigmf-meta"\n'
            f'sha256 = "{"0" * 64}"\nreader = "telemetry-crc8"\nmin_measured = 1\n'
        )
        result, output = self.run_check()
        self.assertEqual(result, 1, output)
        self.assertIn("verification failed", output)
        self.assertNotIn("private", output)
        self.assertNotIn(local_digest, output)

    def test_local_detector_invariants_and_redaction(self):
        rate, hz = 8_000_000, 1_090_000_000
        iq = mix([], hz, rate, 0.4, np.random.default_rng(3), noise_rms=0.005)
        pulses = modes._pulses(modes._acquisition(0xF00001))
        for milliseconds in (11, 35, 86, 144, 179):
            start = milliseconds * rate // 1000
            iq[start : start + len(pulses)] += 0.5 * pulses
        write_scene(self.root, "invented-transponder", iq, hz, rate)
        digest = self.digest(self.root / "invented-transponder.sigmf-data")
        self.manifest.write_text(
            f'[[sample]]\npath = "invented-transponder.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "modes"\n'
            'expected_types = ["mode-s"]\nmin_checked = 1\nmin_measured = 1\n'
            'certainty = "decoded"\nfields = ["frames", "carries"]\n'
        )
        result, output = self.run_check()
        self.assertEqual(
            (result, output.splitlines()),
            (
                0,
                [
                    "Sample 1: modes ok checked=1 measured=1",
                    "1 checked, 1 passed, 0 failed",
                ],
            ),
        )
        self.assertNotIn("F00001", output)
        self.assertNotIn("5df0000163d7dd", output)
        self.manifest.write_text(
            f'[[sample]]\npath = "invented-transponder.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "modes"\nexpected_types = ["not-a-type"]\n'
        )
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn("Sample 1: modes failed", output)
        self.assertNotIn("not-a-type", output)

    def test_local_harvest_reader_redacts_text_identities_and_hex(self):
        rate, centre = 48_000, 444_022_000
        rng = np.random.default_rng(12)
        pulse = packet(rng, 7, confirmed=True)
        iq = mix([], centre, rate, 2, rng, noise_rms=0.005)
        first = rate // 4
        iq[first : first + len(pulse)] += 0.5 * pulse
        write_scene(self.root, "invented-packet", iq, centre, rate)
        digest = self.digest(self.root / "invented-packet.sigmf-data")
        self.manifest.write_text(
            f'[[sample]]\npath = "invented-packet.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "packet-dmr"\nengine = "harvest"\n'
            'width_hz = 15000\nexpected_types = ["dmr"]\nmin_checked = 1\n'
            'min_measured = 1\ncertainty = "decoded"\n'
            'fields = ["frame_hex", "text", "source"]\n'
        )
        result, output = self.run_check()
        self.assertEqual(
            (result, output.splitlines()),
            (
                0,
                [
                    "Sample 1: packet-dmr ok checked=1 measured=1",
                    "1 checked, 1 passed, 0 failed",
                ],
            ),
        )
        for private in (
            "synthetic message",
            "blocks_hex",
            "4da300000200000149483ef0",
            "001873796e74686574696320",
            "dmr-radio",
            digest,
            "invented-packet",
        ):
            self.assertNotIn(private, output)

    def test_listen_calls_and_audio_presence(self):
        iq = analogue.nfm(np.random.default_rng(2), 2)
        write_scene(self.root, "invented-call", iq, 446_006_250, 48_000)
        digest = self.digest(self.root / "invented-call.sigmf-data")
        row = (
            f'[[sample]]\npath = "invented-call.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "nfm"\n'
            'expected_types = ["nfm"]\nmin_measured = 1\ncalls = true\naudio = true\n'
        )
        self.manifest.write_text(row)
        result, output = self.run_check()
        self.assertEqual(
            (result, output.splitlines()),
            (
                0,
                [
                    "Sample 1: nfm ok checked=0 measured=1",
                    "1 checked, 1 passed, 0 failed",
                ],
            ),
        )
        self.manifest.write_text(row.replace("calls = true", "calls = false"))
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn("Sample 1: nfm failed", output)

    def test_extract_slice_roundtrips_and_strips_metadata(self):
        frequency = 433_966_000
        self.telemetry(self.root, "invented-wide", seconds=0.4, offset_hz=50_000)
        slices = self.root / "invented-slices"
        result = reference_iq.extract(
            [
                str(self.root / "invented-wide.sigmf-meta"),
                str(slices),
                "--frequency",
                str(frequency),
                "--offset",
                "0",
                "--duration",
                "0.3",
                "--bandwidth",
                "150000",
                "--reader",
                "telemetry-crc8",
                "--name",
                "invented-slice",
                "--strip-metadata",
                "--manifest",
                str(self.manifest),
            ]
        )
        self.assertEqual(result, 0)
        text = self.manifest.read_text()
        data = slices / "invented-slice.sigmf-data.zst"
        self.assertTrue(data.is_file())
        self.assertIn(f'sha256 = "{self.digest(data)}"', text)
        self.assertIn('expected_types = ["telemetry-crc8"]', text)
        self.assertIn("min_checked = 1", text)
        meta = json.loads((slices / "invented-slice.sigmf-meta").read_text())
        self.assertEqual(meta["captures"][0]["core:frequency"], frequency)
        self.assertEqual(meta["captures"][0]["core:datetime"], "1970-01-01T00:00:00Z")
        self.assertEqual(meta["global"]["airsweeper:radio"], "slice")
        self.assertNotIn("invented-radio", json.dumps(meta))
        self.assertNotIn("airsweeper:source_centre_hz", json.dumps(meta))
        result, output = self.run_check()
        self.assertEqual(
            (result, output.splitlines()),
            (
                0,
                [
                    "Sample 1: telemetry-crc8 ok checked=1 measured=1",
                    "1 checked, 1 passed, 0 failed",
                ],
            ),
        )
        self.assertNotIn(str(self.root), output)
        self.manifest.write_text(
            '[[sample]]\npath = "invented-slices/invented-slice.sigmf-data.zst"\n'
            f'sha256 = "{self.digest(data)}"\nreader = "telemetry-crc8"\n'
            'expected_types = ["telemetry-crc8"]\nmin_checked = 1\nmin_measured = 1\n'
        )
        result, output = self.run_check()
        self.assertEqual(result, 0, output)
        export = self.root / "invented-export.json"
        export.write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "recording": "invented-wide.sigmf-meta",
                            "frequency_hz": frequency,
                            "sample_offset": 0,
                            "duration_s": 0.3,
                            "bandwidth_hz": 150000,
                            "name": "invented-export-slice",
                            "reader": "telemetry-crc8",
                        }
                    ]
                }
            )
        )
        exported_manifest = self.root / "invented-export.toml"
        result = reference_iq.extract(
            [
                str(export),
                str(slices),
                "--manifest",
                str(exported_manifest),
                "--strip-metadata",
            ]
        )
        self.assertEqual(result, 0)
        result, output = self.run_check(exported_manifest)
        self.assertEqual(result, 0, output)

    def test_extract_with_relative_outdir_and_manifest(self):
        self.telemetry(self.root, "invented-wide", seconds=0.4, offset_hz=50_000)
        with chdir(self.root):
            result = reference_iq.extract(
                [
                    "invented-wide.sigmf-meta",
                    "invented-slices",
                    "--frequency",
                    "433966000",
                    "--offset",
                    "0",
                    "--duration",
                    "0.3",
                    "--bandwidth",
                    "150000",
                    "--reader",
                    "telemetry-crc8",
                    "--name",
                    "invented-relative",
                    "--manifest",
                    "invented-relative.toml",
                ]
            )
        self.assertEqual(result, 0)
        manifest = self.root / "invented-relative.toml"
        self.assertTrue(manifest.is_file())
        result, output = self.run_check(manifest)
        self.assertEqual(result, 0, output)

    def test_extract_stdout_entry_from_checkout_roundtrips(self):
        self.telemetry(self.root, "invented-wide", seconds=0.4, offset_hz=50_000)
        logs = io.StringIO()
        with chdir(reference_iq.ROOT), redirect_stdout(logs):
            result = reference_iq.extract(
                [
                    str(self.root / "invented-wide.sigmf-meta"),
                    str(self.root / "invented-slices"),
                    "--frequency",
                    "433966000",
                    "--offset",
                    "0",
                    "--duration",
                    "0.3",
                    "--bandwidth",
                    "150000",
                    "--reader",
                    "telemetry-crc8",
                    "--name",
                    "invented-printed",
                ]
            )
        self.assertEqual(result, 0)
        text = logs.getvalue()
        self.assertIn('expected_types = ["telemetry-crc8"]', text)
        self.assertIn("min_checked = 1", text)
        self.assertIn("min_measured = 1", text)
        self.manifest.write_text(text)
        result, output = self.run_check()
        self.assertEqual(result, 0, output)

    def test_extract_with_sibling_folder_manifest(self):
        self.telemetry(self.root, "invented-wide", seconds=0.4, offset_hz=50_000)
        slices = self.root / "invented-slices"
        manifests = self.root / "invented-manifests"
        manifests.mkdir()
        manifest = manifests / "private.toml"
        result = reference_iq.extract(
            [
                str(self.root / "invented-wide.sigmf-meta"),
                str(slices),
                "--frequency",
                "433966000",
                "--offset",
                "0",
                "--duration",
                "0.3",
                "--bandwidth",
                "150000",
                "--reader",
                "telemetry-crc8",
                "--name",
                "invented-sibling",
                "--manifest",
                str(manifest),
            ]
        )
        self.assertEqual(result, 0)
        text = manifest.read_text()
        self.assertIn('path = "../invented-slices/invented-sibling.sigmf-meta"', text)
        result, output = self.run_check(manifest)
        self.assertEqual(result, 0, output)

    def test_extract_advances_start_time_by_offset(self):
        rate = 387_240
        offset = rate // 100
        self.telemetry(self.root, "invented-offset", seconds=0.4)
        slices = self.root / "invented-slices"
        result = reference_iq.extract(
            [
                str(self.root / "invented-offset.sigmf-meta"),
                str(slices),
                "--frequency",
                "433916000",
                "--offset",
                str(offset),
                "--duration",
                "0.3",
                "--bandwidth",
                "150000",
                "--reader",
                "telemetry-crc8",
                "--name",
                "invented-offset-slice",
                "--manifest",
                str(self.manifest),
            ]
        )
        self.assertEqual(result, 0)
        meta = json.loads((slices / "invented-offset-slice.sigmf-meta").read_text())
        start = datetime.fromisoformat(meta["captures"][0]["core:datetime"])
        expected = datetime.fromisoformat("2026-01-01T00:00:00Z") + timedelta(seconds=offset / rate)
        self.assertEqual(start, expected)
        result, output = self.run_check()
        self.assertEqual(result, 0, output)

    def test_checked_clear_broadcast_stays_measured(self):
        from tests.test_clear_payload_readers import clear_broadcast_iq

        signal_iq, rate, hz, width, _ = clear_broadcast_iq("ble-adv")
        iq = np.pad(signal_iq, (rate // 25, rate // 10)).astype("c8")
        write_scene(self.root, "invented-clear", iq, hz, rate)
        digest = self.digest(self.root / "invented-clear.sigmf-data")
        row = (
            '[[sample]]\npath = "invented-clear.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "packet-ble-adv"\nengine = "harvest"\n'
            f'width_hz = {width}\nexpected_types = ["ble-adv"]\n'
        )
        self.manifest.write_text(row + "min_checked = 1\nmin_measured = 1\n")
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn("Sample 1: packet-ble-adv failed checked=0 measured=1", output)
        self.manifest.write_text(row + 'certainty = "measured"\nmin_measured = 1\n')
        result, output = self.run_check()
        self.assertEqual(result, 0, output)
        self.assertIn("Sample 1: packet-ble-adv ok checked=0 measured=1", output)
        self.assertNotIn("QA", output)

    def test_local_rows_share_samples_with_distinct_selectors(self):
        iq = analogue.nfm(np.random.default_rng(2), 1)
        write_scene(self.root, "invented-voice", iq, 446_006_250, 48_000)
        digest = self.digest(self.root / "invented-voice.sigmf-data")
        base = (
            '[[sample]]\npath = "invented-voice.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "nfm-voice"\n'
            'expected_types = ["nfm-voice"]\nmin_measured = 1\ncertainty = "measured"\n'
        )
        detector = base + 'engine = "detector"\nhz = 446006250\n'
        harvest = base + 'engine = "harvest"\nhz = 446006250\nwidth_hz = 15000\n'
        other = base + 'engine = "harvest"\nhz = 446007250\nwidth_hz = 16000\n'
        self.manifest.write_text(detector + harvest + other)
        result, output = self.run_check()
        self.assertEqual(
            (result, output.splitlines()),
            (
                0,
                [
                    "Sample 1: nfm-voice ok checked=0 measured=1",
                    "Sample 2: nfm-voice ok checked=0 measured=1",
                    "Sample 3: nfm-voice ok checked=0 measured=1",
                    "3 checked, 3 passed, 0 failed",
                ],
            ),
        )
        self.manifest.write_text(harvest + harvest)
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn("invalid reference source", output)

    def test_listen_core_dataset_is_the_verified_file(self):
        meta_path = self.telemetry(self.root, "invented-core", seconds=0.3)
        conventional = self.root / "invented-core.sigmf-data"
        renamed = self.root / "invented-samples.raw"
        conventional.rename(renamed)
        document = json.loads(meta_path.read_text())
        del document["global"]["airsweeper:file"]
        document["global"]["core:dataset"] = renamed.name
        meta_path.write_text(json.dumps(document))
        custom_digest = self.digest(renamed)
        row = (
            '[[sample]]\npath = "invented-core.sigmf-meta"\n'
            'sha256 = "{digest}"\nreader = "telemetry-crc8"\nengine = "listen"\n'
            'expected_types = ["telemetry-crc8"]\nmin_checked = 1\nmin_measured = 1\n'
        )
        self.manifest.write_text(row.format(digest=custom_digest))
        result, output = self.run_check()
        self.assertEqual(result, 0, output)
        self.assertIn("Sample 1: telemetry-crc8 ok checked=1 measured=1", output)
        conventional.write_bytes(bytes(renamed.stat().st_size))
        self.manifest.write_text(row.format(digest=custom_digest))
        result, output = self.run_check()
        self.assertEqual(result, 0, output)
        self.manifest.write_text(row.format(digest=self.digest(conventional)))
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn("Sample 1: verification failed", output)

    def test_extract_rejects_interval_crossing_source_gap(self):
        rate = 387_240
        meta_path = self.telemetry(self.root, "invented-gapped", seconds=0.8)
        meta = read_meta(meta_path)
        gap_at = rate // 2
        gap_count = rate // 10
        write_meta(self.root, replace(meta, gaps=((gap_at, gap_count),), dropped=gap_count))
        slices = self.root / "invented-gapped-slices"
        result = reference_iq.extract(
            [
                str(meta_path),
                str(slices),
                "--frequency",
                "433916000",
                "--offset",
                "0",
                "--duration",
                "0.7",
                "--bandwidth",
                "150000",
                "--reader",
                "telemetry-crc8",
                "--name",
                "invented-gapped-slice",
            ]
        )
        self.assertEqual(result, 1)
        self.assertFalse(slices.exists())

    def test_malformed_local_sample_fails_without_aborting_manifest(self):
        (self.root / "invented-broken.sigmf-meta").write_text("invented private payload", "utf-8")
        self.telemetry(self.root, "invented-valid")
        digest = self.digest(self.root / "invented-valid.sigmf-data")
        self.manifest.write_text(
            '[[sample]]\npath = "invented-broken.sigmf-meta"\n'
            f'sha256 = "{"0" * 64}"\nreader = "telemetry-crc8"\nmin_measured = 1\n'
            '[[sample]]\npath = "invented-valid.sigmf-meta"\n'
            f'sha256 = "{digest}"\nreader = "telemetry-crc8"\n'
            "min_checked = 1\nmin_measured = 1\n"
        )
        result, output = self.run_check()
        self.assertEqual(result, 1)
        self.assertEqual(
            output.splitlines(),
            [
                "Sample 1: verification failed",
                "Sample 2: telemetry-crc8 ok checked=1 measured=1",
                "2 checked, 1 passed, 1 failed",
            ],
        )
        self.assertNotIn("invented private payload", output)

    def test_extract_rejects_checkout_output_and_manifest(self):
        checkout = self.root / "invented-checkout"
        checkout.mkdir()
        meta = self.telemetry()
        with patch.object(reference_iq, "ROOT", checkout):
            result = reference_iq.extract(
                [
                    str(meta),
                    str(checkout / "slices"),
                    "--frequency",
                    "433916000",
                    "--offset",
                    "0",
                    "--duration",
                    "0.1",
                    "--bandwidth",
                    "150000",
                    "--reader",
                    "telemetry-crc8",
                ]
            )
            self.assertEqual(result, 1)
            self.assertFalse((checkout / "slices").exists())
            result = reference_iq.extract(
                [
                    str(meta),
                    str(self.root / "invented-slices"),
                    "--frequency",
                    "433916000",
                    "--offset",
                    "0",
                    "--duration",
                    "0.1",
                    "--bandwidth",
                    "150000",
                    "--reader",
                    "telemetry-crc8",
                    "--manifest",
                    str(checkout / "private.toml"),
                ]
            )
            self.assertEqual(result, 1)
