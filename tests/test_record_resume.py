"""Continue an interrupted sweep with the radios available on restart."""

from contextlib import closing
from pathlib import Path

import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.config import Config, PassPlan, Radio, Storage
from airsweeper.packs import BandPlan
from airsweeper.record import Recorder
from airsweeper.sources.synthetic import Synthetic
from airsweeper.storage import Folder
from airsweeper.web.queries import Queries


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("AIRSWEEPER_FOUND", raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    return tmp_path


def record(
    data: Path, label: str, *, first: str = "one", rate: int = 1_000_000, second: int = 1_000_000
) -> None:
    (data / "config.toml").write_text(f"""[storage]
reserve_gb = 0
[[radio]]
label = "{first}"
driver = "synthetic"
rate_hz = {rate}
high_hz = 201_000_000
gain = 0
[[radio]]
label = "two"
driver = "synthetic"
rate_hz = {second}
low_hz = 202_000_000
gain = 0
[[pass]]
name = "short"
ranges_mhz = [[200, 200.2], [202, 202.7]]
seconds = 0.05
""")
    assert main(["record", "--radio", label, "--data", str(data)]) == 0


def test_resume_with_a_narrower_second_receiver(data: Path) -> None:
    record(data, "one")
    # The first tuning is unchanged. Its replacement partner needs two tunings, not one.
    record(data, "one", second=600_000)
    with closing(Queries(Folder(data), Config(), BandPlan("generic", ()))) as page:
        progress = page.status()["pass"]
        assert progress["recordings"] == 1 and progress["expected"] == 3
    record(data, "two", second=600_000)
    with closing(Catalogue(Folder(data).catalogue)) as catalogue:
        (row,) = catalogue.rows("SELECT id, finished FROM pass")
        assert row["finished"]
        assert catalogue.recorded(row["id"]) == {
            ("one", 200_100_000, 0, 0),
            ("two", 202_249_000, 0, 0),
            ("two", 202_549_000, 0, 0),
        }


def test_resume_never_substitutes_a_different_sample_rate(data: Path) -> None:
    record(data, "one")
    record(data, "one", rate=600_000)
    with closing(Catalogue(Folder(data).catalogue)) as catalogue:
        rows = catalogue.rows("SELECT pass, rate_hz FROM recording ORDER BY id")
        assert [row["rate_hz"] for row in rows] == [1_000_000, 600_000]
        assert rows[0]["pass"] != rows[1]["pass"]


def test_resume_waits_for_every_current_receiver(data: Path) -> None:
    record(data, "one")
    record(data, "two", first="other")
    with closing(Catalogue(Folder(data).catalogue)) as catalogue:
        (row,) = catalogue.rows("SELECT id, finished FROM pass")
        assert not row["finished"]  # Two recordings, but neither belongs to the replacement.
        record(data, "other", first="other")
        (done,) = catalogue.rows("SELECT id, finished FROM pass")
        assert done["id"] == row["id"] and done["finished"]
        assert ("other", 200_100_000, 0, 0) in catalogue.recorded(done["id"])


def test_resume_reads_progress_at_most_twice_and_sees_peer_completion(data: Path) -> None:
    folder = Folder(data)
    config = Config(storage=Storage(reserve_gb=0))
    source = Synthetic()
    one, two = (Radio(label, "synthetic", gain=0) for label in ("one", "two"))
    everyone = [(radio, source.describe()) for radio in (one, two)]
    plan = PassPlan("both", ((200, 203),), seconds=0.05, visits=4)
    recorder = Recorder(folder, config, one, everyone, source)
    statements: list[str] = []
    recorder.catalogue.db.set_trace_callback(statements.append)

    def peer(at: int, total: int) -> None:
        if at == 1:
            Recorder(folder, config, two, everyone, source).run([plan])

    recorder.run([plan], on_recorded=peer)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        (row,) = catalogue.rows("SELECT finished FROM pass")
        assert row["finished"]
        assert catalogue.count("ready") == 8
    # Count pass progress reads, not the independent per-radio backlog check before capture.
    assert sum("FROM recording" in sql and "WHERE pass =" in sql for sql in statements) <= 2
