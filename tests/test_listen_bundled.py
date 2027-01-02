"""Boundary failures and private fields with invented modem stand-ins only."""

import json
import sqlite3
from contextlib import closing

import pytest

from airsweeper import cli, listen_bundled
from airsweeper.listen_readers import ReaderError
from airsweeper.synth import acars
from airsweeper.synth import offline_decoders as synth
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool
from tests.test_listen_amateur import _decode


def test_rds_transfer_metadata_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.rds()[:48000]
    record = {
        "stream": 2,
        "time_from_start": 0.05,
        "group": "C",
        "rft": {"data": {"file_contents": "discard"}, "file_info": {"size": 100}},
        "open_data_app": {"data": [1, 2, 3]},
    }
    _tool(tmp_path, "redsea", f"print({json.dumps(record)!r})")
    [row] = _decode(tmp_path, iq, "rds2", 480000).messages
    assert row["check"] == "RDS block checks and offset sequence" and row["passed"] is True
    fields = row["decoded"]
    assert fields == {
        "stream": 2,
        "type": "rds2",
        "transfer_bytes": 100,
        "certainty": "decoded",
        "timing": "window",
        "group": "C",
        "rft": {"file_info": {"size": 100}},
    }
    _tool(tmp_path, "redsea", "print('not a group')")
    with pytest.raises(ReaderError, match="invalid redsea"):
        _decode(tmp_path, iq, "rds2", 480000)


def test_rds_public_service_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.rds()[:48000]
    group = {"stream": 0, "group": "0A", "pi": "0x0123", "time_from_start": 0.05}
    record = {
        **group,
        "ps": "TEST FM ",
        "prog_type": "Pop music",
        "alt_freqs": [88.1, 99.9, 88.1],
        "radiotext": "invented programme content",
        "tmc": {"data": "not for storage"},
        "raw": "not for storage",
    }
    damaged = {**group, "ps": "too long to be PS", "prog_type": {}, "alt_freqs": [True, 99.95]}
    _tool(
        tmp_path,
        "redsea",
        f"print({json.dumps(record)!r})\nprint({json.dumps(damaged)!r})",
    )
    batch = _decode(tmp_path, iq, "rds2", 480000)
    assert not batch.positions
    first, second = batch.messages
    assert first["check"] == "RDS block checks and offset sequence"
    assert second["check"] == "RDS block checks and offset sequence"
    common = {
        "type": "rds2",
        "stream": 0,
        "group": "0A",
        "certainty": "decoded",
        "timing": "window",
        "programme_code": "0x0123",
    }
    assert first["decoded"] == {
        **common,
        "station_name": "TEST FM",
        "programme_type": "Pop music",
        "af_khz": [88100, 99900],
    }
    assert second["decoded"] == common
    _tool(tmp_path, "redsea", "print()")
    assert not _decode(tmp_path, iq, "rds2", 480000).observations


@pytest.mark.parametrize("mode", ["ft4", "ft8"])
def test_slot_uses_sync_score_not_snr(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.tones(mode)
    _tool(
        tmp_path,
        "decode_ft8",
        f"""import sys
assert ('-ft4' in sys.argv) == {mode == "ft4"}
print('000000 +12.5 +0.55 1500 ~ TEST')
print('000000 +10.5 +0.55 1400 ~ Error [1] while unpacking!')
""",
    )
    [row] = _decode(tmp_path, iq, mode + "-lib").messages
    assert row["check"] == "ft8_lib LDPC and CRC-14"
    fields = row["decoded"]
    assert fields["text"] == "TEST" and "snr_db" not in fields
    assert fields["measurements"][0] == {"name": "sync_score", "value": 25, "unit": "points"}
    _tool(tmp_path, "decode_ft8", "raise SystemExit(1)")
    with pytest.raises(ReaderError, match="decode_ft8 failed"):
        _decode(tmp_path, iq, mode + "-lib")


def test_mesh_bad_soft_output_cannot_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.meshcore()
    _tool(tmp_path, "meshcore-phy", "print('unexpected')")
    with pytest.raises(ReaderError, match="invalid meshcore-phy"):
        _decode(tmp_path, iq, "meshcore-soft", 250000)
    _tool(tmp_path, "meshcore-phy", "raise SystemExit(2)")
    with pytest.raises(ReaderError, match="meshcore-phy failed"):
        _decode(tmp_path, iq, "meshcore-soft", 250000)


def test_libacars_partial_or_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    item = {"direction": "downlink", "text": synth.arinc622(), "label": "B6", "more": True}
    _tool(tmp_path, "decode_acars_apps", "raise SystemExit(1)")
    assert listen_bundled.application(item) is None
    item["more"] = False
    with pytest.raises(ReaderError, match="decode_acars_apps failed"):
        listen_bundled.application(item)


@pytest.mark.parametrize(
    ("mode", "tool"),
    [
        ("ft4-lib", "decode_ft8"),
        ("ft8-lib", "decode_ft8"),
        ("meshcore-soft", "meshcore-phy"),
        ("acars-apps", "decode_acars_apps"),
        ("freedv-rade", "rade_rx_iq"),
        ("rds2", "redsea"),
    ],
)
def test_missing_helper(tmp_path, monkeypatch, capsys, mode, tool):
    monkeypatch.setenv("PATH", str(tmp_path))
    args = [
        "listen",
        "28",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(tmp_path / "private.db"),
        "--save-data",
    ]
    assert cli.main(args) == 1
    assert f"{mode} needs {tool} on PATH" in capsys.readouterr().err


def test_offline_reader_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    write_scene(tmp_path / "recordings", "invented", synth.rds(), 90000000, 480000)
    out = tmp_path / "out"
    db = out / "private.db"
    args = [
        "listen",
        "90",
        "--mode",
        "rds2",
        "--data",
        str(tmp_path),
        "--out",
        str(out),
        "--database",
        str(db),
        "--save-data",
    ]
    _tool(tmp_path, "redsea", "raise SystemExit(1)")
    assert cli.main(args) == 1
    assert "redsea failed" in capsys.readouterr().err
    record = {"stream": 1, "group": "C", "time_from_start": 1, "text": "discard"}
    _tool(tmp_path, "redsea", f"print({json.dumps(record)!r})")
    assert cli.main(args) == 0
    assert "discard" not in capsys.readouterr().out
    with closing(sqlite3.connect(db)) as pg:
        [(raw,)] = pg.execute("SELECT fields FROM messages WHERE protocol='rds2'")
        assert "discard" not in raw
        assert json.loads(raw)["decoded"]["stream"] == 1
        assert not pg.execute("SELECT 1 FROM observations").fetchall()


def test_modem_counts_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.tones("ft8")
    _tool(
        tmp_path,
        "rade_rx_iq",
        """import sys
from pathlib import Path
assert '--v2' in sys.argv
assert len(sys.stdin.buffer.read()) == 15 * 8000 * 8
Path('eoo_rx.f32').touch()
print('Processed 750 input OFDM symbols, 19 valid outputs', file=sys.stderr)
""",
    )
    batch = _decode(tmp_path, iq, "freedv-rade")
    assert not batch.messages
    [row] = batch.observations
    assert row["decoded"]["measurements"][0]["value"] == 19
    assert not (tmp_path / "eoo_rx.f32").exists()
    _tool(tmp_path, "rade_rx_iq", "raise SystemExit(1)")
    with pytest.raises(ReaderError, match="modem failed"):
        _decode(tmp_path, iq, "freedv-rade")


def test_application_check_drops_text(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = acars.burst(synth.arinc622(), label="B6")
    for checked in (True, False):
        answer = {"arinc622": {"crc_ok": checked, "adsc": {"err": False, "text": "discard"}}}
        _tool(
            tmp_path,
            "decode_acars_apps",
            f"""import sys
print(sys.stdin.readline().strip().split(' ', 2)[2])
print({json.dumps(answer)!r})
""",
        )
        rows = _decode(tmp_path, iq, "acars-apps", 48000).messages
        assert [row["decoded"] for row in rows] == ([{"application": "adsc"}] if checked else [])


def test_redsea_structured_rds_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.rds()[:48000]
    time = "2026-01-01T12:00:00+00:00"
    output = [
        ("2A", {"radiotext": "INVENTED RADIOTEXT", "rt_ab": "A"}),
        ("15A", {"long_ps": "TEST RADIO FM"}),
        ("10A", {"pty_name": "NEWS"}),
        ("4A", {"clock_time": time}),
        ("4A", {"clock_time": "2026-02-31T12:00:00Z"}),
        ("1A", {"country": "Test region", "ecc": "0xE1"}),
        ("1A", {"language": "English"}),
        ("1A", {"tmc_id": 7}),
        (
            "0A",
            {
                "ps": "TEST FM ",
                "prog_type": "News",
                "tp": True,
                "ta": False,
                "is_music": True,
                "alt_frequencies_a": [88100, 99900],
            },
        ),
        ("8A", {"tmc": {"message": {"event_codes": [101]}}}),
        (
            "8A",
            {"tmc": {"system_info": {"is_encrypted": True}, "message": {"encrypted_location": 1}}},
        ),
        ("2B", {"radiotext": "X" * 33}),
    ]
    encoded = "\n".join(
        json.dumps(dict(item, group=group, stream=0, pi="0xC201", time_from_start=0.05))
        for group, item in output
    )
    _tool(tmp_path, "redsea", f"print({encoded!r})")
    rows = _decode(tmp_path, iq, "rds2", 480000).messages
    assert len(rows) == len(output)
    decoded = [row["decoded"] for row in rows]
    assert decoded[0]["text"] == "INVENTED RADIOTEXT" and decoded[0]["rt_ab"] == "A"
    assert decoded[1]["long_ps"] == "TEST RADIO FM"
    assert decoded[2]["pty_name"] == "NEWS"
    assert decoded[3]["clock_time"] == time and "clock_time" not in decoded[4]
    assert decoded[5]["country"] == "Test region" and "ecc" not in decoded[5]
    assert decoded[6]["language"] == "English"
    assert decoded[7]["tmc_id"] == 7
    assert decoded[8]["tp"] is True and decoded[8]["ta"] is False and decoded[8]["is_music"] is True
    assert decoded[8]["af_khz"] == [88100, 99900]
    assert decoded[9]["tmc"]["message"] == {"event_codes": [101]}
    assert decoded[10]["tmc"]["system_info"]["encrypted"] is True
    assert "location" not in decoded[10]["tmc"].get("message", {})
    assert all("radiotext" not in fields and "content" not in fields for fields in decoded)
    assert all(not {"content", "text"} & fields.keys() for fields in decoded[1:])
    assert all(
        row["check"] == "RDS block checks and offset sequence"
        and row["decoded"]["certainty"] == "decoded"
        for row in rows
    )


def test_redsea_extended_clear_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    iq = synth.rds()[:48000]
    records = [
        (
            "14A",
            {
                "other_network": {
                    "pi": "0xFADE",
                    "tp": True,
                    "ta": False,
                    "has_linkage": True,
                    "ps": "OTHER FM",
                    "prog_type": "News",
                    "kilohertz": 87800,
                    "linkage_set": 123,
                    "alt_frequencies": [87600, 87700],
                }
            },
        ),
        (
            "11A",
            {
                "radiotext_plus": {
                    "item_running": True,
                    "item_toggle": 0,
                    "tags": [{"content-type": "Artist", "data": "Invented"}],
                }
            },
        ),
        (
            "3A",
            {
                "open_data_app": {
                    "oda_group": "11A",
                    "app_name": "RT+",
                    "message": 1,
                    "oda_aid": 0x4BD7,
                }
            },
        ),
        (
            "8A",
            {
                "tmc": {
                    "system_info": {"is_encrypted": False, "location_table": 7},
                    "message": {
                        "event_codes": [101],
                        "description": "slow traffic",
                        "location": 4660,
                        "direction": "both",
                        "extent": "+2",
                    },
                }
            },
        ),
    ]
    encoded = "\n".join(
        json.dumps(dict(item, group=group, stream=0, pi="0xC201", time_from_start=0.05))
        for group, item in records
    )
    _tool(tmp_path, "redsea", f"print({encoded!r})")
    rows = _decode(tmp_path, iq, "rds2", 480000).messages
    assert len(rows) == 4
    assert all(
        row["passed"] and row["check"] == "RDS block checks and offset sequence" for row in rows
    )
    decoded = [row["decoded"] for row in rows]
    assert decoded[0]["eon"] == [
        {
            "pi": "FADE",
            "tp": True,
            "ta": False,
            "has_linkage": True,
            "station": "OTHER FM",
            "programme_type": "News",
            "kilohertz": 87800,
            "linkage_set": 123,
            "af_khz": [87600, 87700],
        }
    ]
    assert decoded[1]["rt_plus"] == {
        "item_running": True,
        "item_toggle": 0,
        "tags": [{"content_type": "Artist", "text": "Invented"}],
    }
    assert decoded[2]["oda"] == {
        "oda_group": "11A",
        "app_name": "RT+",
        "message": 1,
        "oda_aid": 0x4BD7,
    }
    assert decoded[3]["tmc"] == {
        "system_info": {"encrypted": False, "location_table": 7},
        "message": {
            "event_codes": [101],
            "description": "slow traffic",
            "location": 4660,
            "direction": "both",
            "extent": "+2",
        },
    }
