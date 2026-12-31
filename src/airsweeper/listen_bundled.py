"""Explicit offline decoders. None is selected by the harvest or by tool discovery."""

import json
import subprocess
import tempfile

import numpy as np

from airsweeper import (
    decoder_programs,
    diagnostics,
    listen_dab_cli,
    listen_sonde_cli,
    listen_space_sniffers,
)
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

        for delay, check, fields in listen_acars.read(iq, rate, "acars"):
            # Only report which application passed its own check. In particular,
            # do not keep the input block, the echoed text or the decoded message.
            if kind := application(fields):
                yield delay, check + " and ARINC 622 CRC", {"application": kind}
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


def run(args, data, **settings):
    """Pass private bytes through pipes, not arguments, logs or persistent files."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            return diagnostics.run_program(
                args,
                input=data,
                cwd=folder,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=diagnostics.decoder_env(HOME=folder, **settings),
                check=True,
                timeout=30,
            ).stdout
        except FileNotFoundError:
            raise ReaderError(f"{args[0]} is not on PATH") from None
        except OSError, subprocess.SubprocessError:
            raise ReaderError(f"{args[0]} failed") from None


def soft_words(tones, cr):
    """Return eight SF8 nibbles per code block. The caller still checks the payload CRC."""
    powers = (np.abs(tones) ** 2).astype(np.float32)
    result = run(["meshcore-phy"], bytes([cr]) + powers.tobytes())
    if len(result) * (4 + cr) != len(tones) * 8 or any(x > 15 for x in result):
        raise ReaderError("invalid meshcore-phy output")
    return result


def application(item):
    """Extend complete checked ACARS blocks with CRC-valid ARINC 622 applications only."""
    text = item.get("text", "")
    label = item.get("label")
    if (
        item.get("more")
        or label not in ("B6", "BA", "A6", "AA", "H1")
        or not text.isascii()
        or not text.isprintable()
        or not any(prefix in text for prefix in (".ADS", ".AT1"))
    ):
        return
    direction = "d" if item["direction"] == "downlink" else "u"
    raw = run(["decode_acars_apps"], f"{direction} {label} {text}\n".encode(), LA_JSON="1")
    echo, separator, payload = raw.partition(b"\n")
    if echo != text.encode() or not separator:
        raise ReaderError("invalid libacars output")
    if not payload.strip():
        return
    try:
        app = json.loads(payload).get("arinc622")
    except ValueError, AttributeError:
        raise ReaderError("invalid libacars JSON") from None
    if not isinstance(app, dict) or app.get("crc_ok") is not True:
        return
    for key in ("adsc", "cpdlc"):
        message = app.get(key)
        if isinstance(message, dict) and message.get("err") is False:
            return key
