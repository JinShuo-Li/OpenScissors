import numpy as np
import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.colors import normalize
from openscissors.composite import layer, transition
from openscissors.edit import apply
from openscissors.effects import Picture
from openscissors.video import frames


@pytest.mark.parametrize(
    "text,expected",
    [
        ("RebeccaPurple", "#663399"),
        ("transparent", "#00000000"),
        ("#0aF8", "#00AAFF88"),
        ("rgb(100% 0% 50% / 25%)", "#FF008040"),
        ("rgba(255,0,0,.5)", "#FF000080"),
        ("hsl(0.5turn 100% 50%)", "#00FFFF"),
        ("hsla(-120,100%,50%,1)", "#0000FF"),
    ],
)
def test_css(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize("text", ["#ff", "rgb(0 0 300)", "color()", "rgba(0,0,0,2)", "bad"])
def test_invalid(text):
    with pytest.raises(ValueError):
        normalize(text)


def test_color_pipeline(tmp_path):
    a = np.zeros((4, 4, 3), np.uint8)
    red = a.copy()
    red[:, :, 0] = 255
    assert not layer(a, red, Picture(chroma="red"), 0, tmp_path).any()
    assert tuple(layer(a, red, Picture(grade={"hue": 120}), 0, tmp_path)[0, 0]) == (0, 255, 0)
    assert tuple(transition(a, a, "dip", 0.5, "gold")[0, 0]) == (255, 215, 0)
    project = apply(
        Project(sequences=[Sequence(id="main", width=2, height=2)]),
        dict(op="background", color="navy"),
    )
    seq = project.sequence("main")
    assert (
        next(frames(project, seq, FrameRange(start=0, end=1), tmp_path))
        == bytes([0, 0, 128]) * 4
    )
