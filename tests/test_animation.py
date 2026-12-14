import pytest

from openscissors.animation import Bezier, Spring, interpolate, interpolate_colors
from openscissors.effects import Picture


@pytest.mark.parametrize("damping", [4, 20, 40])
def test_spring_branches(damping):
    spring = Spring(stiffness=100, damping=damping)
    assert spring.response(0) == 0
    assert spring.response(10) == pytest.approx(1, abs=0.00001)
    assert (spring.response(0.3) > 1) == (damping < 20)


def test_color_interpolation():
    assert interpolate_colors(4, [0, 8], ["transparent", "gold"]) == "#FFD70080"
    assert interpolate_colors(4, [0, 4, 8], ["gold", "red", "blue"]) == "#FF0000"
    assert interpolate(
        12, [0, 20], [0, 10], Bezier(x1=0.25, y1=0.25, x2=0.75, y2=0.75)
    ) == pytest.approx(6)
    with pytest.raises(ValueError):
        interpolate(1, [2, 2], [0, 1])


def test_declarative_overshoot():
    p = Picture(
        keys=[
            dict(
                frame=f,
                channel=ch,
                value=f / 30,
                ease=dict(kind="spring", damping=4, stiffness=100),
            )
            for ch in ("x", "opacity")
            for f in (0, 30)
        ]
    )
    assert p.at("x", 9, 0) > 1
    assert p.at("opacity", 9, 0) == 1
    assert p.at("x", 30, 0) == 1
