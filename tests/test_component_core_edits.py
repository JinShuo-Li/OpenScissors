from fractions import Fraction

import numpy as np
import pytest
from pydantic import ValidationError

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.composite import transition
from openscissors.edit import RetimeSegment, RetimeSegments, apply
from openscissors.effects import Picture, Transition


def test_linear_light_transition_blends_in_linear_light_and_keeps_endpoints():
    dark = np.zeros((4, 4, 3), dtype=np.uint8)
    light = np.full((4, 4, 3), 255, dtype=np.uint8)
    display = transition(dark, light, "dissolve", 0.5, blend="display")
    linear = transition(dark, light, "dissolve", 0.5, blend="linear")
    assert tuple(int(v) for v in display[0, 0]) == (128, 128, 128)
    # Half linear luminance encodes to ~188 in sRGB.
    assert tuple(int(v) for v in linear[0, 0]) == (188, 188, 188)
    for blend in ("display", "linear"):
        assert np.array_equal(
            transition(dark, light, "dissolve", 0, blend=blend), dark
        )
        assert np.array_equal(
            transition(dark, light, "dissolve", 1, blend=blend), light
        )
    assert Transition(blend="linear_light").blend == "linear"
    with pytest.raises(ValidationError):
        Transition(blend="invalid")


def _project():
    return Project(
        assets=[
            Asset(id="cam", path="cam.mov", duration=10, streams=["video", "audio"]),
            Asset(id="other", path="other.mov", duration=5, streams=["video", "audio"]),
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="a",
                                asset="cam",
                                span=FrameRange(start=0, end=10),
                                source_in=Fraction(1),
                            ),
                            Clip(
                                id="b",
                                asset="other",
                                span=FrameRange(start=10, end=20),
                                source_in=Fraction(2),
                                picture=Picture(
                                    scale=0.5,
                                    corner_radius=0.1,
                                    drop_shadow={
                                        "color": "#000000A0",
                                        "offset": (0.01, 0.02),
                                        "blur": 0.02,
                                    },
                                ),
                                transition=Transition(kind="dissolve", frames=4),
                            ),
                            Clip(
                                id="b.extra",
                                asset="other",
                                span=FrameRange(start=20, end=25),
                            ),
                            Clip(
                                id="tail",
                                asset="other",
                                span=FrameRange(start=25, end=35),
                            ),
                        ],
                    )
                ],
            )
        ],
    )


def test_retime_segments_replaces_siblings_preserves_properties_and_ripples():
    project = _project()
    custom_picture = Picture(scale=0.75, x=0.25)
    op = RetimeSegments(
        sequence="main",
        track="V1",
        clip_id="b",
        replace=("b.extra",),
        ripple=True,
        segments=(
            RetimeSegment(
                id="b",
                span=FrameRange(start=10, end=15),
                source_in=Fraction(1),
                rate=Fraction(1, 2),
                end_rate=Fraction(1),
            ),
            RetimeSegment(
                id="b.slow",
                span=FrameRange(start=15, end=22),
                source_in=Fraction(3, 2),
                rate=Fraction(1),
                picture=custom_picture,
            ),
        ),
    )
    updated = apply(project, op)
    assert updated.revision == project.revision + 1
    track = updated.sequence("main").tracks[0]
    assert [clip.id for clip in track.clips] == ["a", "b", "b.slow", "tail"]
    previous, first, second, following = track.clips
    original_b = project.sequence("main").tracks[0].clips[1]
    assert previous.id == "a"
    assert first.span == FrameRange(start=10, end=15)
    assert first.rate == Fraction(1, 2) and first.end_rate == Fraction(1)
    assert first.source_in == Fraction(1)
    assert first.picture == original_b.picture
    assert first.transition == Transition(kind="dissolve", frames=4)
    assert first.anchor is None
    assert second.picture == custom_picture
    assert second.transition is None and second.end_rate is None
    assert second.rate == Fraction(1) and second.source_in == Fraction(3, 2)
    # The old chain covered frames 10..25; the replacement ends at frame 22,
    # so the following clip ripples earlier by 3 frames.
    assert following.span == FrameRange(start=22, end=32)
    # The linear source mapping is exact rational time at the boundaries.
    assert first.map_time(10, Fraction(24)) == Fraction(1)
    assert first.map_time(15, Fraction(24)) == Fraction(1) + Fraction(5) * Fraction(
        3, 4
    ) / 24
    assert Project.model_validate_json(updated.model_dump_json()) == updated

    no_ripple = apply(project, op.model_copy(update={"ripple": False}))
    assert no_ripple.sequence("main").tracks[0].clips[-1].span == FrameRange(
        start=25, end=35
    )
    with pytest.raises(ValueError, match="Unknown retime segment to replace"):
        apply(
            project,
            RetimeSegments(
                sequence="main",
                track="V1",
                clip_id="a",
                replace=("missing",),
                segments=(RetimeSegment(
                    id="a",
                    span=FrameRange(start=0, end=4),
                    source_in=Fraction(0),
                    rate=Fraction(1),
                ),),
            ),
        )


def test_retime_segments_validation_errors_are_explicit():
    with pytest.raises(ValidationError, match="unique"):
        RetimeSegments(
            sequence="main",
            track="V1",
            clip_id="a",
            segments=(
                RetimeSegment(
                    id="x",
                    span=FrameRange(start=0, end=2),
                    source_in=0,
                    rate=1,
                ),
                RetimeSegment(
                    id="x",
                    span=FrameRange(start=2, end=4),
                    source_in=0,
                    rate=1,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="ordered"):
        RetimeSegments(
            sequence="main",
            track="V1",
            clip_id="a",
            segments=(
                RetimeSegment(
                    id="y",
                    span=FrameRange(start=4, end=6),
                    source_in=0,
                    rate=1,
                ),
                RetimeSegment(
                    id="x",
                    span=FrameRange(start=0, end=4),
                    source_in=0,
                    rate=1,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="cannot overlap"):
        RetimeSegments(
            sequence="main",
            track="V1",
            clip_id="a",
            segments=(
                RetimeSegment(
                    id="x",
                    span=FrameRange(start=0, end=4),
                    source_in=0,
                    rate=1,
                ),
                RetimeSegment(
                    id="y",
                    span=FrameRange(start=3, end=6),
                    source_in=0,
                    rate=1,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="exclude the target"):
        RetimeSegments(
            sequence="main",
            track="V1",
            clip_id="a",
            replace=("a",),
            segments=(
                RetimeSegment(
                    id="x",
                    span=FrameRange(start=0, end=2),
                    source_in=0,
                    rate=1,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="cannot be zero"):
        RetimeSegment(
            id="x", span=FrameRange(start=0, end=2), source_in=0, rate=0
        )
    with pytest.raises(ValidationError, match="share direction"):
        RetimeSegment(
            id="x",
            span=FrameRange(start=0, end=2),
            source_in=0,
            rate=1,
            end_rate=-1,
        )
