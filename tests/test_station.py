"""The offline station command must never print unchecked measurements."""

from pathlib import Path

import pytest

from airsweeper.cli import main


@pytest.mark.parametrize(
    ("mode", "rate"), [("gsm", "13000000/12"), ("lte", "1920000"), ("nr", "7680000")]
)
def test_empty_station_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str, rate: str
) -> None:
    path = tmp_path / "empty.cf32"
    path.touch()
    assert main(["listen", "station", mode, "--rate-hz", rate, str(path)]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "samples" in output.err
