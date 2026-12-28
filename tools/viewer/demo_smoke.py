"""Exercise the installed demo, its HTTP downloads and the temporary database's lifetime."""

from __future__ import annotations

import argparse
import hashlib
import signal
import socket
import subprocess
import tempfile
from contextlib import closing, suppress
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from airsweeper.viewer.demo import database
from tests.viewer.data.servers import _ready, docker
from tools.viewer.check_player import until
from tools.viewer.dev_smoke import removed, volumes
from tools.viewer.run import launch


def exercise(url: str, shots: Path | None) -> None:
    with sync_playwright() as playwright, launch(playwright.chromium) as browser:
        for theme in ("light", "dark"):
            page = browser.new_page(color_scheme=theme)
            page.goto(url + "#/sweep")
            expect(page.get_by_role("img", name="Strongest level", exact=False)).to_be_visible()
            until(page, "() => document.querySelectorAll('table tbody tr').length > 0")
            expect(page.get_by_role("table", name="Signals found")).to_be_visible()
            if shots:
                page.screenshot(path=shots / f"sweep-{theme}.png")
            api = url + "api/v1/"
            rows = page.request.get(api + "recordings").json()["recordings"]
            recording = rows[0]
            assert recording["receiver"] == "synthetic"
            root = api + f"recordings/{recording['recording']}/"
            assert page.request.get(root + "spectrum").json()["source"] == "stored"
            params = {"frequency": recording["centre_hz"], "first": 1024, "samples": 4096}
            cut = page.request.get(root + "clip.sigmf-data", params=params)
            assert cut.ok, cut.text()
            meta = page.request.get(root + "clip.sigmf-meta", params=params).json()
            assert meta["global"]["core:sha512"] == hashlib.sha512(cut.body()).hexdigest()
            page.close()
            print(f"{theme}: sweep, signals, recording spectrum and SigMF passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shots", type=Path)
    args = parser.parse_args()
    with database() as (normal, _):
        owned = volumes(normal)
    removed(normal, owned)
    with closing(socket.create_server(("127.0.0.1", 0))) as free:
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    with tempfile.TemporaryDirectory() as directory, Path(directory, "output").open("w+") as log:
        command = [
            "airsweeper",
            "demo",
            "--data",
            directory,
            "--port",
            str(port),
            "--seconds",
            "2",
        ]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(360):
                if process.poll() is not None:
                    break
                if "the viewer is at" in Path(log.name).read_text():
                    break
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=1)
            _ready(url, process)
            log.seek(0)
            name = next(line.split()[-1] for line in log if line.startswith("Demo database: "))
            container = docker("inspect", "--format", "{{.Id}}", name)
            owned = volumes(container)
            exercise(url, args.shots)
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            result = process.wait(timeout=90)
            log.seek(0)
            if result:
                print(log.read()[-1400:])
        assert result == 0
        removed(container, owned)


if __name__ == "__main__":
    main()
