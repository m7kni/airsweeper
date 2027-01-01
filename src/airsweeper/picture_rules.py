"""Shared admission and filename rules for decoded radio pictures."""

import re

SATELLITE_VARIANTS = {
    "lrpt": ("meteor_m2-x_lrpt", "meteor_m2-x_lrpt_80k"),
    "hrpt": ("meteor_hrpt", "metop_ahrpt", "fengyun3_ab_ahrpt", "fengyun3_c_ahrpt"),
}
SATELLITE_CHECK = "CCSDS Reed-Solomon (255,223)"
MIN_SATELLITE_FRAMES = 3
AMATEUR_MEASURED = (
    "sstv",
    "wefax",
    "feldhell",
    "noaa-apt",
    "atv-625-am",
    "atv-625-fm",
    "atv-525-am",
    "atv-525-fm",
)
AMATEUR_CHECKED = tuple(f"datv-dvbs-{rate}" for rate in (125, 250, 333, 500, 1000, 2000)) + tuple(
    f"datv-dvbs2-{rate}" for rate in (125, 250, 333, 500, 1000, 2000)
)
DATV_CHECK = "MPEG-TS PAT and PMT CRC-32"  # checks the programme tables, not the pixels
PNG = re.compile(r"[a-f0-9]{64}\.png")
PPM = re.compile(r"[0-9a-f]{64}\.ppm")

# The viewer applies these limits both when indexing and when opening a raster.
MOST_EDGE = 8192
MOST_PIXELS = 8_000_000
MOST_BYTES = 16 << 20


def valid_satellite_picture(mode: str, variant: object, name: object, frames: object) -> bool:
    """Require a compatible variant, digest filename and minimum checked run."""
    return (
        variant in SATELLITE_VARIANTS.get(mode, ())
        and isinstance(name, str)
        and PNG.fullmatch(name) is not None
        and type(frames) is int
        and frames >= MIN_SATELLITE_FRAMES
    )
