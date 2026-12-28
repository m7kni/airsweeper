"""Create a new private Compose project outside the checkout. No radios or running services."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path


def main() -> None:
    """Pin the supplied local image and make the settings for two workers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("image")
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    root = args.directory.resolve()
    if root.is_relative_to(source.parents[1]):
        parser.error("choose a private folder outside the checkout")
    if os.getuid() == 0:
        parser.error("run as the unprivileged user who will own the files")
    try:
        image = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", "--", args.image],
            text=True,
            timeout=20,
        ).strip()
    except OSError:
        parser.error("install the Docker CLI and give this account access")
    except subprocess.SubprocessError:
        parser.error("check that Docker is running and build the local image with just image")
    os.umask(0o077)
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        parser.error("choose a new folder so the existing settings and database stay intact")
    except OSError:
        parser.error("choose a new folder under an existing writable directory")
    for name in ("compose.yml", "init.sql", "cluster-setup@.service", "example.py"):
        shutil.copyfile(source / name, root / name)
    share = secrets.token_hex(16)
    (root / ".env").write_text(
        f"COMPOSE_PROJECT_NAME=cluster-setup-{share[:12]}\n"
        f"NODE_USER={os.getuid()}:{os.getgid()}\nNODE_IMAGE={image}\n"
    )
    for directory in ("shared/input/recordings", "shared/results", "prepare", "database/data"):
        (root / directory).mkdir(parents=True)
    (root / "shared/results/.airsweeper-share").write_text(share + "\n")
    writer = secrets.token_hex(32)
    (root / "database/admin").write_text(secrets.token_hex(32))
    (root / "database/writer").write_text(writer)
    reader = secrets.token_hex(32)
    (root / "database/reader").write_text(reader)
    viewer = root / "viewer"
    viewer.mkdir()
    (viewer / "read.dsn").write_text(
        f"host=db dbname=harvest user=harvest_reader password={reader}\n"
    )
    (viewer / "viewer.toml").write_text(
        '[viewer]\nread_dsn_file = "read.dsn"\n\n'
        '[viewer.roots.audio]\nprefix = "/results"\nfolder = "/results"\n'
    )
    (viewer / "migrate.toml").write_text(
        '[viewer]\nread_dsn_file = "read.dsn"\nedit_dsn_file = "/run/secrets/writer.dsn"\n'
    )
    for name in ("one", "two"):
        config = root / name / "config"
        config.mkdir(parents=True)
        (root / name / "spool").mkdir()
        settings = json.loads((source / f"{name}.json").read_bytes())
        settings.update(release=image, share_id=share)
        (config / "node.json").write_text(json.dumps(settings, indent=2) + "\n")
        (config / "writer.dsn").write_text(
            f"host=db dbname=harvest user=harvest_writer password={writer}\n"
        )
    print("Private project created. Run docker compose up -d --wait db in the new folder.")


if __name__ == "__main__":
    main()
