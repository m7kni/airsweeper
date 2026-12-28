"""Read invented viewer tables through the TOML loader and settings resolver."""

from pathlib import Path

import pytest

from airsweeper.config import ConfigError, load
from airsweeper.viewer import settings
from airsweeper.viewer.auth import Action, Role, permits

PROXY = """
[viewer.auth]
mode = 'proxy'
trusted_proxy = '127.0.0.1/32'
identity_header = 'X-Viewer-User'
[viewer.auth.identities]
example = 'reader'
"""


def _viewer(base: Path, table: str):
    dsn = base / "read.dsn"
    dsn.touch(mode=0o600)
    path = base / "settings.toml"
    path.write_text("[viewer]\nread_dsn_file = 'read.dsn'\n" + table)
    return load(path).viewer


@pytest.mark.parametrize("table", ["", "listen = '0.0.0.0'"])
def test_absent_auth_preserves_existing_settings(tmp_path: Path, table: str):
    viewer = _viewer(tmp_path, table)
    assert settings.resolve(viewer, tmp_path).auth is None


def test_explicit_auth_requires_an_enforcing_caller(tmp_path: Path):
    viewer = _viewer(tmp_path, PROXY)
    with pytest.raises(ConfigError, match="middleware"):
        settings.resolve(viewer, tmp_path)
    policy = settings.resolve(viewer, tmp_path, auth_supported=True).auth
    assert policy is not None
    role = policy.role("127.0.0.1", identity="example")
    assert role is Role.READER
    assert permits(role, Action.PLAY)
    assert not permits(role, Action.WRITE)
    assert policy.role("127.0.0.2", identity="example") is None


@pytest.mark.parametrize(
    "table",
    [
        "auth = 'private-marker'",
        "[viewer.auth]",
        "[viewer.auth]\nmode = 'private-marker'",
        "[viewer.auth]\nmode = 'token'\nowner_token_file = 'private-marker'",
        "[viewer.auth]\nmode = 'token'\nextra = 'private-marker'",
        PROXY.replace("'reader'", "'private-marker'"),
        PROXY.replace("'proxy'", "['private-marker']"),
    ],
)
def test_bad_auth_does_not_echo_input_or_enable_defaults(tmp_path: Path, table: str):
    with pytest.raises(ConfigError, match=r"viewer\.auth") as error:
        settings.resolve(_viewer(tmp_path, table), tmp_path)
    assert "private-marker" not in str(error.value)
