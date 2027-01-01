"""Three-tier protection fields from synthetic clear, obfuscated/scrambled and encrypted signals."""

from __future__ import annotations

import numpy as np

from airsweeper import listen_dmr
from airsweeper.detectors.fourfsk import SYNC_READERS
from airsweeper.listen import dpmr, m17
from airsweeper.listen.decoder import Call
from airsweeper.listen.sync import Transmission, receive
from airsweeper.synth import fourfsk as f
from airsweeper.synth import narrow_voice
from airsweeper.synth.dmr_data import signalling
from airsweeper.synth.m17 import packet


def test_dmr_basic_privacy_pi_header_is_obfuscated_and_keeps_audio(tmp_path):
    raw = bytes([0x68, 0x68, 9, 0, 0, 0, 0, *f.TALKGROUP.to_bytes(3)])
    iq = signalling(np.random.default_rng(9), [(0, raw)])
    rows, _ = listen_dmr.read(iq, 48000)
    [(_, _, link)] = rows
    assert link["type"] == "privacy header"
    assert link["algorithm"] == "Hytera basic" and link["key_id"] == 9
    assert link["protection"] == "obfuscated"
    assert link["encrypted"] is False and link["protected"] is False
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(audio, 0, 0.2, slot=1, talkgroup=str(f.TALKGROUP), code="CC 05")
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["privacy_evidence"] == "PI header"


def test_dmr_unknown_key_privacy_header_still_withholds_audio(tmp_path):
    raw = bytes([0x24, 0x10, 1, 9, 0, 0, 0, *f.TALKGROUP.to_bytes(3)])
    iq = signalling(np.random.default_rng(9), [(0, raw)])
    rows, _ = listen_dmr.read(iq, 48000)
    [(_, _, link)] = rows
    assert link["algorithm"] == "AES-128" and link["key_id"] == 1
    assert link["protection"] == "encrypted"
    assert link["protected"] is True and link["encrypted"] is True
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(audio, 0, 0.2, slot=1, talkgroup=str(f.TALKGROUP), code="CC 05")
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.encrypted is True and voice.wav is None
    assert fields["privacy_evidence"] == "PI header"


def test_dmr_dmra_basic_privacy_pi_header_is_obfuscated_and_keeps_audio(tmp_path):
    raw = bytes([0x00, 0x10, 1, 0, 0, 0, 0, *f.TALKGROUP.to_bytes(3)])
    iq = signalling(np.random.default_rng(10), [(0, raw)])
    rows, _ = listen_dmr.read(iq, 48000)
    [(_, _, link)] = rows
    assert link["algorithm"] == "basic" and link["key_id"] == 1
    assert link["protection"] == "obfuscated"
    assert link["protected"] is False and link["encrypted"] is False
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(audio, 0, 0.2, slot=1, talkgroup=str(f.TALKGROUP), code="CC 05")
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["privacy_evidence"] == "PI header"


def test_m17_lfsr_scrambler_is_scrambled_and_aes_is_encrypted():
    weak = list(m17.frames(packet("trial", encrypted=True)))
    assert weak
    fields = weak[0][1]
    assert fields["encryption_type"] == 1
    assert fields["protection"] == "scrambled" and fields["encrypted"] is False
    strong = list(m17.frames(packet("trial", encryption_type=2)))
    assert strong
    encrypted = strong[0][1]
    assert encrypted["encryption_type"] == 2
    assert encrypted["protection"] == "encrypted"
    matches = SYNC_READERS["m17"](receive(packet("trial", encrypted=True)))
    if matches:
        facts = matches[0].evidence.facts
        assert facts.get("protection") == "scrambled" and facts.get("encrypted") is False


def test_dpmr_scrambler_is_scrambled_and_keeps_frame_hex():
    weak = [fields for _, fields in dpmr.frames(receive(narrow_voice.dpmr(scrambled=True)))]
    assert weak
    assert all(
        fields["protection"] == "scrambled"
        and fields["encrypted"] is False
        and "frame_hex" in fields
        for fields in weak
    )
    clear = [fields for _, fields in dpmr.frames(receive(narrow_voice.dpmr()))]
    assert clear and all("protection" not in fields for fields in clear)


def _weak_pi_burst():
    raw = bytes([0x68, 0x68, 9, 0, 0, 0, 0, *f.TALKGROUP.to_bytes(3)])
    bits = np.unpackbits(np.frombuffer(raw, np.uint8))
    check = f.crc(bits, 0x1021, 16) ^ 0xFFFF ^ 0x6969
    return f.dmr_data(0, np.r_[bits, f.bits_of(check, 16)], f.BS_DATA)


def test_dmr_weak_pi_overrides_generic_protected_voice_lc(tmp_path):
    rng = np.random.default_rng(12)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    header = f.dmr_header(f.LC_HEADER, f.BS_DATA, 0x40)
    first = [idle, header, _weak_pi_burst(), idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    rows, _ = listen_dmr.read(iq, 48000)
    assert any(link.get("protected") and link["type"] == "voice link header" for _, _, link in rows)
    assert any(link.get("protection") == "obfuscated" for _, _, link in rows)
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        round(rows[0][0] * 48000),
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["privacy_evidence"] == "PI header"


def test_dmr_weak_pi_overrides_generic_protected_emb_indication(tmp_path):
    rng = np.random.default_rng(13)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    bursts = f.dmr_superframe(rng, f.BS_VOICE, 0)
    bursts[2][116:148] ^= 1
    pi_word = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | 2, 7), f.RESIDUE_16_7, 9)
    bursts[4][108:116], bursts[4][148:156] = pi_word[:8], pi_word[8:]
    bursts = [*bursts, *bursts]
    first = [idle, _weak_pi_burst(), *bursts, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert privacy and privacy[0][1]["type"] == "privacy header"
    assert privacy[0][1]["protected"] is True and "protection" not in privacy[0][1]
    assert any(link.get("protection") == "obfuscated" for _, _, link in rows)
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        round(min(rows[0][0], privacy[0][0]) * 48000),
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx, privacy)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["privacy_evidence"] == "PI header"


def test_checked_strong_pi_clears_decoder_weak_marker(tmp_path):
    raw = bytes([0x24, 0x10, 1, 9, 0, 0, 0, *f.TALKGROUP.to_bytes(3)])
    rows, _ = listen_dmr.read(signalling(np.random.default_rng(9), [(0, raw)]), 48000)
    tx = Transmission(0, 48000, 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        0,
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
        protection="obfuscated",
        key_source="default",
        encrypted=False,
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.encrypted is True and voice.wav is None
    assert voice.protection is None and voice.key_source is None
    assert "protection" not in fields and "key_source" not in fields


def test_dmr_decoder_weak_protection_overrides_generic_protected_voice_lc(tmp_path):
    rng = np.random.default_rng(14)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    header = f.dmr_header(f.LC_HEADER, f.BS_DATA, 0x40)
    first = [idle, header, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    rows, _ = listen_dmr.read(iq, 48000)
    assert any(link.get("protected") and link["type"] == "voice link header" for _, _, link in rows)
    assert not any(link.get("protection") for _, _, link in rows)
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        round(rows[0][0] * 48000),
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
        protection="obfuscated",
        key_source="default",
        encrypted=False,
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["key_source"] == "default"
    assert fields["privacy_evidence"] == "decoder event"


def test_dmr_decoder_weak_protection_overrides_generic_protected_emb_indication(tmp_path):
    rng = np.random.default_rng(15)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    bursts = f.dmr_superframe(rng, f.BS_VOICE, 0)
    bursts[2][116:148] ^= 1
    pi_word = f.by_rows(f.bits_of(f.COLOUR << 3 | 4 | 2, 7), f.RESIDUE_16_7, 9)
    bursts[4][108:116], bursts[4][148:156] = pi_word[:8], pi_word[8:]
    bursts = [*bursts, *bursts]
    first = [idle, *bursts, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    privacy = []
    rows, _ = listen_dmr.read(iq, 48000, privacy=privacy)
    assert not rows
    assert privacy and privacy[0][1]["protected"] is True and "protection" not in privacy[0][1]
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        round(privacy[0][0] * 48000),
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
        protection="obfuscated",
        key_source="default",
        encrypted=False,
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx, privacy)
    assert voice.wav == audio and voice.encrypted is False
    assert fields["protection"] == "obfuscated" and fields["key_source"] == "default"


def test_strong_decoder_event_clears_weak_marker_with_generic_lc(tmp_path):
    rng = np.random.default_rng(16)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    header = f.dmr_header(f.LC_HEADER, f.BS_DATA, 0x40)
    first = [idle, header, idle]
    iq = f.dmr_iq(f.dmr_downlink(rng, first, [idle] * len(first)))
    rows, _ = listen_dmr.read(iq, 48000)
    tx = Transmission(0, len(iq), 0, "dmr")
    audio = tmp_path / "voice.wav"
    call = Call(
        audio,
        round(rows[0][0] * 48000),
        0.2,
        slot=1,
        source=str(f.SOURCE),
        talkgroup=str(f.TALKGROUP),
        code="CC 05",
        protection="obfuscated",
        key_source="default",
        encrypted=True,
    )
    [(voice, fields)] = listen_dmr.voice_calls([call], rows, tx)
    assert voice.encrypted is True and voice.wav is None
    assert voice.protection is None and voice.key_source is None
    assert "protection" not in fields and "key_source" not in fields
