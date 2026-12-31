"""Exercise disk pressure on invented recordings only."""

from contextlib import closing
from pathlib import Path

from airsweeper.catalogue import Catalogue
from airsweeper.config import load
from airsweeper.storage import Folder, remove_oldest
from tests.test_retention import _ready, _source_files


def _pressure(folder: Folder, catalogue: Catalogue) -> int:
    folder.config.write_text(
        "[storage]\ndelete_oldest=true\nrequire_loss_report=true\nlimit_gb=0.001\nreserve_gb=0\n"
    )
    return remove_oldest(folder, load(folder.config), catalogue, wanted=2_000_000)


def test_missing_evidence_keeps_original(tmp_path: Path) -> None:
    folder = _ready(tmp_path)
    before = _source_files(folder)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert _pressure(folder, catalogue) == 0
        assert catalogue.rows("SELECT state FROM recording")[0]["state"] == "done"
    assert _source_files(folder) == before
