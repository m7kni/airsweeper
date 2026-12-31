"""Public source and build notes for the decoder reference, not a registry.

Reader membership and order come from decoder_programs. The activated bundle
manifest supplies bundle versions and membership. These annotations cover
upstream links, terms and tools supplied outside the bundle.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    project: str
    url: str
    licence: str
    pin: str = "No repository pin"
    base_image: bool = False
    note: str = ""


def github(project, repo, licence, pin="No repository pin", **build):
    return Source(project, f"https://github.com/{repo}", licence, pin, **build)


FME = "lwvmobile/dsd-fme"
FME_TERMS = "GPL-3.0-only combined; upstream and codec notices still apply"
SONDE = "projecthorus/radiosonde_auto_rx"
BUILD = "See [local build recipes](operator-decoders.md)."
OPERATOR = "Supply a compatible build; the default image omits it."
WSJT = Source("WSJT-X", "https://wsjt.sourceforge.io/wsjtx.html", "GPL-3.0-or-later")

SOURCES = {
    "ardopcf": github("ardopcf", "pflarue/ardop", "See upstream terms"),
    "atest": github("Dire Wolf", "wb2osz/direwolf", "GPL-2.0-or-later"),
    "dsd-neo": github(
        "DSD-neo",
        "arancormonk/dsd-neo",
        "GPL-3.0-or-later project contributions",
        note="See the [local build guide](extra-decoders.md#build-dsd-neo-for-local-use).",
    ),
    "dsd-fme": github("DSD-FME", FME, FME_TERMS),
    "dsd-fme-neo": github("DSD-FME", FME, FME_TERMS),
    "dsd-pool": github(
        "airsweeper pool launcher",
        "m7kni/airsweeper/blob/main/tools/dsd-pool.cpp",
        FME_TERMS,
        note="Opt in. The linked build, not the requested program name, chooses the codec.",
    ),
    "leandvb": github("LeanSDR", "pabr/leansdr", "GPL-3.0-or-later"),
    "ffmpeg": Source(
        "FFmpeg",
        "https://ffmpeg.org/",
        "LGPL-2.1-or-later for the audio build",
        "9.1 (audio build)",
        base_image=True,
        note="The default `ffmpeg` handles audio only. It cannot render a DATV preview.",
    ),
    "fldigi-benchmark": Source(
        "fldigi",
        "https://www.w1hkj.org/",
        "GPL-3.0-or-later with public domain parts",
        note="The image launcher provides a temporary X display using Xvfb.",
    ),
    "gnuradio-config-info": github(
        "GNU Radio",
        "gnuradio/gnuradio",
        "GPL-3.0-or-later with component terms",
        "GNU Radio 3.10, release 12.0, Ubuntu revision 6",
        note="Optional version reporter, not a decoder. GNU Radio is a bundled runtime dependency.",
    ),
    "gr_satellites": github(
        "gr-satellites", "daniestevez/gr-satellites", "GPL-3.0-or-later with component terms"
    ),
    "iridium-extractor": github(
        "gr-iridium", "muccc/gr-iridium", "GPL-3.0-only project; GPL-3.0-or-later file notices"
    ),
    "iridium-parser.py": github(
        "Iridium Toolkit", "muccc/iridium-toolkit", "BSD-2-Clause unless a file says otherwise"
    ),
    "js8": Source(
        "JS8Call",
        "https://tracker.debian.org/pkg/js8call",
        "GPL-3.0-or-later project; GPL-3.0-only library files",
    ),
    "python3": Source(
        "Python",
        "https://www.python.org/",
        "PSF",
        "3.15 series (app image)",
        base_image=True,
        note="The image links the reviewed JS8Py and Iridium parser dependencies into the reader environment.",
    ),
    "js8py": github(
        "JS8Py",
        "jketterl/js8py",
        "GPL-3.0-or-later",
        note="The JS8 reader imports this in isolated Python. The image links its verified module into the app interpreter.",
    ),
    "jt9": WSJT,
    "wsprd": WSJT,
    "multimon-ng": github(
        "multimon-ng",
        "EliasOenal/multimon-ng",
        "GPL-3.0-or-later for FLEX and FLEX_NEXT; other file terms apply",
        note="FLEX needs the FLEX_NEXT command and phase counts, not only a version banner.",
    ),
    "satdump": github("SatDump", "SatDump/SatDump", "GPL-3.0-only with component notices"),
    "satframe": github(
        "SatDump and file-only Aero adapter",
        "SatDump/SatDump",
        "GPL-3.0-only combined; MIT adapter source",
        note="Requires Linux and libseccomp. Stock SatDump is not a substitute.",
    ),
    "rtl_433": github(
        "rtl_433",
        "merbanan/rtl_433",
        "GPL-2.0-only combined",
        note="Replaces Debian's program. Built without OpenSSL. The banner reports 25.12; the inventory identifies the exact revision.",
    ),
    **dict.fromkeys(
        ("rs41mod", "dfm09mod", "m10mod", "m20mod"),
        github("radiosonde_auto_rx", SONDE, "GPL-3.0-only source terms"),
    ),
    **dict.fromkeys(
        ("imet4iq", "imet54mod", "lms6Xmod", "meisei100mod"),
        github(
            "radiosonde_auto_rx",
            SONDE,
            "GPL-3.0 source terms",
            "1.9.1 (reader reference)",
            note=OPERATOR,
        ),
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
        base_image=True,
    ),
    "meshcore-phy": github(
        "MeshCoreSniffer PHY",
        "SarahRoseLives/MeshCoreSniffer",
        "MIT",
        "99a0590a",
        base_image=True,
    ),
    "redsea": github(
        "Redsea",
        "windytan/redsea",
        "MIT, ISC and BSD-3-Clause components",
        "4cc27df (local recipe)",
        note=f"The image omits it. Consider the terms of the linked libraries. {BUILD}",
    ),
    "decode_ft8": github(
        "ft8_lib",
        "kgoba/ft8_lib",
        "MIT and BSD-3-Clause components",
        "50ee0c0 (local recipe)",
        note=f"The image omits it. Rights for the CRC adaptation are not established here. {BUILD}",
    ),
    "rade_rx_iq": github(
        "RADE",
        "freedv/rade_c",
        "BSD-2-Clause; Opus BSD-3-Clause",
        "e60b1b3 (local recipe)",
        note=f"The image omits it. Links neural vocoders. {BUILD}",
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

# Included in the bundle but not registered as reader executables.
OTHER_BUNDLED = {
    "ffmpeg-video": Source(
        "FFmpeg",
        "https://ffmpeg.org/",
        "GPL-2.0-or-later build with codec package terms",
        note="Separate from the LGPL audio build. The DATV reader invokes `ffmpeg`, not this name.",
    ),
    "tetrapol_dump": github(
        "tetrapol-kit",
        "TenGbps/tetrapol-kit",
        "GPL-2.0-only",
        note="Checks TETRAPOL frame type and timing. Neither the built-in TETRAPOL detector nor the TETRA broadcast reader calls it.",
    ),
}
