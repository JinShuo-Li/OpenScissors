from fractions import Fraction

import pytest

from openscissors import Asset, Project, Sequence
from openscissors.edit import (
    AddTrack,
    Batch,
    CreateSequence,
    Lock,
    Move,
    Place,
    Register,
    Remove,
    Replace,
    Split,
    Trim,
    apply,
)


def video(p):
    return p.sequence("main").tracks[0].clips


def test_batch_preserves_sources_and_other_tracks(project):
    result = apply(
        project,
        Split(track="V1", clip_id="one", at=21, right_id="two"),
        Trim(track="V1", clip_id="one", span={"start": 12, "end": 20}),
        Move(track="V1", clip_id="two", at=30),
    )
    a, b = video(result)
    assert a.source_in == Fraction(16, 15)
    assert b.source_in == Fraction(41, 30)
    assert b.span.end == 49
    assert result.revision == 1
    assert video(project)[0].span.length == 30
    assert result.sequence("main").tracks[1] == project.sequence("main").tracks[1]


def test_ripple_only_on_selected_track(project):
    linked = apply(
        project,
        Place(track="A1", clip={"id": "mic", "asset": "cam", "span": {"start": 10, "end": 40}}),
        Split(track="V1", clip_id="one", at=25, right_id="two"),
    )
    lifted = apply(linked, Remove(track="V1", clip_id="one"))
    shorter = apply(linked, Remove(track="V1", clip_id="one", ripple=True))
    assert video(lifted)[0].span.start == 25
    assert video(shorter)[0].span.start == 10
    assert shorter.sequence("main").duration_frames == 40


def test_failed_batch_leaves_input_untouched(project):
    before = project.model_dump_json()
    with pytest.raises(ValueError, match="Operation 1.*locked"):
        apply(project, Lock(track="V1", locked=True), Remove(track="V1", clip_id="one"))
    assert project.model_dump_json() == before
    assert apply(project, Lock(track="V1", locked=False)) is project
    with pytest.raises(ValueError, match="overlapping"):
        apply(
            project,
            Split(track="V1", clip_id="one", at=15, right_id="two"),
            Move(track="V1", clip_id="two", at=11),
        )


def test_replace_in_place_and_source_bounds(project):
    asset = Asset(id="b", duration=1, path="b.mp4", streams=["video"])
    updated = apply(
        project,
        Register(asset=asset),
        Replace(track="V1", clip_id="one", asset="b", source_in=0),
    )
    assert video(updated)[0].span == video(project)[0].span
    assert video(updated)[0].asset == "b"
    with pytest.raises(ValueError, match="exceeds"):
        apply(updated, Trim(track="V1", clip_id="one", span={"start": 10, "end": 41}))


def test_json_operations_share_python_semantics():
    ops = Batch.validate_json(
        '[{"op":"sequence","value":{"id":"main"}},{"op":"track","track":"V","kind":"video"}]'
    )
    assert apply(Project(), *ops) == apply(
        Project(), CreateSequence(value=Sequence(id="main")), AddTrack(track="V", kind="video")
    )
    with pytest.raises(ValueError):
        Batch.validate_json('[{"op":"remove","clip_id":"c","track":"v","ripplee":true}]')
