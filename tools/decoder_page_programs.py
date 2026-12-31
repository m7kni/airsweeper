"""Public source and build notes for the decoder reference, not a program registry.

Only the reference generator reads these annotations. Reader membership and order
come from decoder_programs. Candidate pins are the public source descriptions,
not binary receipts or evidence of an image publication.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    project: str
    url: str
    licence: str
    pin: str = "No repository pin"
    candidate: bool = False
    image: bool = False
    note: str = ""


def github(project, repo, licence, pin="No repository pin", **build):
    return Source(project, f"https://github.com/{repo}", licence, pin, **build)


FME = "lwvmobile/dsd-fme"
FME_PIN = "d2b36f9a"
NEO_PIN = f"{FME_PIN} + mbelib-neo 9366601"
FME_TERMS = "GPL-3.0 combined; upstream and codec notices still apply"
SONDE = "projecthorus/radiosonde_auto_rx"
SONDE_TERMS = "GPL-3.0-or-later"
BUILD = "See [local build recipes](operator-decoders.md)."
OPERATOR = "Supply a compatible build; it is not part of the candidate set."
WSJT = Source(
    "WSJT-X", "https://wsjt.sourceforge.io/wsjtx.html", "GPL-3.0-or-later", "3.0.2", candidate=True
)

SOURCES = {
    "ardopcf": github(
        "ardopcf",
        "pflarue/ardop",
        "See upstream terms",
        note="Outside the candidate set. A redistributable source and build match is not established here.",
    ),
    "atest": github(
        "Dire Wolf", "wb2osz/direwolf", "GPL-2.0-or-later", "1.8.1+dfsg-2", candidate=True
    ),
    "dsd-neo": github(
        "DSD-neo",
        "arancormonk/dsd-neo",
        "GPL-3.0-or-later project contributions; see component notices",
        "13b014f (local recipe)",
        note="Outside the candidate set. See the third-party notes for unresolved component terms and the local recipe.",
    ),
    "dsd-fme": github("DSD-FME", FME, FME_TERMS, FME_PIN, candidate=True),
    "dsd-fme-neo": github("DSD-FME", FME, FME_TERMS, NEO_PIN, candidate=True),
    "dsd-pool": github(
        "airsweeper pool launcher",
        "m7kni/airsweeper/blob/main/tools/dsd-pool.cpp",
        FME_TERMS,
        NEO_PIN,
        candidate=True,
        note="Opt in. The linked build, not the requested program name, chooses the codec.",
    ),
    "leandvb": github("LeanSDR", "pabr/leansdr", "GPL-3.0-or-later", "e6416aa", candidate=True),
    "ffmpeg": Source(
        "FFmpeg",
        "https://ffmpeg.org/",
        "LGPL-2.1-or-later for the audio build",
        "9.1 (audio build)",
        image=True,
        note="Audio only in the base image recipe. It cannot render a DATV preview.",
    ),
    "fldigi-benchmark": Source(
        "fldigi",
        "https://www.w1hkj.org/",
        "GPL-3.0-or-later",
        "4.2.10 benchmark build",
        candidate=True,
        note="Needs an X display. Xvfb is not in the candidate set.",
    ),
    "gnuradio-config-info": github(
        "GNU Radio",
        "gnuradio/gnuradio",
        "GPL-3.0-or-later",
        "3.10.12 (Ubuntu GNU Radio)",
        candidate=True,
        note="Reports GNU Radio's version; does not decode a frame.",
    ),
    "gr_satellites": github(
        "gr-satellites",
        "daniestevez/gr-satellites",
        "GPL-3.0-or-later",
        "4210dc4",
        candidate=True,
    ),
    "iridium-extractor": github(
        "gr-iridium",
        "muccc/gr-iridium",
        "GPL-3.0 project; GPL-3.0-or-later file notices",
        "a09b254",
        candidate=True,
    ),
    "iridium-parser.py": github(
        "Iridium Toolkit",
        "muccc/iridium-toolkit",
        "BSD-2-Clause unless a file says otherwise",
        "8888124",
        candidate=True,
    ),
    "js8": Source(
        "JS8Call",
        "https://tracker.debian.org/pkg/js8call",
        "GPL-3.0-or-later with WSJT-X terms",
        "2.2.0+ds-5+b1",
        candidate=True,
    ),
    "python3": Source(
        "Python",
        "https://www.python.org/",
        "PSF",
        "3.15 series (base image)",
        image=True,
        note="JS8Py and the Iridium parser need a Python that can import their dependencies, not only a Python executable.",
    ),
    "js8py": github(
        "JS8Py",
        "jketterl/js8py",
        "GPL-3.0-or-later",
        "0.2.0 (f7e394b)",
        candidate=True,
        note="The JS8 reader imports this in isolated Python. An install visible only to another interpreter will not work.",
    ),
    "jt9": WSJT,
    "wsprd": WSJT,
    "multimon-ng": github(
        "multimon-ng",
        "EliasOenal/multimon-ng",
        "GPL-2.0-or-later",
        "1.6.2",
        candidate=True,
        note="FLEX needs the FLEX_NEXT command and phase counts, not only a version banner.",
    ),
    "satdump": github(
        "SatDump", "SatDump/SatDump", "GPL-3.0-or-later", "2.0.0-alpha (9fee079)", candidate=True
    ),
    "rtl_433": github(
        "rtl_433",
        "merbanan/rtl_433",
        "GPL-2.0 combined for the candidate build",
        "25.12-515-gc7b4bc9a",
        image=True,
        candidate=True,
        note="Candidate built without OpenSSL. The base recipe installs Debian rtl-433 without a package version pin.",
    ),
    **dict.fromkeys(
        ("rs41mod", "dfm09mod", "m10mod", "m20mod"),
        github("radiosonde_auto_rx", SONDE, SONDE_TERMS, "1.9.0", candidate=True),
    ),
    **dict.fromkeys(
        ("imet4iq", "imet54mod", "lms6Xmod", "meisei100mod"),
        github("radiosonde_auto_rx", SONDE, SONDE_TERMS, "1.9.1 (reader reference)", note=OPERATOR),
    ),
    "welle-cli": github("welle.io", "AlbrechtL/welle.io", "GPL-2.0-or-later", "2.7", note=OPERATOR),
    "iridium-sniffer": github(
        "iridium-sniffer",
        "alphafox02/iridium-sniffer",
        "GPL-3.0-or-later with voice disabled",
        "727c1e9 (reader reference)",
        note=OPERATOR,
    ),
    "inmarsat-sniffer": github(
        "inmarsat-sniffer",
        "alphafox02/inmarsat-sniffer",
        "GPL-3.0-or-later with MIT DSP code",
        "015c64d (reader reference)",
        note=OPERATOR,
    ),
    "decode_acars_apps": github(
        "libacars",
        "szpajder/libacars",
        "MIT and BSD-2-Clause components; Rocksoft attribution",
        "88402846",
        image=True,
    ),
    "meshcore-phy": github(
        "MeshCoreSniffer PHY",
        "SarahRoseLives/MeshCoreSniffer",
        "MIT",
        "99a0590a",
        image=True,
    ),
    "redsea": github(
        "Redsea",
        "windytan/redsea",
        "MIT, ISC and BSD-3-Clause components",
        "4cc27df (local recipe)",
        note=f"Not in the candidate set; consider the terms of the linked libraries. {BUILD}",
    ),
    "decode_ft8": github(
        "ft8_lib",
        "kgoba/ft8_lib",
        "MIT and BSD-3-Clause components",
        "50ee0c0 (local recipe)",
        note=f"Not in the candidate set; rights for the CRC adaptation are not established here. {BUILD}",
    ),
    "rade_rx_iq": github(
        "RADE",
        "freedv/rade_c",
        "BSD-2-Clause; Opus BSD-3-Clause",
        "e60b1b3 (local recipe)",
        note=f"Not in the candidate set; links neural vocoders. {BUILD}",
    ),
    "dumpvdl2": github("dumpvdl2", "szpajder/dumpvdl2", "GPL-3.0-or-later", "2.7.0", note=OPERATOR),
    "dumphfdl": github("dumphfdl", "szpajder/dumphfdl", "GPL-3.0-or-later", "1.7.0", note=OPERATOR),
    "acarsdec": github("acarsdec", "f00b4r0/acarsdec", "GPL-2.0-only", "4.7", note=OPERATOR),
    "readsb": github(
        "readsb",
        "wiedehopf/readsb",
        "GPL-3.0-or-later with component notices",
        "3.16.23",
        note=OPERATOR,
    ),
}

# Not registered reader executables at this revision. Do not use these records to
# infer an available mode. Remove an entry here when a reader registers it.
OTHER_CANDIDATE = {
    "ffmpeg-video": Source(
        "FFmpeg",
        "https://ffmpeg.org/",
        "GPL build",
        "8.0.1-3ubuntu2",
        candidate=True,
        note="Renamed for video previews. The current DATV reader asks for unqualified `ffmpeg`.",
    ),
    "satframe": github(
        "SatDump and airsweeper wrapper",
        "SatDump/SatDump",
        "GPL-3.0 combined; MIT wrapper",
        "9fee079",
        candidate=True,
        note="Aero 1200 frames only. Stops before message or audio reading. Not an Inmarsat-C reader.",
    ),
    "tetrapol_dump": github(
        "tetrapol-kit",
        "TenGbps/tetrapol-kit",
        "GPL-2.0",
        "8378fec8 with a build and test patch",
        candidate=True,
        note="Checked TETRAPOL frame type and timing. Not the TETRA broadcast reader.",
    ),
}
