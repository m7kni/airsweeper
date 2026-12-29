"""Exercise MCP startup with an invented viewer configuration and no sockets."""

from pathlib import Path

import pytest

from airsweeper.config import ConfigError, load
from airsweeper.viewer import app
from tests.viewer.test_auth_http import PROXY


@pytest.mark.parametrize(
    ("listen", "override", "auth", "reason"),
    [
        ("0.0.0.0", "", "", "loopback"),
        ("127.0.0.1", "::", "", "loopback"),
        ("127.0.0.1", "", PROXY, "proxy"),
    ],
)
def test_local_reader_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listen: str,
    override: str,
    auth: str,
    reason: str,
) -> None:
    path = tmp_path / "settings.toml"
    path.write_text(
        f"[viewer]\nlisten = '{listen}'\nread_dsn_file = 'unused'\n"
        f"{auth}\n[viewer.mcp]\nenabled = true\n"
    )
    monkeypatch.setenv("AIRSWEEPER_LISTEN", override)
    viewer = load(path).viewer
    with pytest.raises(ConfigError, match=f"viewer.mcp.*{reason}"):
        app.serve(viewer, tmp_path)
