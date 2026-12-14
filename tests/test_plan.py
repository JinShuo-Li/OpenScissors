from fractions import Fraction

import pytest

from openscissors import FrameRange, Sequence
from openscissors.edit import AddTrack, Place, Split, apply
from openscissors.plan import plan


def test_partial_overlay_reveals_the_correct_source_frame(project):
    p = apply(
        project,
        AddTrack(track="V2", kind="video"),
        Place(track="V2", clip={"id": "top", "asset": "cam", "span": {"start": 14, "end": 20}}),
        Place(track="A1", clip={"id": "mic", "asset": "cam", "span": {"start": 0, "end": 40}}),
    )
    view = plan(p.sequence("main"), FrameRange(start=12, end=25))
    assert [(v.clip_id, v.span.start, v.span.end) for v in view.video] == [
        ("one", 0, 2),
        ("top", 2, 8),
        ("one", 8, 13),
    ]
    assert view.video[-1].source_in == Fraction(4, 3)
    assert view.audio[0].source_in == Fraction(2, 5)
    assert view.samples == 13 * 1600


def test_adjacent_clips_and_leading_gap(project):
    p = apply(project, Split(track="V1", clip_id="one", at=20, right_id="two"))
    assert [(c.span.start, c.span.end) for c in plan(p.sequence("main")).video] == [
        (10, 20),
        (20, 40),
    ]


def test_fractional_preview_uses_absolute_sample_phase(project):
    seq = project.sequence("main").model_copy(update={"fps": Fraction(30000, 1001)})
    view = plan(seq, FrameRange(start=1, end=2))
    assert view.samples == view.sample_offset(1) == 1601
    with pytest.raises(ValueError, match="exceeds"):
        plan(seq, FrameRange(start=40, end=41))
    with pytest.raises(ValueError, match="empty"):
        plan(Sequence(id="empty"))


def test_audio_source_samples_remain_contiguous_across_split_and_preview():
    from openscissors import Asset, Project, Track

    seq = Sequence(
        id="main",
        fps="30000/1001",
        tracks=[
            Track(
                id="mic",
                kind="audio",
                clips=[{"id": "part", "asset": "sound", "span": {"start": 1, "end": 5}}],
            )
        ],
    )
    project = Project(
        assets=[Asset(id="sound", duration=1, streams=["audio"], path="a.wav")], sequences=[seq]
    )
    split = apply(project, Split(track="mic", clip_id="part", right_id="tail", at=2))
    full = plan(split.sequence("main"))
    preview = plan(seq, FrameRange(start=2, end=4))
    assert full.source_sample(full.audio[0]) == 0
    assert full.source_sample(full.audio[1]) == preview.source_sample(preview.audio[0]) == 1601
