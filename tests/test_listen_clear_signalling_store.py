"""Replay invented IQ through the local listen writer and read the saved checks back."""

from airsweeper import listen_store
from airsweeper.listen import decode_channel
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
