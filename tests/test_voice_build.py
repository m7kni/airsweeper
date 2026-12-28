"""Compile the local Linux adapters without fetching, linking or running a vocoder."""

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux decoder launcher")
TOOLS = Path(__file__).resolve().parents[1] / "tools"

# Stand-ins for the calls made by our adapters, not third-party headers. Deliberately
# use incompatible state types so a translation unit cannot include both interfaces.
LEGACY = """
typedef struct legacy_state mbe_parms;
#define CHANNEL(rate) \\
    int mbe_eccAmbe3600x##rate##C0(char [4][24]); \\
    void mbe_demodulateAmbe3600x##rate##Data(char [4][24]); \\
    int mbe_eccAmbe3600x##rate##Data(char [4][24], char *);
CHANNEL(2400)
CHANNEL(2450)
"""
NEO = """
typedef struct { int unused; } mbe_parms;
typedef struct { int c0_errors, protected_errors, total_errors, flags; } mbe_process_result;
enum { MBE_PROCESS_FLAG_C0_VALID = 1, MBE_PROCESS_FLAG_C0_UNCORRECTABLE = 2 };
void mbe_initMbeParms(mbe_parms *, mbe_parms *, mbe_parms *);
void mbe_setThreadRngSeed(unsigned);
typedef int process(float *, mbe_process_result *, const char *, mbe_parms *, mbe_parms *, mbe_parms *);
process mbe_processAmbe2450Dataf, mbe_processAmbe2400Dataf, mbe_processImbe4400Dataf;
"""
SOUND = """
typedef struct sound_file SNDFILE;
typedef struct { int channels, samplerate; } SF_INFO;
typedef long sf_count_t;
enum { SFM_RDWR = 1 };
"""


def test_local_decoder_objects(tmp_path):
    (tmp_path / "mbelib.h").write_text(LEGACY)
    (tmp_path / "mbelib-neo").mkdir()
    (tmp_path / "mbelib-neo/mbelib.h").write_text(NEO)
    (tmp_path / "sndfile.h").write_text(SOUND)
    for source, compiler, standard in (
        ("dsd-pool.cpp", "c++", "c++17"),
        ("fme.c", "cc", "gnu11"),
        ("neo.c", "cc", "gnu11"),
    ):
        subprocess.run(
            [compiler, f"-std={standard}", "-Wall", "-Werror", "-I.", "-c", TOOLS / source],
            cwd=tmp_path,
            check=True,
            timeout=30,
        )
