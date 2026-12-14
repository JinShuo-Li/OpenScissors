from fractions import Fraction

import pytest

from openscissors import Clock, FrameRange


def test_exact_frame_boundaries_and_json_round_trip():
    clock = Clock(fps="30000/1001")
    assert clock.sample_at(30000) == 48048000
    assert clock.sample_at(1) == 1602
    assert clock.sample_at(2) - clock.sample_at(1) == 1601
    assert Clock.model_validate_json(clock.model_dump_json()) == clock
    assert clock.fps == Fraction(30000, 1001)


@pytest.mark.parametrize("fps", [0, -1, "1/0", 29.97, True])
def test_invalid_or_lossy_rates(fps):
    with pytest.raises(ValueError):
        Clock(fps=fps)


def test_ranges_are_half_open():
    span = FrameRange(start=0, end=10)
    assert span.intersect(FrameRange(start=10, end=11)) is None
    assert span.intersect(FrameRange(start=5, end=15)) == FrameRange(start=5, end=10)
    for start in (10, 11, -1, 2.5, False):
        with pytest.raises(ValueError):
            FrameRange(start=start, end=10)


@pytest.mark.parametrize("fps", ["30000/1001", "60000/1001"])
def test_smpte(fps):
    clock = Clock(fps=fps)
    for n in (0, 1799, 1800, 3599, 3600, 17982, 35964, 107892, 5678900):
        assert clock.frame_at(clock.timecode(n, drop=True)) == n
    assert clock.frame_at("00:10:00;00") == round(clock.fps * 600)
    assert clock.frame_at("1/2s") == round(clock.fps / 2)
    with pytest.raises(ValueError):
        clock.frame_at("00:01:00;00")
