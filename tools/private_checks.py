"""Private, local checks. Only counts may cross the output boundary."""

import os
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path


def _hil(config: Path) -> Iterator[bool]:
    from airsweeper import sources
    from airsweeper.config import load
    from airsweeper.sources import lock

    # Never fall back to discovery or the capabilities published by another user.
    for radio in load(config).radios:
        try:
            # A planned claim can displace a live listener. Only take an idle radio.
            with closing(sources.open_source(radio, live=lock.Live(radio))) as source:
                info = source.describe()
            yield bool(info.rates) and (not radio.rate_hz or radio.rate_hz in info.rates)
        except OSError, sources.SourceError:
            yield False


def _corpus(manifest: Path) -> Iterator[bool]:
    from airsweeper.examine import Examiner
    from airsweeper.sigmf import Reader, RecordingError, read_meta

    for row in manifest.read_text(encoding="utf-8").splitlines():
        if not row or row.startswith("#"):
            continue
        expected, _, name = row.partition("\t")
        if not expected or not name:
            yield False
            continue
        path = manifest.parent / name
        try:
            with Reader(path.parent, read_meta(path)) as reader:
                result = Examiner(reader, serial=True).run()
            yield not result.errors and any(o.named.type == expected for o in result.observations)
        except OSError, ValueError, RecordingError:
            yield False


def main() -> int:
    check, *args = sys.argv[1:]
    if args == ["--help"]:
        if check == "hil":
            print("just hil-check CONFIG: open each configured idle radio and check its rates")
        else:
            print(
                "just corpus-check MANIFEST: one expected type, tab and SigMF metadata path per line"
            )
        return 0

    # Silence even native drivers and detector subprocesses before importing them.
    with os.fdopen(os.dup(1), "w") as report, open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        passed = failed = 0
        try:
            if len(args) == 1:
                cases = _hil if check == "hil" else _corpus
                for ok in cases(Path(args[0])):
                    if ok:
                        passed += 1
                    else:
                        failed += 1
        except OSError, ValueError, ImportError:
            failed += 1
        if not passed and not failed:
            failed = 1
        print(f"passed={passed} failed={failed}", file=report)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
