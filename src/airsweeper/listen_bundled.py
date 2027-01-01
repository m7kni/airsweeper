"""Explicit offline decoder modes."""

import numpy as np

from airsweeper import (
    decoder_programs,
    listen_dab_cli,
    listen_sonde_cli,
    listen_space_sniffers,
)
from airsweeper.listen_acars_apps import application, application_hint, run
from airsweeper.listen_readers import ReaderError

VERSION = 1
OFFLINE_DECODERS = {
    "dab-cli": (listen_dab_cli.NAME, listen_dab_cli.RATE),
    **{
        mode: (command[0], listen_sonde_cli.RATE)
        for mode, command in listen_sonde_cli.IQ_PROGRAMS.items()
    },
    "iridium-sniffer": ("iridium-sniffer", 1000000),
    "inmarsat-sniffer": ("inmarsat-sniffer", 12000),
    "acars-apps": ("decode_acars_apps", 48000),
    "meshcore-soft": ("meshcore-phy", 250000),
    "rds2": ("redsea", 480000),
    "ft4-lib": ("decode_ft8", 12000),
    "ft8-lib": ("decode_ft8", 12000),
    "freedv-rade": ("rade_rx_iq", 12000),
}


def require(mode):
    program, _ = OFFLINE_DECODERS[mode]
    if mode in listen_sonde_cli.IQ_PROGRAMS:
        if not listen_sonde_cli.iq_program(mode):
            raise ReaderError(f"{program} missing: check PATH or AUTORX_DIR")
    elif mode in listen_space_sniffers.SNIFFERS:
        listen_space_sniffers.check_sniffer(program)
    elif mode == "dab-cli":
        status = listen_dab_cli.status()
        if status != "available":
            raise ReaderError(f"{program} {status}")
    elif not decoder_programs.find(program):
        raise ReaderError(f"{mode} needs {program} on PATH")


def read(iq, rate, mode, start, hz):
    """Run only the selected helper, even if both decoder suites are installed."""
    if mode == "dab-cli":
        yield from listen_dab_cli.read(iq, rate, mode)
        return
    if mode in listen_sonde_cli.IQ_PROGRAMS:
        yield from listen_sonde_cli.read(iq, rate, mode)
        return
    if mode in listen_space_sniffers.SNIFFERS:
        channel = "iridium" if mode == "iridium-sniffer" else "inmarsat-c"
        yield from listen_space_sniffers.read(iq, rate, channel, centre=hz)
        return
    require(mode)
    if mode == "rds2":
        from airsweeper import listen_redsea

        yield from listen_redsea.read(iq, rate, mode)
    elif mode == "acars-apps":
        from airsweeper import listen_acars

        for delay, check, fields in listen_acars.read(iq, rate, "acars", applications=False):
            # This explicit mode remains a presence-only check.
            if application_hint(fields) == "arinc622" and (app := application(fields)):
                yield delay, check + " and ARINC 622 CRC", {"application": app["application"]}
    elif mode == "meshcore-soft":
        from airsweeper import listen_devices, listen_mesh

        rows = listen_devices._windows(iq, rate, "meshcore", "mesh", listen_mesh, soft=soft_words)
        for delay, check, fields, _, _ in rows:
            if fields["payload_checked"]:
                yield delay, check, {**fields, "decisions": "MeshCoreSniffer soft"}
    else:
        from airsweeper import listen_amateur

        if mode == "freedv-rade":
            yield from listen_amateur._observations(
                iq, rate, 30, lambda x: listen_amateur._rade(x, rate)
            )
        else:
            yield from listen_amateur._wsjt(iq, rate, mode, start, hz)


def soft_words(tones, cr):
    """Return eight SF8 nibbles per code block. The caller still checks the payload CRC."""
    powers = (np.abs(tones) ** 2).astype(np.float32)
    result = run(["meshcore-phy"], bytes([cr]) + powers.tobytes())
    if len(result) * (4 + cr) != len(tones) * 8 or any(x > 15 for x in result):
        raise ReaderError("invalid meshcore-phy output")
    return result
