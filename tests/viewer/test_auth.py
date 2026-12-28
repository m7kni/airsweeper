"""Exercise local viewer policy without a server, database or real credentials."""

from pathlib import Path

import pytest

from airsweeper.config import ConfigError


def test_unset_auth_is_local_only(tmp_path: Path):
    from airsweeper.viewer.auth import Role, resolve

    for address in ("127.0.0.1", "::1"):
        policy = resolve(None, listen=address, base=tmp_path)
        assert policy.role(address) is Role.OWNER
        assert policy.role("192.0.2.1") is None
        assert policy.role(None) is None
    with pytest.raises(ConfigError, match=r"viewer\.auth"):
        resolve(None, listen="0.0.0.0", base=tmp_path)


def test_role_grants_are_explicit():
    from airsweeper.viewer.auth import Action, Role, permits

    for action in (Action.BROWSE, Action.PLAY):
        assert permits(Role.READER, action)
    for action in (Action.WRITE, Action.LIVE, Action.EMBED):
        assert not permits(Role.READER, action)
    for action in Action:
        assert permits(Role.OWNER, action)
        assert not permits(None, action)


def test_token_files_select_roles(tmp_path: Path):
    from airsweeper.viewer.auth import Role, resolve

    for name in ("first", "second"):
        path = tmp_path / name
        path.write_text(name * 8 + "\n")
        path.chmod(0o600)
    settings = {"mode": "token", "owner_token_file": "first", "reader_token_file": "second"}
    policy = resolve(settings, listen="0.0.0.0", base=tmp_path)
    assert policy.role(None, token="first" * 8) is Role.OWNER
    assert policy.role(None, token="second" * 8) is Role.READER
    assert policy.role("127.0.0.1") is None
    assert policy.role(None, token="other") is None
    assert "first" * 8 not in repr(policy)
    with pytest.raises(ConfigError, match=r"viewer\.auth"):
        resolve(settings | {"reader_token_file": "first"}, listen="::1", base=tmp_path)
    (tmp_path / "first").chmod(0o644)
    with pytest.raises(ConfigError, match=r"viewer\.auth"):
        resolve(settings, listen="::1", base=tmp_path)


def test_proxy_requires_direct_peer_and_mapped_identity(tmp_path: Path):
    from airsweeper.viewer.auth import Role, resolve

    settings = {
        "mode": "proxy",
        "trusted_proxy": "192.0.2.0/28",
        "identity_header": "X-Viewer-User",
        "identities": {"one": "owner", "two": "reader"},
    }
    policy = resolve(settings, listen="0.0.0.0", base=tmp_path)
    assert policy.identity_header == "x-viewer-user"
    assert policy.role("192.0.2.1", identity="one") is Role.OWNER
    assert policy.role("192.0.2.1", identity="two") is Role.READER
    assert policy.role("192.0.2.1", identity="other") is None
    assert policy.role("192.0.2.1") is None
    assert policy.role("192.0.2.16", identity="one") is None
    assert policy.role(None, identity="one") is None
    for invalid in (
        {"trusted_proxy": "0.0.0.0/0"},
        {"trusted_proxy": "not a network"},
        {"identity_header": "bad name"},
        {"identities": {"one": "admin"}},
        {"identities": {}},
    ):
        with pytest.raises(ConfigError, match=r"viewer\.auth"):
            resolve(settings | invalid, listen="::1", base=tmp_path)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"mode": "unknown"},
        {"mode": "proxy"},
        {"mode": "token"},
        {"mode": "token", "owner_token_file": "missing"},
        {"mode": "token", "extra": True},
    ],
)
def test_invalid_settings_never_fall_back_to_local_owner(raw, tmp_path: Path):
    from airsweeper.viewer.auth import resolve

    with pytest.raises(ConfigError, match=r"viewer\.auth"):
        resolve(raw, listen="127.0.0.1", base=tmp_path)
