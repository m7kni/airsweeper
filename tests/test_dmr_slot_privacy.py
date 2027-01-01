"""DMR privacy evidence stays checked, slot-local and clear-metadata preserving."""

from __future__ import annotations

import os
import wave
from datetime import UTC, datetime
from ipaddress import IPv4Address

import numpy as np
import pytest

from airsweeper import listen, listen_dmr
from airsweeper.detectors.fourfsk import SYNC_READERS, read_dmr
from airsweeper.listen import decode_channel
from airsweeper.listen.decoder import Call, Dsd
from airsweeper.listen.recordings import Cut
from airsweeper.listen.sync import Transmission, receive
from airsweeper.synth import fourfsk as f
from airsweeper.synth.base import bits_of, crc
from airsweeper.synth.dmr_data import packet, signalling, signalling_call, vendor_control
from tests.test_listen_dmr import LRRP_FIX

HZ = 440_000_000


def _downlink(first, second, *, seed=40):
    return f.dmr_iq(f.dmr_downlink(np.random.default_rng(seed), first, second))


def _pi_header(*, checked=True):
    data = np.zeros(80, dtype=np.uint8)
    check = crc(data, 0x1021, 16) ^ 0xFFFF ^ 0x6969
    if not checked:
        check ^= 1
    return f.dmr_data(0, np.r_[data, bits_of(check, 16)], f.BS_DATA)


def test_detector_rejects_an_unchecked_pi_header():
    clear = f.dmr_header(f.LC_HEADER, f.BS_DATA)
    iq = _downlink([clear] * 6, [_pi_header(checked=False)] * 6)
    matches = SYNC_READERS["dmr"](receive(iq))
    assert matches is not None
    (found,) = matches
    assert found.evidence.facts["encrypted"] is False


def test_detector_tracks_privacy_by_tdma_slot():
    clear = f.dmr_header(f.LC_HEADER, f.BS_DATA)
    iq = _downlink([clear] * 6, [_pi_header()] * 6)
    reading = read_dmr(receive(iq))
    assert reading is not None
    assert reading.private_by_slot == {1: False, 2: True}
    matches = SYNC_READERS["dmr"](receive(iq))
    assert matches is not None
    (found,) = matches
    assert "encrypted" not in found.evidence.facts


@pytest.mark.parametrize("superframes", [1, 2])
def test_embedded_pi_needs_corroboration(tmp_path, superframes):
    rng = np.random.default_rng(9)
    header = f.dmr_header(f.LC_HEADER, f.BS_DATA)
    bursts = []
    for _ in range(superframes):
        frame = f.dmr_superframe(rng, f.BS_VOICE)
        frame[2][116:148] ^= 1  # No complete embedded LC can override the PI bit.
        private = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | 2, 7), f.RESIDUE_16_7, 9)
        frame[4][108:116], frame[4][148:156] = private[:8], private[8:]
        bursts.extend(frame)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    iq = _downlink([idle, header, *bursts, idle], [idle] * (len(bursts) + 3))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    [(call, fields)] = listen_dmr.voice_calls(
        [Call(audio, 0, len(iq) / 48000, slot=1, code="CC 05")], rows, tx, privacy
    )
    if superframes == 1:
        assert not privacy
        assert call.encrypted is False and call.wav == audio
    else:
        assert len(privacy) == 1
        assert call.encrypted is True and call.wav is None
        assert fields["privacy_evidence"] == "EMB indication"


def test_emb_corroboration_uses_owning_sync_time_and_keeps_fragment_time(tmp_path):
    rng = np.random.default_rng(9)

    def frame_at(step, lcss):
        frame = f.dmr_superframe(rng, f.BS_VOICE)
        frame[2][116:148] ^= 1  # No complete embedded LC can override the PI bit.
        private = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | lcss, 7), f.RESIDUE_16_7, 9)
        frame[step][108:116], frame[step][148:156] = private[:8], private[8:]
        return frame

    # E in one superframe and B in the next differ by 0.18 s on the air,
    # but their owning A-syncs are one 0.36 s superframe apart.
    bursts = [*frame_at(4, 2), *frame_at(1, 1)]
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    iq = _downlink(
        [idle, f.dmr_header(f.LC_HEADER, f.BS_DATA), *bursts, idle],
        [idle] * (len(bursts) + 3),
    )
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert len(privacy) == 1
    at, link = privacy[0]
    assert link["type"] == "privacy header" and link["slot"] == 1 and link["colour"] == f.COLOUR
    # The retained row carries the E fragment time (A sync plus four slots),
    # not the owning A-sync time, so call assignment stays on the burst clock.
    fragment = rows[0][0] + (4 + 1) * 0.06
    assert abs(at - fragment) < 0.001
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(audio, round(fragment * 48000), 0.03, slot=1, code=f"CC {f.COLOUR:02d}")
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx, privacy)
    assert voice.encrypted is True and voice.wav is None
    assert fields["privacy_evidence"] == "EMB indication"


def test_separate_corroborated_emb_runs_keep_time_local_evidence(tmp_path):
    fields = {
        "type": "privacy header",
        "kind": "voice",
        "protected": True,
        "slot": 1,
        "colour": 5,
    }
    indications = [(at, fields) for at in (0.24, 0.60, 10.24, 10.60, 20.24)]
    privacy = listen_dmr._corroborated_embedded(indications)
    assert [at for at, _ in privacy] == [0.24, 10.24]
    calls = [
        Call(tmp_path / f"{start}.wav", start * 48000, 1, slot=1, code="CC 05")
        for start in (0, 10, 20)
    ]
    parts = listen_dmr.voice_calls(calls, [], Transmission(0, 21 * 48000, 0, "dmr"), privacy)
    assert [call.encrypted for call, _ in parts] == [True, True, None]
    assert parts[0][0].wav is None and parts[1][0].wav is None
    assert parts[2][0].wav == calls[2].wav


@pytest.mark.parametrize(
    ("second_start", "cycles"),
    [(1.08, (0, 6, 18, 24)), (0.72, (0, 6, 12, 18))],
)
def test_adjacent_corroborated_emb_calls_keep_their_own_evidence(tmp_path, second_start, cycles):
    rng = np.random.default_rng(9)

    def frame_at(step, lcss):
        frame = f.dmr_superframe(rng, f.BS_VOICE)
        frame[2][116:148] ^= 1  # No complete embedded LC can override the PI bit.
        private = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | lcss, 7), f.RESIDUE_16_7, 9)
        frame[step][108:116], frame[step][148:156] = private[:8], private[8:]
        return frame

    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    first = [idle] * 36
    for cycle in cycles:
        first[cycle : cycle + 6] = frame_at(4, 2)
    second = [idle] * 36
    # One sample of lead puts the first burst's CACH inside the detector window.
    iq = np.pad(f.dmr_iq(f.dmr_downlink(rng, first, second)), (1, 0))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert len(privacy) == 1
    tx = Transmission(0, len(iq), 0, "dmr")
    calls = [
        Call(tmp_path / "first.wav", 0, 0.72, slot=1, code=f"CC {f.COLOUR:02d}"),
        Call(
            tmp_path / "second.wav",
            round(second_start * 48000),
            0.72,
            slot=1,
            code=f"CC {f.COLOUR:02d}",
        ),
    ]
    parts = listen_dmr.voice_calls(calls, rows, tx, privacy)
    assert [call.encrypted for call, _ in parts] == [True, True]
    assert all(call.wav is None for call, _ in parts)
    assert [fields.get("privacy_evidence") for _, fields in parts] == [
        "EMB indication",
        "EMB indication",
    ]


def test_clear_alias_and_gps_survive_an_encrypted_voice_lc():
    rows, _ = listen_dmr.read(signalling_call(np.random.default_rng(5), private=True), 48000)
    assert [fields["type"] for _, _, fields in rows] == [
        "voice link header",
        "talker alias",
        "embedded GPS",
    ]
    assert rows[1][2]["text"] == "samplecall"
    assert not rows[1][2]["protected"]
    assert (rows[2][2]["latitude"], rows[2][2]["longitude"]) == (-45, 90)
    assert not rows[2][2]["protected"]


def test_decode_channel_keeps_clear_embedded_gps_with_encrypted_voice(tmp_path, monkeypatch):
    iq = signalling_call(np.random.default_rng(5), private=True)
    tx = Transmission(0, len(iq), 0, "dmr")
    monkeypatch.setattr(listen, "transmissions", lambda *_: [tx])
    monkeypatch.setattr(
        listen,
        "decode",
        lambda *_: ([Call(tmp_path / "withheld.wav", 0, 1, slot=1, encrypted=True)], []),
    )
    cut = Cut(
        tmp_path / "absent.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        48000,
        HZ,
        len(iq),
        "ci8",
        128,
        0,
        None,
        (),
    )
    batch = decode_channel(cut, HZ, iq, "dmr", work=tmp_path)
    assert len(batch.positions) == 1
    assert batch.positions[0]["format"] == "dmr-gps"
    assert (batch.positions[0]["latitude"], batch.positions[0]["longitude"]) == (-45, 90)


def _silent_wav(folder, name, order):
    path = folder / "calls" / name
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(bytes(8000))
    os.utime(path, (order, order))


def test_unnumbered_decoder_event_cannot_wipe_both_slots(tmp_path):
    (tmp_path / "calls").mkdir()
    _silent_wav(tmp_path, "0_TGT_2_SRC_1.wav", 0)
    _silent_wav(tmp_path, "1_TGT_2_SRC_1.wav", 1)
    (tmp_path / "diagnostics").write_text("SLOT 1 TGT=2 SRC=1\nSLOT 2 TGT=2 SRC=1\n")
    (tmp_path / "events").write_text("TGT: 2; SRC: 1; ENC;\n")
    calls, _ = Dsd().read(tmp_path, Transmission(0, 8 * 48000, 0, "dmr"))
    voice = [call for call in calls if call.wav is not None]
    assert [call.slot for call in voice] == [1, 2]
    assert all(
        call.wav is not None and call.wav.exists() and call.encrypted is None for call in voice
    )
    (event,) = [call for call in calls if call.encrypted]
    assert event.slot is None and event.basis == "range"


def _lrrp_pdu():
    body = bytes([0, 0, 0, 0, 0x11, 0, 0]) + LRRP_FIX
    body += bytes(len(body) % 2)
    swapped = np.frombuffer(body, dtype=np.uint8).reshape(-1, 2)[:, ::-1]
    check = crc(np.unpackbits(swapped), 0x04C11DB7, 32).to_bytes(4, "little")
    return body + check


def _pdu_log(slot, pdu):
    lines = [pdu.hex().upper()[at : at + 24] for at in range(0, len(pdu) * 2, 24)]
    return f"SLOT {slot} TGT=2 SRC=1\nMulti Block PDU Message" + "".join(
        f"\n  {line}" for line in lines
    )


def test_decoder_event_keeps_the_other_slots_position(tmp_path):
    (tmp_path / "calls").mkdir()
    pdu = _lrrp_pdu()
    (tmp_path / "diagnostics").write_text(_pdu_log(1, pdu) + "\n" + _pdu_log(2, pdu) + "\n")
    (tmp_path / "events").write_text("TGT: 2; SRC: 1; ENC; Slot 1; \n")
    _, fixes = Dsd().read(tmp_path, Transmission(0, 8 * 48000, 0, "dmr"))
    assert len(fixes) == 1
    assert fixes[0].protocol == "dmr-lrrp" and fixes[0].slot == 2


def test_vertex_header_is_not_privacy_evidence():
    extended = bytes([0x4F, 119, 0, 0, 0, 0, 1, 2, 3, 4])
    air = packet(
        np.random.default_rng(8),
        confirmed=True,
        service=(5016, "clear".encode("utf-16-be"), False),
        extended=extended,
    )
    rows, _ = listen_dmr.read(air, 48000)
    assert rows and all(not fields.get("protected") for _, _, fields in rows)
    assert any(fields.get("text") == "clear" for _, _, fields in rows)
    assert all("frame_hex" in fields for _, _, fields in rows)


@pytest.mark.parametrize("kind", [3, 4])
def test_csbk_and_mbc_pf_bit_is_not_privacy_evidence(kind):
    raw = bytes([0x4C, 0, 1, 2, 3, 4, 5, 6, 7, 8])
    rows, _ = listen_dmr.read(signalling(np.random.default_rng(3), [(kind, raw)]), 48000)
    [(_, _, fields)] = rows
    assert not fields["protected"]
    assert bytes.fromhex(fields["frame_hex"])[:10] == raw


def test_unimplemented_lc_pf_bit_keeps_the_clear_frame():
    raw = bytes([0x8C, 77, 1, 2, 3, 4, 5, 6, 7])
    rows, _ = listen_dmr.read(vendor_control(np.random.default_rng(5), raw), 48000)
    [(_, _, fields)] = rows
    assert not fields.get("protected")
    assert fields["undecoded"] == "link control format"
    assert fields["frame_hex"] == raw.hex()


def test_esp_withholds_payload_but_keeps_clear_ipv4_header():
    source = IPv4Address("192.0.2.1").packed
    destination = IPv4Address("198.51.100.2").packed
    ip = bytearray(28)
    ip[0] = 0x45
    ip[2:4] = len(ip).to_bytes(2)
    ip[8] = 64
    ip[9] = 50
    ip[12:16] = source
    ip[16:20] = destination
    ip[20:] = b"invented"
    air = packet(np.random.default_rng(8), confirmed=True, service=(None, bytes(ip), False))
    rows, _ = listen_dmr.read(air, 48000)
    [(_, _, fields)] = rows
    assert fields["protected"] and fields["payload_state"] == "encrypted"
    assert fields["ip_protocol"] == 50
    assert fields["ip_source"] == "192.0.2.1"
    assert fields["ip_destination"] == "198.51.100.2"
    assert "frame_hex" not in fields and "blocks_hex" not in fields
