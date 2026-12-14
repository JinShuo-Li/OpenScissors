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


@pytest.mark.parametrize(
    "x,y,scale,opacity",
    [
        (0.75, 0.75, 0.25, 1),
        (0.125, 0.125, 0.5, 0.4),
        (0.5, 0.5, 1, 0.8),
        (0.5, 0.5, 1, 1),
        (0.5, 0.5, 0.25, 0.5),
    ],
)
def test_inset_matches_full_affine_grid(tmp_path, x, y, scale, opacity):
    import cv2

    src = np.random.default_rng(2).integers(0, 256, (64, 96, 3), dtype=np.uint8)
    base = np.full_like(src, 73)
    p = Picture(scale=scale, x=x, y=y, opacity=opacity)
    out = layer(base, src, p, 0, tmp_path)
    m = np.array([[scale, 0, 96 * (x - scale / 2)], [0, scale, 64 * (y - scale / 2)]])
    patch = cv2.warpAffine(src, m, (96, 64))
    alpha = cv2.warpAffine(np.full((64, 96), opacity, np.float32), m, (96, 64))
    expected = cv2.blendLinear(base, patch, 1 - alpha, alpha)
    np.testing.assert_allclose(out, expected, atol=1)
    assert np.all(base == 73)


def test_channel_curves_and_split_toning(tmp_path):
    src = np.zeros((2, 2, 3), np.uint8)
    src[:, 1] = 255
    p = Picture(grade={"red_curve": [[0, 0.25], [1, 1]]})
    assert tuple(layer(src, src, p, 0, tmp_path)[0, 0]) == (63, 0, 0)
    p = Picture(grade={"shadows": "navy", "highlights": "gold"})
    image = layer(src, src, p, 0, tmp_path)
    assert tuple(image[0, 0]) == (0, 0, 128)
    assert tuple(image[0, 1]) == (255, 215, 0)
    with pytest.raises(ValueError, match="increasing"):
        Picture(grade={"blue_curve": [[1, 0], [0.5, 0.5]]})


def test_default_grade_has_canonical_transparency_after_reopening():
    from openscissors.effects import Grade

    neutral = Grade()
    assert neutral == Grade(colorize="transparent", shadows="#0000", highlights="rgba(0,0,0,0)")
    assert Grade.model_validate_json(neutral.model_dump_json()) == neutral
