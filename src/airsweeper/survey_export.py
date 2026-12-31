"""Preview or save a static survey from a local SQLite catalogue."""

import argparse
import os
import sqlite3
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

# Every catalogue column needs a decision here. These columns are never read.
# The sole approved input, signal.centre_hz, is shared only as a band count.
_WITHHELD = {
    "radio": "id label driver",
    "pass": "id name settings started finished",
    "recording": (
        "id name radio pass centre_hz rate_hz usable_hz start seconds format gain dropped"
        " state attempts error bytes synthetic scale visit part"
    ),
    "analysis": (
        "recording code_version survey_version finished took_s floor_db clip not_examined"
        " turned_off errors"
    ),
    "signal": "id width_hz type certainty first last visits best_snr_db disputed unknown_group suspect",
    "signal_type": "signal type certainty visits last",
    "observation": (
        "id recording signal low_hz high_hz centre_hz snr_db peak_db duty bursts type certainty"
        " disputed hint examined inside capped measurements teeth spans found basis"
    ),
    "evidence": "id observation detector version type certainty score facts error",
    "content": "observation detector text",
    "unknown_group": "id signature size",
    "status": "part state detail updated",
}

_BAND_HZ = 1_000_000
_SCHEMA_ERROR = "Unreviewed catalogue schema. No survey was written."
_SUMMARY = (
    "Shared fields: 1 MHz frequency ranges and signal counts. "
    "No exact frequencies, times, positions, device names, serial numbers, identities, "
    "messages or media. Counts may still reveal activity in a band."
)


class SurveyError(ValueError):
    """A safe diagnostic that does not include catalogue data or paths."""


def _check_schema(db: sqlite3.Connection) -> None:
    tables = dict(
        db.execute(
            "SELECT name, type FROM pragma_table_list WHERE schema = 'main'"
            " AND name NOT IN ('sqlite_schema', 'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4')"
        )
    )
    if tables != dict.fromkeys(_WITHHELD, "table"):
        raise SurveyError(_SCHEMA_ERROR)
    for table, withheld in _WITHHELD.items():
        expected = dict.fromkeys(withheld.split(), 0)
        if table == "signal":
            expected["centre_hz"] = 0
        # Include generated and hidden columns so they cannot slip past the inventory.
        actual = dict(
            db.execute("SELECT name, hidden FROM pragma_table_xinfo(?, 'main')", (table,))
        )
        if actual != expected:
            raise SurveyError(_SCHEMA_ERROR)


def _counts(catalogue: Path) -> list[tuple[int, int]]:
    uri = catalogue.absolute().as_uri() + "?mode=ro"
    counts: Counter[int] = Counter()
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        # Check and read under the same snapshot without updating the catalogue.
        db.execute("BEGIN")
        _check_schema(db)
        for (centre_hz,) in db.execute("SELECT centre_hz FROM main.signal"):
            if type(centre_hz) is not int or centre_hz < 0:
                raise SurveyError("Invalid signal frequency. No survey was written.")
            counts[centre_hz // _BAND_HZ] += 1
    return sorted(counts.items())


def _range(band: int) -> str:
    return f"{band:,} to under {band + 1:,} MHz"


def _stats(counts: list[tuple[int, int]]) -> str:
    return f"Signals: {sum(count for _, count in counts):,}. Frequency bands: {len(counts):,}."


def _page(counts: list[tuple[int, int]]) -> str:
    rows = "\n".join(
        f'      <tr><th scope="row">{_range(band)}</th><td>{count:,}</td></tr>'
        for band, count in counts
    )
    table = (
        f"""<table>
    <thead><tr><th scope="col">Frequency range</th><th scope="col">Signals</th></tr></thead>
    <tbody>
{rows}
    </tbody>
  </table>"""
        if counts
        else "<p>No signals in the catalogue.</p>"
    )
    # Interpolated data is limited to fixed strings and validated numeric counts and ranges.
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy"
        content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
  <title>Spectrum survey</title>
  <style>
    :root {{ color-scheme: light dark; font: 100%/1.5 system-ui, sans-serif; }}
    main {{ max-width: 42rem; margin: auto; padding: 1rem; }}
    a {{ display: inline-block; padding-block: .4rem; }}
    :focus-visible {{ outline: .15rem solid currentColor; outline-offset: .15rem; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ padding: .5rem; text-align: start; border-block-end: 1px solid currentColor; }}
    th:last-child, td:last-child {{ text-align: end; }}
  </style>
</head>
<body>
<main>
  <h1 id="top" tabindex="-1">Spectrum survey</h1>
  <a href="#bands">Jump to frequency bands</a>
  <p>{_SUMMARY}</p>
  <p>{_stats(counts)}</p>
  <h2 id="bands" tabindex="-1">Frequency bands</h2>
  {table}
  <p><a href="#top">Back to top</a></p>
</main>
</body>
</html>
"""


def main(argv: Sequence[str] | None = None) -> int:
    """Preview by default; with --output, also write a single new local HTML file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalogue", type=Path, help="path to a local catalogue.db file")
    parser.add_argument("--output", type=Path, help="new HTML file to save; omit for preview only")
    args = parser.parse_args(argv)
    try:
        counts = _counts(args.catalogue)
    except SurveyError as exc:
        parser.exit(1, f"{exc}\n")
    except sqlite3.Error:
        parser.exit(1, "Could not read the local catalogue. No survey was written.\n")

    print(_SUMMARY)
    print(_stats(counts))
    print("Preview (first 10 frequency bands):")
    for band, count in counts[:10]:
        print(f"  {_range(band)}: {count:,}")
    if args.output is not None:
        try:
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(_page(counts))
        except FileExistsError:
            parser.exit(1, "Output already exists. Choose a new file.\n")
        except OSError:
            parser.exit(1, "Could not save the survey. Check the output location.\n")
        print("Saved locally. Open the HTML file to review the complete survey before sharing.")
    else:
        print("Preview only. Use --output to save the complete survey locally.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
