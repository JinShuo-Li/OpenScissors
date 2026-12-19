import numpy as np
import pytest

from openscissors import Asset, FrameRange, Project, Sequence
from openscissors.composite import layer
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.effects import Picture, Shadow
from openscissors.video import frames


def test_corner_radius_rounds_layer_corners():
    base = np.zeros((64, 64, 3), np.uint8)
    source = np.full((64, 64, 3), 255, np.uint8)
    rounded = layer(
        base,
        source,
        Picture(scale=0.5, x=0.25, y=0.25, corner_radius=0.5),
        0,
        ".",
    )
    assert tuple(rounded[0, 0]) == (0, 0, 0)
    assert tuple(rounded[16, 16]) == (255, 255, 255)
    assert tuple(rounded[16, 33]) == (0, 0, 0)
    assert tuple(rounded[63, 63]) == (0, 0, 0)
    square = layer(
        base,
        source,
        Picture(scale=0.5, x=0.25, y=0.25),
        0,
        ".",
    )
    assert tuple(square[0, 0]) == (255, 255, 255)
    assert tuple(square[31, 31]) == (255, 255, 255)


def test_drop_shadow_offsets_and_blur_are_canvas_space():
    base = np.full((64, 64, 3), 100, np.uint8)
    source = np.full((64, 64, 3), 255, np.uint8)
    shadow = Shadow(color="#000000FF", offset=(0.125, 0), blur=0)
    out = layer(
        base,
        source,
        Picture(scale=0.5, x=0.25, y=0.5, drop_shadow=shadow),
        0,
        ".",
    )
    assert tuple(base[30, 55]) == (100, 100, 100)
    assert tuple(out[30, 5]) == (255, 255, 255)
    assert tuple(out[30, 36]) == (0, 0, 0)
    assert tuple(out[30, 55]) == (100, 100, 100)
    blurred = layer(
        base,
        source,
        Picture(
            scale=0.5,
            x=0.25,
            y=0.5,
            drop_shadow=Shadow(color="#000000FF", offset=(0.125, 0), blur=0.04),
        ),
        0,
        ".",
    )
    assert int(blurred[30, 36, 0]) < 30
    edge = int(blurred[30, 41, 0])
    assert 0 < edge < 100
    assert tuple(blurred[30, 58]) == (100, 100, 100)


def test_layer_blur_softens_internal_boundary_and_preserves_edges():
    base = np.zeros((64, 64, 3), np.uint8)
    source = np.zeros((64, 64, 3), np.uint8)
    source[:, :32] = 255
    sharp = layer(base, source, Picture(), 0, ".")
    assert tuple(sharp[32, 31]) == (255, 255, 255)
    assert tuple(sharp[32, 32]) == (0, 0, 0)
    soft = layer(base, source, Picture(blur=0.1), 0, ".")
    assert 80 < int(soft[32, 32, 0]) < 180
    assert 80 < int(soft[32, 31, 0]) < 180
    assert int(soft[32, 2, 0]) == 255
    assert int(soft[32, 61, 0]) == 0


def test_picture_polish_validation():
    with pytest.raises(ValueError):
        Picture(corner_radius=0.75)
    with pytest.raises(ValueError):
        Picture(blur=0.6)
    with pytest.raises(ValueError, match="normalized"):
        Shadow(offset=(1.5, 0))
    with pytest.raises(ValueError):
        Shadow(blur=-1)


def test_rounded_pip_with_shadow_renders_through_frames(tmp_path):
    project = apply(
        Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)]),
        Register(asset=Asset(id="back", kind="solid", solid="#000080")),
        Register(asset=Asset(id="pip", kind="solid", solid="#FFFFFF")),
        AddTrack(track="V1", kind="video"),
        AddTrack(track="V2", kind="video"),
        Place(
            track="V1",
            clip={"id": "bg", "asset": "back", "span": {"start": 0, "end": 2}},
        ),
        Place(
            track="V2",
            clip={
                "id": "pi",
                "asset": "pip",
                "span": {"start": 0, "end": 2},
                "picture": {
                    "scale": 0.5,
                    "x": 0.75,
                    "y": 0.25,
                    "corner_radius": 0.5,
                    "drop_shadow": {
                        "color": "#000000FF",
                        "offset": [0.05, 0.05],
                        "blur": 0.02,
                    },
                },
            },
        ),
    )
    data = next(
        frames(project, project.sequence("main"), FrameRange(start=0, end=1), tmp_path)
    )
    image = np.frombuffer(data, dtype=np.uint8).reshape(48, 64, 3)
    # Top-right quadrant holds the circle; its corner and the backdrop stay navy.
    assert tuple(int(v) for v in image[0, 63]) == (0, 0, 128)
    assert tuple(int(v) for v in image[12, 48]) == (255, 255, 255)
    # Shadow falls below the card over the navy background.
    assert int(image[26, 48, 2]) < 110
