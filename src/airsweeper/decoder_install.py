"""Explicit, consent-gated installation of pinned publisher executables."""

from __future__ import annotations

import hashlib
import sys
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from airsweeper import decoder_extra
from airsweeper.decoder_programs import PROGRAMS, Download, Program, extra_state

_GUIDE = "https://github.com/m7kni/airsweeper/blob/main/docs/extra-decoders.md"


class _InstallError(Exception):
    """Safe to display without network or filesystem details."""


def _release(url: str) -> bytes:
    # GitHub serves release assets via one signed redirect. Never echo signed URLs,
    # send credentials or follow redirects to arbitrary mirrors.
    for host in ("github.com", "release-assets.githubusercontent.com"):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != host:
            raise _InstallError("Unexpected publisher or redirect.")
        connection = HTTPSConnection(host, timeout=30)
        try:
            connection.request(
                "GET",
                parsed.path + ("?" + parsed.query if parsed.query else ""),
                headers={"User-Agent": "airsweeper decoder-programs"},
            )
            with connection.getresponse() as response:
                if response.status == 200:
                    return response.read(8 * 1024 * 1024 + 1)
                if response.status not in (301, 302, 303, 307, 308):
                    raise _InstallError(f"Publisher returned HTTP {response.status}.")
                url = response.getheader("Location") or ""
        finally:
            connection.close()
    raise _InstallError("Unexpected publisher redirect.")


def _install(root: Path, item: Program, asset: Download) -> None:
    data = _release(asset.url)
    if hashlib.sha256(data).hexdigest() != asset.sha256:
        raise _InstallError("SHA-256 checksum mismatch. Check the release before retrying.")
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        folder = stage / "bin"
        folder.mkdir()
        target = folder / item.name
        target.write_bytes(data)
        target.chmod(0o755)
        receipt = folder / (item.name + ".version")
        receipt.write_text(item.expected_version + "\n", encoding="ascii")
        receipt.chmod(0o644)
        folder.chmod(0o755)
        _, state = decoder_extra.inspect(str(target.relative_to(root)))
        if state != "ready":
            raise _InstallError(f"{state}: {decoder_extra.ACTIONS[state]}")
        stage.chmod(0o755)
        # Publish both files together. A concurrent install is a non-empty directory
        # or a flat file, neither of which this rename can replace.
        stage.rename(root / item.name)


def fetch_programs(name: str, *, accept_terms: bool) -> int:
    """Install missing downloads only. Report manual builds separately for 'all'."""
    root = decoder_extra.directory()
    items = [p for p in PROGRAMS.values() if p.reason and name in ("all", p.name)]
    if not items or not root.is_absolute():
        print(
            "Choose a name from decoder-programs list and an absolute decoder folder.",
            file=sys.stderr,
        )
        return 2
    pending = []
    for item in items:
        state = extra_state(item)
        if state != "missing":
            print(f"{item.name}: already exists. Check decoder-programs list. Not replacing it.")
            if state != "ready":
                return 1
            continue
        print(f"{item.name} {item.pin}: {item.licence}. {item.reason}\nTerms: {item.terms}")
        if not (asset := item.download):
            print(f"No pinned download for this platform. Install manually: {_GUIDE}")
            if name != "all":
                return 1
            continue
        print(f"{asset.url}\nSHA-256: {asset.sha256}")
        pending.append((item, asset))
    sys.stdout.flush()
    if pending and not accept_terms:
        try:
            answer = input(
                "Do you agree to the publisher and component terms for the downloads? [y/N] "
            )
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("yes", "y"):
            print("Terms not accepted. Nothing downloaded.", file=sys.stderr)
            return 1
    for item, asset in pending:
        try:
            _install(root, item, asset)
        except _InstallError as error:
            print(f"{item.name}: {error}", file=sys.stderr)
            return 1
        except OSError, HTTPException, ValueError:
            print(
                f"{item.name}: installation failed. Check the network and folder permissions.",
                file=sys.stderr,
            )
            return 1
        print(f"Installed {item.name} {item.pin}. Check decoder-programs list.")
    return 0
