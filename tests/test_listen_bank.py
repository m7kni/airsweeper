"""Synthetic channel exports on the listen sample clock."""

import numpy as np

from airsweeper.listen.bank import channels
from airsweeper.listen.recordings import find
from airsweeper.storage import Folder
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene


def test_bounded_listen_batches_keep_phase_and_tail(tmp_path):
    centre = 440_000_000
    folder = Folder(tmp_path)
    # The last 6.5 ms overhang a full hop but fit in one padded FFT.
    iq = fm(np.full(200_450, 11_125.0), 100_000)
    # A smooth null every half millisecond avoids a step where the padded
    # frames wrap. All sidebands stay in the flat part of the passband.
    iq *= np.sin(np.pi * np.arange(iq.size) / 50) ** 4
    write_scene(folder.recordings, "tone", iq, centre, 100_000, format_="cf32_le")
    wanted = [centre + 10_149 + i * 2000 for i in range(-8, 8)]
    [(cut, rows)] = find(folder, [], wanted, None, None)
    pieces = []
    for part in channels(cut, rows, 2):
        assert part.nbytes <= 8 << 20, "listen output batch exceeds 8 MiB"
        pieces.append(part[rows.index(centre + 10_149)].copy())
    result = np.concatenate(pieces)
    assert result.size == 96_216
    # Listen tunes on 125 Hz bins, so the residual is 1000 Hz, not 976 Hz.
    expected = np.exp(2j * np.pi * (11_125 / 100_000 + np.arange(result.size) / 48))
    expected *= np.sin(np.pi * np.arange(result.size) / 24) ** 4
    np.testing.assert_allclose(result[100:-100], expected[100:-100], atol=1e-4)
