"""DVB-T transmission parameters only, ETSI EN 300 744 section 4.6."""

from dataclasses import asdict

from airsweeper import dvbt

NAME = "dvbt-tps"
VERSION = 1
MODES = (NAME,)


def read(iq, rate, mode):
    """Look for an even/odd signalling pair without reading transport data."""
    if mode != NAME or rate < 8_000_000:
        raise ValueError("expected an 8 MHz DVB-T channel")
    # The longest frame lasts 76 ms. Include four to allow a partial start.
    window = iq[: rate * 320 // 1000]
    if result := dvbt.search(window, rate):
        yield (
            0.0,
            None,
            {
                **asdict(result),
                "type": NAME,
                "certainty": "measured",
                "metadata_only": True,
                "timing": "window",
                "time_window_s": len(window) / rate,
                "modulation": "OFDM",
            },
        )
