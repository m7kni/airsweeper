"""Private rtl_sdr-style child. Never load librtlsdr in the application.

One handle for off, identity, optional power, samples and final off. A separate
rtl_biast invocation could instead open a different stick after a USB change.
"""

from __future__ import annotations

import argparse
import ctypes as c
import os
import signal
import sys
from ctypes.util import find_library
from typing import Any


def _check(code: int) -> None:
    if code != 0:
        raise OSError("RTL-SDR refused a setting")


def _inventory(lib: Any) -> list[bytes]:
    names = []
    for index in range(lib.rtlsdr_get_device_count()):
        serial = c.create_string_buffer(256)
        status = lib.rtlsdr_get_device_usb_strings(index, None, None, serial)
        names.append(serial.value if status == 0 else b"")
    return names


def _power(lib: Any, device: c.c_void_p, enabled: bool) -> None:
    try:
        _check(lib.rtlsdr_set_bias_tee(device, int(enabled)))
    except AttributeError, OSError:
        print("RTL-SDR antenna power failed.", file=sys.stderr)
        raise
    print("Bias requested." if enabled else "Bias reset.", file=sys.stderr)


def _receive(lib: Any, args: argparse.Namespace) -> None:
    names = _inventory(lib)
    if args.list:
        for i, name in enumerate(names):
            if name and name.isascii() and name.decode().isprintable():
                print(f"{i}: RTL, SN: {name.decode()}", file=sys.stderr)
        return
    name = args.d.encode()
    if args.power and (not name or args.D or not all(names)):
        print("No matching devices found.", file=sys.stderr)
        raise OSError("cannot establish identity")
    if name and not args.power and name not in names:
        # Keep rtl_sdr's unambiguous short selection only for unpowered use.
        matches = [item for item in names if item.startswith(name) or item.endswith(name)]
        if len(matches) == 1:
            name = matches[0]
    if name and names.count(name) != 1:
        print("No matching devices found.", file=sys.stderr)
        raise OSError("ambiguous serial")
    index = names.index(name) if name else 0
    device = c.c_void_p()
    _check(lib.rtlsdr_open(c.byref(device), index))
    try:
        _power(lib, device, False)
        if name:
            vendor, product, actual = (c.create_string_buffer(256) for _ in range(3))
            _check(lib.rtlsdr_get_usb_strings(device, vendor, product, actual))
            if actual.value != name:
                print("No matching devices found.", file=sys.stderr)
                raise OSError("wrong stick")
            # Osmocom identifies the V4 by both strings. A generic tuner ID
            # alone says nothing about what the board connects to GPIO 0.
            if args.power and (vendor.value, product.value) != (b"RTLSDRBlog", b"Blog V4"):
                print("RTL-SDR antenna power failed.", file=sys.stderr)
                raise OSError("unsupported RTL-SDR antenna power model")
        if args.D:
            _check(lib.rtlsdr_set_direct_sampling(device, args.D))
            if lib.rtlsdr_get_direct_sampling(device) != args.D:
                raise OSError("direct sampling readback failed")
            print(
                f"Enabled direct sampling mode, input {args.D}/{'I' if args.D == 1 else 'Q'}.",
                file=sys.stderr,
            )
        _check(lib.rtlsdr_set_sample_rate(device, args.s))
        _check(lib.rtlsdr_set_center_freq(device, args.f))
        if not args.D:
            _check(lib.rtlsdr_set_tuner_gain_mode(device, int(args.g != 0)))
            if args.g:
                _check(lib.rtlsdr_set_tuner_gain(device, round(args.g * 10)))
        if args.p:
            _check(lib.rtlsdr_set_freq_correction(device, args.p))
            print(f"Tuner error set to {args.p} ppm.", file=sys.stderr)
        _check(lib.rtlsdr_reset_buffer(device))
        try:
            if args.power:
                _power(lib, device, True)
            buf = c.create_string_buffer(16384)
            size = c.c_int()
            remaining = args.n * 2
            while not args.n or remaining > 0:
                _check(lib.rtlsdr_read_sync(device, buf, len(buf), c.byref(size)))
                if not 0 < size.value <= len(buf):
                    raise OSError("short read")
                data = buf.raw[: size.value]
                while data:
                    data = data[os.write(1, data) :]
                remaining -= size.value
        finally:
            if args.power:
                # Do not let a stop arriving at natural EOF interrupt the final reset.
                try:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                finally:
                    _power(lib, device, False)
    finally:
        lib.rtlsdr_close(device)


def _stop(*_: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(0)


def main() -> int:
    """Run one inventory or receive request with no raw driver diagnostics returned."""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--power", action="store_true")
    parser.add_argument("-d", default="")
    parser.add_argument("-D", type=int, choices=(1, 2), metavar="direct_sampling_mode")
    for option in ("-s", "-f", "-p", "-n"):
        parser.add_argument(option, type=int, default=0)
    parser.add_argument("-g", type=float, default=0)
    parser.add_argument("output", nargs="?")
    if "-h" in sys.argv:
        parser.print_help(sys.stderr)
        return 0
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _stop)
    try:
        name = find_library("rtlsdr")
        if not name:
            return 1
        _receive(c.CDLL(name), args)
    except OSError, AttributeError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
