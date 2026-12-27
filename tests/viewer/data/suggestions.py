"""Invented name suggestions for the viewer API and browser."""

CHANNEL = "channel:dmr:451000000"
GROUP = "dmr-group::EX-TG7"
RADIO = "dmr-radio::EX-101"


def candidate(name="EX Lantern"):
    return {
        "name": name,
        "source": "Example notebook",
        "version": "1",
        "for": ["Same shift", "Same channel"],
        "against": ["A shared channel"],
    }


def targets():
    return [
        {"identity": GROUP, "uses": 4, "candidates": [candidate("EX Lamps")]},
        {
            "channel": {"protocol": "dmr", "hz": 451000000},
            "tunings": [{"protocol": "dmr", "hz": 451000400}],
            "uses": 12,
            "candidates": [candidate(), candidate("EX Wick")],
        },
        {"identity": RADIO, "uses": 1, "candidates": [candidate("EX Desk")]},
    ]
