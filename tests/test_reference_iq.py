"""Exercise the reference check offline with invented telemetry and a mock origin."""

import hashlib
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import numpy as np

from airsweeper.synth import srd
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
