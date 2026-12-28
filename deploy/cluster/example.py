"""Make two small invented recordings for a first run without a radio."""

from pathlib import Path

import numpy as np

from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene


def main() -> None:
    """Keep examples separate from any recordings already on the share."""
    folder = Path("/input/recordings")
    if any(folder.iterdir()):
        raise SystemExit("Use a fresh project with an empty recordings folder.")
    for index in range(2):
        centre = 200_000_000 + index * 1_000_000
        page = Placement(generators()["pocsag"], centre + 31_000, 28)
        samples = mix([page], centre, 192_000, 4, np.random.default_rng(1))
        write_scene(folder, f"page{index}", samples, centre, 192_000)


if __name__ == "__main__":
    main()
