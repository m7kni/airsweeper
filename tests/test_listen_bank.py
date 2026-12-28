"""Synthetic channel exports on the listen sample clock."""

import numpy as np
from scipy import fft

from airsweeper import stream_bank
from airsweeper.listen.bank import channels
from airsweeper.listen.recordings import find
from airsweeper.storage import Folder
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix, write_scene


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


def test_tiled_inverse_keeps_untiled_checkpoint_bytes():
    # A checkpoint hashes complex64 bytes. Even rounding at the boundaries
    # of three unequal FFT worker shares matters. Compare one full inverse.
    iq = mix([], 440_000_000, 100_000, 1.039, np.random.default_rng(12))
    bins = np.arange(-192, 192)
    centres = np.arange(-8, 9) * 8  # Whole turns at each millisecond.
    taps = np.linspace(0.1, 0.4, 384, dtype=np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(iq, (100, 0)), 800)[::600]
    spectrum = fft.fft(frames, workers=3)
    indices = (centres[:, None] + bins) % 800
    expected = fft.ifft(spectrum[:, indices] * taps, workers=3, overwrite_x=True)
    expected = expected[:, :, 48:-48].transpose(1, 0, 2).reshape(17, -1)
    parts = stream_bank.batched(np.split(iq, [13, 72_001]), 800, 100, centres, bins, taps, 3)
    output = np.concatenate(list(parts), axis=1)
    assert output.shape == (17, 49_872)
    assert output[:, :-48].tobytes() == expected.tobytes()
