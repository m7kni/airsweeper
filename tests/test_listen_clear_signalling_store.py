"""Replay invented IQ through the local listen writer and read the saved checks back."""

from airsweeper import listen_store
from airsweeper.listen import decode_channel, nxdn
from tests.test_listen_clear_signalling import (
    _cut,
    _dpmr_boundaries_iq,
    _m17_iq,
    _nxdn_window_iq,
    _p25_phase_one_iq,
)


def test_save_checked_clear_signalling(tmp_path):
    with listen_store.run(tmp_path / "listen.db", {}) as store:
        for mode, iq in (
            ("p25-data", _p25_phase_one_iq()),
            ("dpmr-data", _dpmr_boundaries_iq()),
            ("m17-data", _m17_iq()),
        ):
            cut = _cut(tmp_path, mode)
            batch = decode_channel(cut, 440_000_000, iq, mode, work=tmp_path)
            listen_store.save_batch(store, tmp_path, {"path": str(cut.data)}, mode, vars(batch))

        db, _ = store
        saved = db.execute(
            """SELECT variant,check_kind,passed,raw IS NULL FROM messages
            WHERE protocol='p25-data' AND frame_type='link-control' ORDER BY utc"""
        ).fetchall()
        assert [tuple(row) for row in saved] == [
            ("hdu", "NID BCH, Golay and Reed-Solomon", 1, 1),
            ("hdu", "NID BCH, Golay and Reed-Solomon", 1, 1),
            ("ldu2", "NID BCH, Hamming and Reed-Solomon", 1, 1),
            ("tdulc", "NID BCH, Golay and Reed-Solomon", 1, 0),
        ], "P25 voice link check must include inner and outer parity"
        saved = db.execute(
            """SELECT frame_type,check_kind,passed,json_extract(fields,'$.decoded.status')
            FROM messages WHERE protocol='dpmr-data' ORDER BY utc"""
        ).fetchall()
        assert [tuple(row) for row in saved] == [
            ("header", "paired MI Hamming and CRC8", 1, None),
            ("end", "paired END Hamming and CRC7", 1, 17),
        ]
        (position,) = db.execute(
            """SELECT format, check_kind, passed, altitude, speed, course
            FROM positions JOIN messages ON messages.id=positions.message WHERE format='m17'"""
        ).fetchall()
        assert tuple(position) == ("m17", "LSF CRC16", 1, 250.5, 36.5, 299)


def test_save_nxdn_encrypted_headers_with_clear_reports(tmp_path):
    clear_voice = nxdn._fields(bytes([1, 0, 32, 0, 21, 0, 23, 0, 0, 0]))
    clear_status = nxdn._fields(bytes([0x32, 0, 0, 0, 21, 0, 23, 0, 42, 0]))
    enc2 = nxdn._fields(bytes([1, 0, 32, 0, 21, 0, 23, 0x80, 0, 0]))
    enc3 = nxdn._fields(bytes([1, 0, 32, 0, 21, 0, 23, 0xC0, 0, 0]))
    assert clear_voice and clear_status and enc2 and enc3
    rows = [
        {
            "utc": f"2026-01-01T00:00:0{index}.000000Z",
            "frequency_hz": 440_000_000,
            "mode": "nxdn-data",
            "sample_offset": index * 1000,
            "decoder": "nxdn-data",
            "decoder_version": "7",
            "passed": True,
            "check": "LICH parity and FACCH CRC",
            "decoded": fields,
        }
        for index, fields in enumerate((clear_voice, enc2, clear_status, enc3))
    ]
    batch = {"messages": rows, "positions": [], "calls": []}
    with listen_store.run(tmp_path / "listen.db", {}) as store:
        listen_store.save_batch(store, tmp_path, {"path": "synthetic"}, "nxdn-data", batch)
        db, _ = store
        saved = [
            tuple(row)
            for row in db.execute(
                """SELECT encrypted, raw IS NULL, text IS NULL,
            json_extract(fields,'$.decoded.header_only'),
            json_extract(fields,'$.decoded.header_hex'),
            json_extract(fields,'$.decoded.frame_hex'),
            json_extract(fields,'$.decoded.data_hex'),
            json_extract(fields,'$.decoded.source'),
            json_extract(fields,'$.decoded.destination'),
            json_extract(fields,'$.decoded.cipher_type')
                FROM messages WHERE protocol='nxdn-data' ORDER BY sample_offset"""
            ).fetchall()
        ]
    assert len(saved) == 4
    assert saved[0] == (0, 0, 1, None, None, clear_voice["frame_hex"], None, 21, 23, 0)
    assert saved[2] == (0, 0, 1, None, None, clear_status["frame_hex"], None, 21, 23, None)
    for row, fields in zip((saved[1], saved[3]), (enc2, enc3), strict=True):
        assert row[:7] == (
            1,
            1,
            1,
            1,
            fields["header_hex"],
            None,
            None,
        )
        assert row[7:] == (21, 23, fields["cipher_type"])


def test_save_checked_nxdn_across_windows(tmp_path):
    cut = _cut(tmp_path, "nxdn-data")
    batch = decode_channel(cut, 440_000_000, _nxdn_window_iq(), "nxdn-data", work=tmp_path)
    with listen_store.run(tmp_path / "listen.db", {}) as store:
        listen_store.save_batch(store, tmp_path, cut.recording(), "nxdn-data", vars(batch))
        db, _ = store
        rows = db.execute(
            """SELECT json_extract(fields,'$.decoded.channel'),
            json_extract(fields,'$.decoded.outbound_frequency_number'),
            json_extract(fields,'$.decoded.inbound_frequency_number'),
            check_kind, passed, json_extract(fields,'$.sample_offset')
            FROM messages WHERE protocol='nxdn-data' AND frame_type='VCALL_ASSGN' ORDER BY utc"""
        ).fetchall()
        assert [tuple(row)[:-1] for row in rows] == [
            (None, 291, 510, "LICH parity and CAC CRC16", 1),
            (None, 291, 510, "LICH parity and CAC CRC16", 1),
            (None, 291, 510, "LICH parity and CAC CRC16", 1),
            (0x201, None, None, "LICH parity and CAC CRC16", 1),
        ], "saved NXDN assignment lost checked site context at the replay window boundary"
        assert abs(rows[0][-1] - 202_760) <= 20


def test_save_nxdn_and_dpmr_clear_gps_positions(tmp_path):
    import json

    from tests.test_listen_clear_signalling import _dpmr_slow_frames, _nxdn_short_packet

    record = b"A040506030231N1015.0000W02030.0000010090"
    nxdn_cut = _cut(tmp_path, "nxdn-gps")
    nxdn_batch = decode_channel(
        nxdn_cut,
        440_000_000,
        _nxdn_short_packet(b"\x83\0" + record),
        "nxdn-data",
        work=tmp_path,
    )
    gps_desc = (3 << 11) | (2 << 7) | (1 << 6) | 40
    frames = [(2, gps_desc), (2, gps_desc)]
    for index in range(0, 40, 2):
        pair = record[index : index + 2]
        frames.append((1, (pair[0] << 9) | pair[1]))
    dpmr_cut = _cut(tmp_path, "dpmr-gps")
    dpmr_batch = decode_channel(
        dpmr_cut, 446_100_000, _dpmr_slow_frames(frames), "dpmr-data", work=tmp_path
    )
    cases = (
        (
            "nxdn-data",
            nxdn_cut,
            nxdn_batch,
            "nxdn",
            "LICH parity, block CRC and packet CRC32",
        ),
        ("dpmr-data", dpmr_cut, dpmr_batch, "dpmr", "paired CCH Hamming and CRC7"),
    )
    for mode, cut, batch, position_format, check in cases:
        assert len(batch.positions) == 1
        position = batch.positions[0]
        assert (position["format"], position["check"], position["passed"]) == (
            position_format,
            check,
            True,
        )
        assert (position["latitude"], position["longitude"]) == (10.25, -20.5)
        assert any(
            message["decoded"].get("latitude") == 10.25
            and message["decoded"].get("longitude") == -20.5
            for message in batch.messages
        )
        path = tmp_path / f"{mode}.db"
        with listen_store.run(path, {}) as store:
            listen_store.save_batch(store, tmp_path, cut.recording(), mode, vars(batch))
            db, _ = store
            positions = db.execute(
                """SELECT p.format, m.check_kind, m.passed, p.latitude, p.longitude, m.protocol
                FROM positions p JOIN messages m ON m.id=p.message WHERE p.format=?""",
                (position_format,),
            ).fetchall()
            assert [tuple(row) for row in positions] == [
                (position_format, check, 1, 10.25, -20.5, mode)
            ]
            messages = db.execute(
                """SELECT m.check_kind, m.passed FROM messages m
                WHERE m.protocol=? AND json_extract(m.fields,'$.decoded.latitude') IS NOT NULL""",
                (mode,),
            ).fetchall()
            assert [tuple(row) for row in messages] == [(check, 1)]
        output = tmp_path / f"{mode}.geojson"
        assert (
            listen_store.command(
                [
                    "query",
                    "--database",
                    str(path),
                    "--kind",
                    "positions",
                    "--protocol",
                    mode,
                    "--format",
                    "geojson",
                    "--output",
                    str(output),
                ]
            )
            == 0
        )
        features = json.loads(output.read_text())["features"]
        assert [feature["geometry"]["coordinates"] for feature in features] == [[-20.5, 10.25]]
