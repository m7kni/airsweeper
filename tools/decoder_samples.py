"""Run via just image-decoder-samples, inside the release image only.

Not every invented waveform carries a valid message. For these negative
controls require a successful file read, not a banner or a zero exit alone.
Keep decoder output inside the container.
"""

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

from airsweeper import decoder_programs, listen_amateur, listen_sensors, listen_sondes, listen_space
from airsweeper.decoder_process import execute
from airsweeper.listen.decoder import Dsd
from airsweeper.listen.pool import decoder_pool
from airsweeper.listen_devices import FLDIGI
from airsweeper.synth import (
    amateur,
    fourfsk,
    hdlc,
    orbcomm,
    paging,
    satellite,
    sensors,
    sondes,
    weak_modes,
)

BUNDLE = Path("/opt/decoders")
FLDIGI_LAUNCHER = Path("/usr/local/bin/fldigi-benchmark")
IN_ACCESS = 0x01
IN_OPEN = 0x20
# Some adapters report a transport failure on either stream but still exit zero.
REJECTED = re.compile(
    rb"(?im)^\s*usage:|error running command|does not exist!|"
    rb"\b(?:unknown|unrecogni[sz]ed|inactive|failed|disabled|invalid) (?:option|adapter|pipeline)\b|"
    rb"\b(?:adapter|pipeline)[: ]+(?:is )?(?:inactive|disabled|failed|unknown|unrecogni[sz]ed)\b"
)


@contextmanager
def require_read(path, mask=IN_ACCESS):
    """Require a read of the input, or an open of the selected program by its loader."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "cannot monitor sample")
    try:
        if libc.inotify_add_watch(fd, os.fsencode(path), mask) < 0:
            raise OSError(ctypes.get_errno(), "cannot watch sample")
        yield
        try:
            event = os.read(fd, 4096)
        except BlockingIOError:
            event = b""
        if not int.from_bytes(event[4:8], sys.byteorder) & mask:
            raise ValueError("selected file not used")
    finally:
        os.close(fd)


def run(source, args, *, stdin=False):
    work = source.parent
    with source.open("rb") as data, require_read(source):
        result = execute(
            args,
            cwd=work,
            env=dict(os.environ, HOME=str(work), XDG_CONFIG_HOME=str(work / ".config")),
            timeout=60,
            memory_gib=16 if args[0].endswith("iridium-extractor") else 4,
            input=None,
            stdin=data if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            fatal_output=b"thread_body_wrapper :error: ERROR thread[",
        )
    if REJECTED.search(result.stderr) or REJECTED.search(result.stdout):
        raise ValueError("pipeline failed")
    return result.stdout


def audio(work, rate, sound, name="input.wav"):
    path = work / name
    wavfile.write(path, rate, (sound * (15000 / np.max(abs(sound)))).astype("<i2"))
    return path


def discriminator(iq):
    return np.angle(iq[1:] * iq[:-1].conj())


def voice(work, program):
    iq = fourfsk.make_dstar(np.random.default_rng(1), 2)
    path = audio(work, fourfsk.RATE, discriminator(iq))
    (work / "calls").mkdir()
    command = Dsd().command("dstar", Path(path.name))
    if program.name == "dsd-pool":
        with decoder_pool(program, forward_program=True) as pool, require_read(path):
            pool.execute(command, work, 2)
    else:
        run(path, [str(program), *command[1:]])
    if not (work / "events").is_file():
        raise ValueError("no event log")


def weak(work, program):
    rng = np.random.default_rng(1)
    if program.name == "wsprd":
        path = audio(work, 12000, rng.normal(size=120 * 12000), "260101_0000.wav")
        run(path, [str(program), "-H", "-f", "14.0", path.name])
        return
    ft8 = program.name == "jt9"
    iq = (amateur.ft8 if ft8 else weak_modes.js8)(rng, 15)
    sound = (iq * np.exp(2j * np.pi * np.arange(len(iq)) / 8)).real
    path = audio(work, 12000, sound, "260101_000000.wav")
    flags = ["-8", "-p", "15"] if ft8 else ["-8", "-b", "A"]
    output = run(path, [str(program), *flags, "-m", "1", path.name])
    if ft8 and amateur.MESSAGE.encode() not in output:
        raise ValueError("missing FT8 message")


def js8py(work, program):
    path = work / "frame"
    path.write_text("000000 -10  0.0 1500 A  aabbccddeeff         2\n")
    # Use the reader's exact JS8Py adapter, including isolated Python imports.
    adapter = (
        """
import js8py
from pathlib import Path
if not Path(js8py.__file__).resolve().is_relative_to('/opt/decoders/root/tools/js8env'):
    raise SystemExit(1)
"""
        + listen_amateur._JS8_PARSE
    )
    result = run(path, [str(program), "-I", "-c", adapter], stdin=True)
    frame = json.loads(result)
    if len(bytes.fromhex(frame["frame_hex"])) != 9 or frame["thread"] != 2:
        raise ValueError("invalid JS8 frame")


def sensor(work, program):
    rng = np.random.default_rng(7)
    generator = next(g for g in sensors.GENERATORS if g.type == "sensor-weather")
    iq = generator.make(rng, 1)
    iq = iq + 0.001 * (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size))
    # Check file consumption independently of the reader's pipe and decoded report.
    source = work / "weather.cs16"
    samples = np.ascontiguousarray(iq, dtype=np.complex64).view(np.float32)
    (samples * (28000 / np.max(abs(iq)))).astype("<i2").tofile(source)
    rate = int(generator.rate_hz)
    run(source, [str(program), "-r", "cs16:-", "-s", str(rate), "-F", "json"], stdin=True)
    if not any(listen_sensors.read(iq, rate, "sensor-rtl433")):
        raise ValueError("missing weather report")


def radio_sonde(work, program):
    mode, flags = next(
        (mode, flags)
        for mode, (name, *flags) in listen_sondes.PROGRAMS.items()
        if name == program.name
    )
    generator = next(g for g in sondes.GENERATORS if g.type == mode)
    iq = generator.make(np.random.default_rng(3), 3)
    rate = 96000 if mode in ("m10", "m20") else 48000
    path = audio(work, rate, resample_poly(discriminator(iq), rate, int(generator.rate_hz)))
    run(path, [str(program), *flags, "--json"], stdin=True)


def space(work, program):
    rng = np.random.default_rng(4)
    source = work / "input.c64"
    if program.name == "iridium-extractor":
        iq = resample_poly(satellite.iridium(rng, 1), 10, 1)
        args = ["--offline", "-f", "cf32_le", "-r", "2000000", "-c", "1624500000", source.name]
    elif program.name == "gr_satellites":
        folder = work / ".gr_satellites"
        folder.mkdir()
        (folder / "config.ini").write_text("[Groundstation]\nsubmit_tlm = false\n")
        definition = work / "test.yml"
        definition.write_text(
            "name: Test\nnorad: 1\ndata:\n  Test: unknown\n"
            "transmitters:\n  Test:\n    frequency: 100000000\n    modulation: AFSK\n"
            "    af_carrier: 1700\n    deviation: 500\n"
            "    baudrate: 1200\n    framing: AX.25\n    data:\n      - Test\n"
        )
        iq = hdlc.ax25_1200(rng, 2)
        args = [
            str(definition),
            "--rawfile",
            source.name,
            "--iq",
            "--samp_rate",
            "48000",
            "--kiss_out",
            "result.kiss",
        ]
    else:
        settings = work / ".config/satdump/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"satdump_general":{"kepler_update_interval":{"value":"Never"}}}')
        if program.name == "satframe":
            from airsweeper import listen_aero

            source = work / listen_aero.INPUT
            rng.normal(size=2 * listen_aero.SAMPLE_RATE).astype("<f4").tofile(source)
            run(source, listen_aero.offline_command([program.name, listen_aero.PIPELINE]))
            return
        iq = resample_poly(orbcomm.downlink(rng, 4), 5, 2)
        args = [
            "pipeline",
            "orbcomm_stx",
            "baseband",
            source.name,
            str(work),
            "--samplerate",
            "96000",
            "--baseband_format",
            "cf32",
        ]
    iq.astype("<c8").tofile(source)
    run(source, [str(program), *args])
    if program.name == "gr_satellites" and not (work / "result.kiss").exists():
        raise ValueError("missing KISS output")


def streams(work, program):
    rng = np.random.default_rng(5)
    path = work / "input.raw"
    if program.name == "leandvb":
        rng.normal(size=500000).astype("<f4").tofile(path)
        args = ["--f32", "-f", "500000", "--sr", "125000", "--cr", "1/2"]
    elif program.name == "multimon-ng":
        iq = paging.make_flex(rng, 4)
        pcm = resample_poly(discriminator(iq), 22050, paging.RATE)
        (pcm * 10000).astype("<i2").tofile(path)
        args = ["-v", "1", "-q", "-c", "-t", "raw", "-a", "FLEX_NEXT", "-"]
    elif program.name == "tetrapol_dump":
        rng.integers(0, 2, size=16000, dtype=np.uint8).tofile(path)
        args = []
    else:
        path.write_text("RWA: i-100-t1 500 1624500000 A:OK I:1 100% 1.0 444 [" + "01" * 222 + "]\n")
        flags = ["-e", "-p", "--filter", "IridiumBCMessage", "-o", "json"]
        run(path, ["python3", "-I", "-c", listen_space._PARSER, str(program), *flags], stdin=True)
        return
    run(path, [str(program), *args], stdin=True)


def files(work, program):
    rng = np.random.default_rng(6)
    if program.name == "atest":
        path = audio(work, 48000, discriminator(hdlc.ax25_1200(rng, 3)))
        if b"TEST1" not in run(path, [str(program), "-B", "1200", "-h", "-F", "0", path.name]):
            raise ValueError("missing packet")
    elif program.name == "ffmpeg-video":
        path = work / "frame.rgb"
        path.write_bytes(rng.bytes(32 * 32 * 3))
        output = run(
            path,
            [
                str(program),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                "32x32",
                "-i",
                path.name,
                "-f",
                "rawvideo",
                "-",
            ],
        )
        if output != path.read_bytes():
            raise ValueError("wrong video frame")
    else:
        path = audio(work, 8000, rng.normal(size=32000))
        run(
            path,
            [
                str(program),
                "--home-dir",
                str(work),
                "--benchmark-modem",
                str(FLDIGI["psk63"]),
                "--benchmark-frequency",
                "1500",
                "--benchmark-input",
                str(path),
                "--benchmark-output",
                str(work / "text"),
            ],
        )
        if not (work / "text").exists():
            raise ValueError("missing benchmark output")


CASES = {
    files: ("atest", "ffmpeg-video", "fldigi-benchmark"),
    voice: ("dsd-fme", "dsd-fme-neo", "dsd-pool"),
    radio_sonde: ("dfm09mod", "rs41mod", "m10mod", "m20mod"),
    weak: ("js8", "jt9", "wsprd"),
    js8py: ("js8py",),
    sensor: ("rtl_433",),
    space: ("gr_satellites", "iridium-extractor", "satdump", "satframe"),
    streams: ("iridium-parser.py", "leandvb", "multimon-ng", "tetrapol_dump"),
}


def selected(name, relative):
    """Match the reader's lookup to the manifest, not merely a name on PATH."""
    item = decoder_programs.PROGRAMS.get(name)
    if item is None:
        raise ValueError("unregistered program")
    if item.location == "kit":
        raise ValueError("not a decoder")
    root = BUNDLE / "root"
    target = "python3" if name == "js8py" else name
    found = decoder_programs.find(target, readable_script=True)
    if not found:
        raise ValueError("missing program")
    launcher = Path(found)
    payload = (root / relative).resolve(strict=True)
    if not payload.is_relative_to(root):
        raise ValueError("invalid payload path")
    if name == "js8py":
        # The adapter checks the imported module, not the Python executable.
        if payload != root / "tools/js8env" or not payload.is_dir():
            raise ValueError("invalid module directory")
        return launcher, nullcontext()
    if not payload.is_file() or payload.name != ("ffmpeg" if name == "ffmpeg-video" else name):
        raise ValueError("incorrect program file")
    # The image wraps only fldigi in Xvfb. Still watch the original payload.
    display_wrapper = name == "fldigi-benchmark" and launcher == FLDIGI_LAUNCHER
    if display_wrapper:
        if launcher.is_symlink():
            raise ValueError("wrong display launcher selected")
    elif launcher != BUNDLE / "bin" / name and launcher.resolve() != payload:
        raise ValueError("wrong launcher selected")
    return launcher, require_read(payload, IN_OPEN)


def main(inventory):
    if os.geteuid() != 10001:
        raise SystemExit("expected the image user")
    expected = {
        name for name, item in inventory.items() if item["result"] in ("candidate", "included")
    }
    cases = {name: check for check, names in CASES.items() for name in names}
    if not expected or expected != cases.keys():
        raise SystemExit(f"sample inventory mismatch: {sorted(expected ^ cases.keys())}")
    failed = False
    for name, check in cases.items():
        try:
            path, watch = selected(name, inventory[name]["path"])
            with TemporaryDirectory() as tmp, watch:
                check(Path(tmp), path)
        except (ImportError, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{name}: failed ({type(error).__name__})", flush=True)
            failed = True
        else:
            print(f"{name}: sample passed", flush=True)
    return int(failed)


def check_inventory(inventory):
    """Check the installed CLI against the same manifest used for the sample runs."""
    report = subprocess.run(
        ["airsweeper", "decoder-programs", "--json"],
        capture_output=True,
        check=True,
        timeout=45,
    )
    rows = {row["program"]: row for row in json.loads(report.stdout)["programs"]}
    for name, item in inventory.items():
        if item["result"] not in ("candidate", "included"):
            continue
        row = rows.get(name)
        # rtl_433 reports its release banner rather than the source revision.
        version = item["version"]
        if name == "rtl_433":
            version = version.split("-", 1)[0]
        if (
            not row
            or row["availability"] != "present"
            or row["source"] != "installed"
            or row["version"] != version
            or bool(row["readers"]) != (name not in ("ffmpeg-video", "tetrapol_dump"))
        ):
            raise SystemExit(f"{name}: incorrect CLI inventory")
    print("CLI inventory matches the bundle", flush=True)


if __name__ == "__main__":
    # The entry point is PID 1, so do not rely on default signal termination.
    signal.signal(signal.SIGALRM, lambda *_: sys.exit("decoder sample deadline exceeded"))
    signal.alarm(600)
    manifest = Path("/usr/share/doc/airsweeper/decoder-manifest.json")
    programs = json.loads(manifest.read_bytes())["programs"]
    check_inventory(programs)
    sys.exit(main(programs))
