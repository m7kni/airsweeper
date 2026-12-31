"""Link the verified Python decoders without adding their environment to sys.path."""

import os
import shutil
import sys
import sysconfig
from pathlib import Path


def _runtime_packages(image: Path) -> None:
    """Trim only the fresh image copy, never the verified input mount."""
    dist = image / "opt/decoders/root/usr/lib/python3/dist-packages"
    vendor = dist / "setuptools/_vendor"
    for directory in (*reversed(vendor.parents), vendor):
        if directory.is_symlink():
            raise ValueError(f"expected a real directory: {directory}")
    if not dist.is_dir():
        return

    # JS8Py needs platformdirs through pkg_resources, not the installer.
    if vendor.is_dir():
        for source in (vendor / "platformdirs", *vendor.glob("platformdirs-*.dist-info")):
            target = dist / source.name
            if source.is_symlink() or not source.is_dir() or target.exists(follow_symlinks=False):
                raise ValueError(f"expected a real directory with a free destination: {source}")
            source.rename(target)

    for path in (
        dist / "setuptools",
        dist / "_distutils_hack",
        dist / "distutils-precedence.pth",
        *dist.glob("setuptools-*.dist-info"),
        *dist.glob("setuptools-*.egg-info"),
    ):
        if path.is_dir(follow_symlinks=False):
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def install(image: Path) -> None:
    """Run with the image's app interpreter, after checking the payload."""
    root = image / "opt/decoders/root"
    script = Path("usr/src/iridium-toolkit/iridium-parser.py")
    package = root / "tools/js8env/lib/python3.14/site-packages/js8py"
    site = Path(sysconfig.get_path("purelib"))
    if not site.is_relative_to(image / "opt/airsweeper"):
        raise ValueError("expected the image's app interpreter")
    _runtime_packages(image)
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
