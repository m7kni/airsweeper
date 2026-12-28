"""Invented speech through the same disclosure check as quotes and sends."""

import pytest

from airsweeper.listen_embed import safe


def eligible(text, *, field="Transcript", protocol="dmr", **fields):
    return safe(
        {
            "field": field,
            "text": text,
            "name": protocol,
            "fields": {"encrypted": False, **fields},
            "path": "example.iq",
            "mp3": "example.mp3",
        }
    )


@pytest.mark.parametrize("code", ["CH16", "FL35", "BA12", "10/4", "5/9"])
def test_radio_code_in_clear_speech(code):
    assert eligible(f"Please confirm {code}")
    assert not eligible(f"Please confirm {code} at grid AA00aa")


def test_short_numbered_speech_is_not_message_prose():
    assert eligible("Go to 3")
    assert eligible("Turn 90° left at 11:20")
    assert eligible("Runway 21, 14:35 local")
    assert eligible("Squawk zero zero zero zero")
    assert eligible("EX-7, runway 21 at 13:45, climb to level 230.")
    assert eligible("Two two two, maintain 125.75")
    assert eligible("Pilote numéro trois", protocol="airband-am", encrypted=None)
    assert not eligible("Go to 3", field="Message")
    assert eligible("EX-7, runway 21 at 13:45, climb to level 230.", field="Message")


@pytest.mark.parametrize(
    "fields",
    [
        {"encrypted": True},
        {"privacy": "encrypted"},
        {"privacy": "protected"},
        {"facts": {"protected": True}},
        {"decoded": {"longitude": 0}},
        {"decoded": {"encrypted": True}},
        {"facts": {"privacy": "protected"}},
    ],
)
def test_protected_or_positioned_speech(fields):
    assert not eligible("Please move the vehicle", **fields)


@pytest.mark.parametrize(
    "text",
    [
        "Go now!",
        "1, 2.",
        "Listen to example.mp3",
        "Location is 0.25, -0.50",
        "Point is 0.2500 0.5000",
        "Position 0.25, -0.50.",
        "Position 0 degrees 15.25 minutes",
        "At 0.25 N and 0.50 W",
        "Point N00 20.1 E000 30.2",
        "At zero degrees five minutes north",
        "Turn to 0° 15\u2032 north",
        "Read grid reference AA 000 000",
        "Look at AA001122",
        "Look at HA 00 00",
        "Meet at AA00aa",
        "Check https://example.org now",
        "Try example.org/help now",
        "Send to demo@example.org",
        "Yes, yes! Yes yes yes yes",
        "Stand by now. " * 5,
    ],
)
def test_refuse_whole_reading(text):
    assert not eligible(text)


@pytest.mark.parametrize(
    "fields",
    [{"encrypted": None}, {"privacy": "unknown"}, {"decoded": {"encrypted": None}}],
)
def test_unknown_privacy_needs_legible_sentences(fields):
    assert eligible("Please move the vehicle", **fields)
    assert eligible("Turn left now. Stop at the gate.", **fields)
    for text in (
        "Go to 3",
        "3 4 5 6",
        "One two three",
        "Please please please",
        "The and the",
        "The and is",
        "Please trrrr xx zz",
        "Call the car. Call the car.",
        "Please move the car. Bzzzt.",
        "Please move the car. " + "Brr " * 26,
        "Move the car to 0.25, -0.50",
        "Contact the team at example.org",
    ):
        assert not eligible(text, **fields)


@pytest.mark.parametrize(
    "suffix",
    [
        "test page",
        "testing",
        "heartbeat",
        "selftest",
        "testalarm",
        "meet at 000000/000000",
        "see what3words",
        "see ///made.up.point",
        "email demo@example.org",
        "call at www.example.org",
        "see grid AA00aa",
        "0.25, -0.50",
        "00 degrees 10 minutes",
        "0000.00N 00000.00W",
    ],
)
def test_message_markers_exclude_whole_sentence(suffix):
    assert not eligible("Please send 2 crews to gate 12 " + suffix, field="Message")
