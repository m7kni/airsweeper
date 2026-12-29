"""The offline field catalogue covers only frames unpacked by the shared helper."""

from airsweeper.listen_fields import LAYOUT


def test_shared_frame_layouts():
    assert set(LAYOUT) == {"ramses2", "zwave_r2"}
