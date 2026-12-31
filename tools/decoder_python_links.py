"""Link the verified Python decoders without adding their environment to sys.path."""

import os
import sys
import sysconfig
from pathlib import Path


def install(image: Path) -> None:
    """Run with the image's app interpreter, after checking the payload."""
    root = image / "opt/decoders/root"
    script = Path("usr/src/iridium-toolkit/iridium-parser.py")
    package = root / "tools/js8env/lib/python3.14/site-packages/js8py"
    site = Path(sysconfig.get_path("purelib"))
    if not site.is_relative_to(image / "opt/airsweeper"):
        raise ValueError("expected the image's app interpreter")
    for source in (root / script, package / "__init__.py"):
        if not source.is_file() or not os.access(source, os.R_OK):
            raise ValueError(f"missing or unreadable decoder: {source}")
    (image / script).parent.mkdir(parents=True, exist_ok=True)
    (image / script).symlink_to(root / script)
    (site / "js8py").symlink_to(package, target_is_directory=True)

    # Iridium imports crcmod. JS8Py reads its map with pkg_resources, which
    # needs these pure Python packages, not the bundle's Python environment.
    dist = root / "usr/lib/python3/dist-packages"
    for relative in (
        "crcmod",
        "pkg_resources",
        "packaging",
        "jaraco",
        "more_itertools",
        "setuptools/_vendor/platformdirs",
    ):
        source = dist / relative
        if not source.is_dir() or source.resolve() != source:
            raise ValueError(f"expected a real dependency directory: {source}")
        (site / source.name).symlink_to(source, target_is_directory=True)


if __name__ == "__main__":
    install(Path(sys.argv[1]))
