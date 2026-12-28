"""Resolve an optional [viewer.auth] table and authorise viewer actions, without HTTP or DB access."""

from dataclasses import dataclass, field
from enum import Enum
from hmac import compare_digest
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from re import fullmatch

from airsweeper.config import ConfigError
from airsweeper.listen_search import private


class Role(Enum):
    """A viewer grant, independent of the server's database privileges."""

    OWNER = "owner"
    READER = "reader"


class Action(Enum):
    """Classify the operation, not just its HTTP method."""

    BROWSE = "browse"
    PLAY = "play"
    WRITE = "write"
    LIVE = "live"
    EMBED = "embed"


def permits(role: Role | None, action: Action) -> bool:
    """Require an explicit grant even for a new owner operation."""
    if action in (Action.BROWSE, Action.PLAY):
        return role in (Role.READER, Role.OWNER)
    return role is Role.OWNER and action in (Action.WRITE, Action.LIVE, Action.EMBED)


def _loopback(address: str | None) -> bool:
    try:
        return address is not None and ip_address(address).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class Policy:
    """Use resolve() at startup. Only proxy mode needs an identity header."""

    identity_header: str | None = None
    _local: bool = False
    _proxy: IPv4Network | IPv6Network | None = None
    _identities: tuple[tuple[str, Role], ...] = field(default=(), repr=False)
    _tokens: tuple[tuple[str, Role], ...] = field(default=(), repr=False)

    def role(
        self, peer: str | None, *, token: str | None = None, identity: str | None = None
    ) -> Role | None:
        """Pass the socket peer, never a forwarded address. Reject duplicate inputs upstream.

        Supply a single bearer or cookie value, or the single value of identity_header
        overwritten by the trusted proxy. None means the caller is unauthenticated.
        """
        if self._local:
            return Role.OWNER if _loopback(peer) else None
        if self._proxy is not None:
            try:
                if peer is None or ip_address(peer) not in self._proxy:
                    return None
            except ValueError:
                return None
            return next((role for name, role in self._identities if name == identity), None)
        if token is None or not token.isascii():
            return None
        return next((role for key, role in self._tokens if compare_digest(key, token)), None)


def _proxy(raw: dict) -> Policy:
    if set(raw) != {"mode", "trusted_proxy", "identity_header", "identities"}:
        raise ConfigError("viewer.auth proxy needs trusted_proxy, identity_header and identities")
    cidr, header, identities = raw["trusted_proxy"], raw["identity_header"], raw["identities"]
    try:
        if not isinstance(cidr, str) or "/" not in cidr:
            raise ValueError
        network = ip_network(cidr)
        if not network.prefixlen:
            raise ValueError
    except ValueError:
        raise ConfigError(
            "viewer.auth.trusted_proxy needs a specific network in CIDR form"
        ) from None
    if not isinstance(header, str) or not fullmatch(r"[A-Za-z][A-Za-z0-9-]*", header):
        raise ConfigError("viewer.auth.identity_header needs a header name")
    if not isinstance(identities, dict) or not identities:
        raise ConfigError("viewer.auth.identities needs at least one mapping")
    grants = []
    for name, role in identities.items():
        if (
            not isinstance(name, str)
            or not fullmatch(r"[!-~]+", name)
            or "," in name
            or role not in ("owner", "reader")
        ):
            raise ConfigError("viewer.auth.identities must map single names to owner or reader")
        grants.append((name, Role(role)))
    return Policy(identity_header=header.lower(), _proxy=network, _identities=tuple(grants))


def _tokens(raw: dict, base: Path) -> Policy:
    files = {"owner_token_file": Role.OWNER, "reader_token_file": Role.READER}
    if set(raw) - files.keys() - {"mode"} or not files.keys() & raw.keys():
        raise ConfigError("viewer.auth token needs owner_token_file or reader_token_file or both")
    tokens = []
    for key, role in files.items():
        if key not in raw:
            continue
        path = raw[key]
        try:
            if not isinstance(path, str) or not path:
                raise ValueError
            token = private(base / path)
            if not fullmatch(r"[A-Za-z0-9._~-]{32,}", token):
                raise ValueError
        except OSError, ValueError:
            raise ConfigError(
                f"viewer.auth.{key} needs a private file with at least 32 URL-safe characters"
            ) from None
        if any(compare_digest(token, other) for other, _ in tokens):
            raise ConfigError("viewer.auth roles need distinct tokens")
        tokens.append((token, role))
    return Policy(_tokens=tuple(tokens))


def resolve(raw: dict | None, *, listen: str, base: Path) -> Policy:
    """Pass None only for an absent table. Resolve token files beside the settings file."""
    if raw is None:
        if _loopback(listen):
            return Policy(_local=True)
        raise ConfigError("viewer.auth is required outside loopback")
    if isinstance(raw, dict):
        if raw.get("mode") == "proxy":
            return _proxy(raw)
        if raw.get("mode") == "token":
            return _tokens(raw, base)
    raise ConfigError("viewer.auth.mode must be proxy or token")
