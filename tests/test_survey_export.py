"""The offline export reads the real catalogue and writes only approved aggregates."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from airsweeper.catalogue import Catalogue


def invented_catalogue(path: Path, *, variant: int = 0) -> Path:
    """Plant a different private value in every non-approved column of the real schema."""
    Catalogue(path).close()
    with closing(sqlite3.connect(path)) as db, db:
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name != 'sqlite_sequence'"
        ).fetchall()
        for table_number, (table,) in enumerate(tables):
            columns = db.execute(
                "SELECT name, type, pk FROM pragma_table_info(?)", (table,)
            ).fetchall()
            centres = (102_000_000, 101_987_654, 101_123_456) if table == "signal" else (0,)
            for row, centre in enumerate(centres):
                values = []
                for column, kind, pk in columns:
                    if (table, column) == ("signal", "centre_hz"):
                        values.append(centre)
                    elif (table, column) == ("recording", "state"):
                        values.append(("examining", "removed")[variant])
                    elif pk and kind == "INTEGER":
                        values.append(7_000_000 + 1000 * variant + 10 * table_number + row)
                    else:
                        values.append(f'withheld-{variant}-{table}-{column}-{row}<"&')
                marks = ", ".join("?" for _ in columns)
                db.execute(f'INSERT INTO "{table}" VALUES ({marks})', values)
    return path


def run_export(catalogue: Path, output: Path | None = None) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "airsweeper.survey_export", str(catalogue)]
    if output is not None:
        command += ["--output", str(output)]
    return subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)


def test_preview_and_page_share_only_banded_counts(tmp_path):
    cat = invented_catalogue(tmp_path / "invented.sqlite")
    output = tmp_path / "survey.html"
    preview = run_export(cat)
    assert preview.returncode == 0, preview.stderr
    assert not list(tmp_path.glob("*.html"))
    assert "Shared fields: 1 MHz frequency ranges and signal counts" in preview.stdout
    assert "Signals: 3. Frequency bands: 2." in preview.stdout
    assert "101 to under 102 MHz: 2" in preview.stdout
    assert "102 to under 103 MHz: 1" in preview.stdout

    export = run_export(cat, output)
    assert export.returncode == 0, export.stderr
    assert export.stdout.splitlines()[:-1] == preview.stdout.splitlines()[:-1]
    assert list(tmp_path.glob("*.html")) == [output]
    html = output.read_text("utf-8")
    assert "101 to under 102 MHz" in html
    assert "102 to under 103 MHz" in html
    for text in (preview.stdout, export.stdout, html):
        assert "withheld-" not in text
        assert "101987654" not in text and "101,987,654" not in text
        assert str(cat) not in text

    second = invented_catalogue(tmp_path / "other.sqlite", variant=1)
    other_output = tmp_path / "other.html"
    other = run_export(second, other_output)
    assert other.returncode == 0, other.stderr
    assert other.stdout == export.stdout
    assert other_output.read_bytes() == output.read_bytes()

    repeated = run_export(cat, output)
    assert repeated.returncode != 0
    assert "Output already exists" in repeated.stderr
    assert output.read_text("utf-8") == html


@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE radio ADD COLUMN future_field TEXT",
        "ALTER TABLE observation ADD COLUMN future_field TEXT AS (measurements)",
        "CREATE TABLE future_table (detail TEXT)",
    ],
)
def test_unknown_fields_block_preview_and_export(tmp_path, change):
    cat = invented_catalogue(tmp_path / "invented.sqlite")
    with closing(sqlite3.connect(cat)) as db, db:
        db.execute(change)
    output = tmp_path / "survey.html"
    for target in (None, output):
        result = run_export(cat, target)
        assert result.returncode != 0
        assert result.stdout == ""
        assert "Unreviewed catalogue schema" in result.stderr
        assert "future_" not in result.stderr
    assert not output.exists()


def test_text_in_frequency_field_is_not_shared(tmp_path):
    cat = invented_catalogue(tmp_path / "invented.sqlite")
    with closing(sqlite3.connect(cat)) as db, db:
        db.execute("UPDATE signal SET centre_hz = ?", ("withheld-tuning-value",))
    output = tmp_path / "survey.html"
    result = run_export(cat, output)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Invalid signal frequency" in result.stderr
    assert "withheld-" not in result.stderr
    assert not output.exists()
