from fractions import Fraction

import pytest

from openscissors import Asset, Clip, Project, ProtectedRange, Sequence, Track
from openscissors.edit import (
    Adjust,
    Batch,
    Clear,
    Join,
    Lock,
    Move,
    Place,
    Protect,
    RangeEdit,
    Remove,
    Replace,
    Retime,
    Slip,
    Splice,
    Split,
    Trim,
    apply,
)
from openscissors.timing import FrameRange


def _span(start, end):
    return FrameRange(start=start, end=end)


def _range_project():
    asset = Asset(id="cam", duration=20, streams=["video", "audio"], path="cam.mp4")
    return Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=30,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="pre", asset="cam", span=_span(0, 10)),
                            Clip(
                                id="mid",
                                asset="cam",
                                span=_span(10, 40),
                                source_in=1,
                            ),
                            Clip(id="post", asset="cam", span=_span(50, 60)),
                        ],
                    ),
                    Track(
                        id="A1",
                        kind="audio",
                        clips=[
                            Clip(
                                id="voice",
                                asset="cam",
                                span=_span(5, 45),
                                source_in=2,
                            )
                        ],
                    ),
                ],
            )
        ],
    )


def _clip_map(project):
    return {
        clip.id: clip
        for track in project.sequence("main").tracks
        for clip in track.clips
    }


def test_range_extract_ripples_selected_tracks_and_preserves_source_frames():
    project = _range_project()
    result = apply(project, RangeEdit(spans=(_span(20, 30),), mode="extract"))
    clips = _clip_map(result)
    tracks = {t.id: t for t in result.sequence("main").tracks}
    assert [c.id for c in tracks["V1"].clips] == ["pre", "mid", "mid.at30", "post"]
    assert [c.id for c in tracks["A1"].clips] == ["voice", "voice.at30"]
    assert clips["pre"].span == _span(0, 10)
    assert clips["mid"].span == _span(10, 20)
    assert clips["mid.at30"].span == _span(20, 30)
    assert clips["post"].span == _span(40, 50)
    assert clips["voice"].span == _span(5, 20)
    assert clips["voice.at30"].span == _span(20, 35)

    # Exact source mappings survive the cut: new frame 20 of the right piece
    # continues at source frame 30.
    assert clips["mid"].map_time(20, Fraction(30)) == Fraction(1) + Fraction(10, 30)
    assert clips["mid.at30"].source_in == Fraction(1) + Fraction(20, 30)
    assert clips["mid.at30"].map_time(20, Fraction(30)) == clips["mid.at30"].source_in
    assert clips["post"].source_in == 0
    assert clips["post"].map_time(40, Fraction(30)) == 0
    assert clips["voice.at30"].source_in == Fraction(2) + Fraction(25, 30)
    assert clips["voice"].map_time(20, Fraction(30)) == Fraction(2) + Fraction(15, 30)
    # Timeline shrank by exactly ten frames; no overlaps remain.
    assert result.sequence("main").duration_frames == 50
    for track in tracks.values():
        for left, right in zip(track.clips, track.clips[1:], strict=False):
            assert left.span.end <= right.span.start


def test_range_extract_multiple_spans_generates_unique_piece_ids():
    asset = Asset(id="cam", duration=20, streams=["video"], path="cam.mp4")
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=30,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[Clip(id="main", asset="cam", span=_span(0, 40))],
                    )
                ],
            )
        ],
    )
    result = apply(
        project,
        RangeEdit(spans=(_span(10, 15), _span(25, 30)), tracks=("V1",)),
    )
    clips = result.sequence("main").tracks[0].clips
    assert [(c.id, c.span.start, c.span.end) for c in clips] == [
        ("main", 0, 10),
        ("main.at15", 10, 20),
        ("main.at30", 20, 30),
    ]
    assert clips[0].map_time(10, Fraction(30)) == Fraction(10, 30)
    assert clips[1].source_in == Fraction(15, 30)
    assert clips[2].source_in == Fraction(30, 30)
    # Collision with an existing ID is avoided deterministically.
    clash = apply(
        project,
        Place(
            track="V1",
            clip={
                "id": "main.at15",
                "asset": "cam",
                "span": {"start": 45, "end": 50},
            },
        ),
    )
    avoided = apply(clash, RangeEdit(spans=(_span(10, 15), _span(25, 30))))
    ids = [c.id for c in avoided.sequence("main").tracks[0].clips]
    assert "main.at15.2" in ids
    assert len(ids) == len(set(ids))


def test_range_lift_leaves_gaps_and_selected_tracks_only():
    project = _range_project()
    lifted = apply(project, RangeEdit(spans=(_span(20, 30),), mode="lift"))
    clips = _clip_map(lifted)
    assert [c.id for c in lifted.sequence("main").tracks[0].clips] == [
        "pre",
        "mid",
        "mid.at30",
        "post",
    ]
    assert clips["mid"].span == _span(10, 20)
    assert clips["mid.at30"].span == _span(30, 40)
    assert clips["post"].span == _span(50, 60)
    assert [c.id for c in lifted.sequence("main").tracks[1].clips] == [
        "voice",
        "voice.at30",
    ]
    assert clips["voice.at30"].span == _span(30, 45)
    assert lifted.sequence("main").duration_frames == 60

    only_audio = apply(project, RangeEdit(spans=(_span(20, 30),), tracks=("A1",)))
    assert only_audio.sequence("main").tracks[0] == project.sequence("main").tracks[0]
    assert [c.id for c in only_audio.sequence("main").tracks[1].clips] == [
        "voice",
        "voice.at30",
    ]


def test_range_and_protect_validation_rules():
    with pytest.raises(ValueError, match="sorted"):
        RangeEdit(spans=(_span(20, 30), _span(10, 15)))
    with pytest.raises(ValueError, match="disjoint"):
        RangeEdit(spans=(_span(10, 20), _span(19, 30)))
    with pytest.raises(ValueError, match="unique"):
        RangeEdit(spans=(_span(10, 20),), tracks=("V1", "V1"))
    project = _range_project()
    with pytest.raises(ValueError, match="Unknown track: V9"):
        apply(project, RangeEdit(spans=(_span(10, 20),), tracks=("V9",)))
    locked = apply(project, Lock(track="V1", locked=True))
    with pytest.raises(ValueError, match="Operation 0.*Track V1 is locked"):
        apply(locked, RangeEdit(spans=(_span(10, 20),)))
    with pytest.raises(ValueError, match="references unknown track: V9"):
        apply(
            project,
            Protect(
                protection=ProtectedRange(
                    id="intro", span=_span(10, 20), tracks=("V9",)
                )
            ),
        )


def test_protect_lifecycle_roundtrip_and_json_batch():
    project = _range_project()
    protected = apply(
        project,
        Protect(
            protection=ProtectedRange(
                id="intro", span=_span(10, 20), label="intro", tracks=("V1",)
            )
        ),
    )
    assert protected.sequence("main").protected == (
        ProtectedRange(id="intro", span=_span(10, 20), label="intro", tracks=("V1",)),
    )
    assert Project.model_validate_json(protected.model_dump_json()) == protected
    updated = apply(
        protected,
        Protect(
            protection=ProtectedRange(
                id="intro", span=_span(12, 20), label="tightened"
            )
        ),
    )
    assert updated.sequence("main").protected[0].tracks == ()
    assert updated.sequence("main").protected[0].label == "tightened"
    removed = apply(
        updated,
        Protect(
            protection=ProtectedRange(
                id="intro", span=_span(12, 20), label="tightened"
            ),
            remove=True,
        ),
    )
    assert removed.sequence("main").protected == ()
    with pytest.raises(ValueError, match="Duplicate timeline item ID: mid"):
        apply(
            project,
            Protect(protection=ProtectedRange(id="mid", span=_span(10, 20))),
        )

    ops = Batch.validate_json(
        '[{"op":"protect","protection":{"id":"r","span":{"start":20,"end":30}}},'
        '{"op":"range","spans":[{"start":20,"end":30}],"mode":"lift"}]'
    )
    # Protect then RangeEdit refuses because the newly protected range overlaps.
    with pytest.raises(ValueError, match="Protected range r"):
        apply(project, *ops)
    with pytest.raises(ValueError, match="Protected range r"):
        apply(
            project,
            Protect(protection=ProtectedRange(id="r", span=_span(20, 30))),
            RangeEdit(spans=(_span(20, 30),), mode="lift"),
        )


def test_protected_ranges_block_destructive_clip_ops_without_mutating_input():
    project = _range_project()
    protected = apply(
        project,
        Protect(
            protection=ProtectedRange(
                id="intro", span=_span(15, 25), tracks=("V1",)
            )
        ),
    )
    snapshot = protected.model_dump_json()
    attempts = [
        Clear(track="V1", op="lift", span=_span(16, 18)),
        Splice(
            track="V1",
            op="overwrite",
            clip=Clip(id="new", asset="cam", span=_span(16, 18)),
        ),
        Splice(
            track="V1",
            op="insert",
            clip=Clip(id="new", asset="cam", span=_span(16, 18)),
        ),
        Remove(track="V1", clip_id="mid"),
        Move(track="V1", clip_id="mid", at=12),
        Trim(track="V1", clip_id="mid", span=_span(12, 18)),
        Split(track="V1", clip_id="mid", at=20, right_id="right"),
        Replace(track="V1", clip_id="mid", asset="cam", source_in=2),
        Slip(track="V1", clip_id="mid", seconds=Fraction(1, 30)),
        Retime(track="V1", clip_id="mid", rate=2),
        RangeEdit(spans=(_span(24, 26),)),
    ]
    for op in attempts:
        with pytest.raises(ValueError, match="Protected range intro"):
            apply(protected, op)
        assert protected.model_dump_json() == snapshot
    # The range is scoped to V1, so editing A1 still works.
    edited = apply(protected, Remove(track="A1", clip_id="voice"))
    assert [c.id for c in edited.sequence("main").tracks[0].clips] == [
        "pre",
        "mid",
        "post",
    ]
    # Editing a clip outside the protected range on V1 is allowed.
    outside = apply(protected, Slip(track="V1", clip_id="post", seconds=Fraction(1, 30)))
    assert outside.sequence("main").tracks[0].clips[2].source_in == Fraction(1, 30)


def test_protected_empty_ranges_refuse_overlap_even_without_clips():
    project = _range_project()
    protected = apply(
        project,
        Protect(
            protection=ProtectedRange(
                id="gap", span=_span(31, 39), tracks=("V1",)
            )
        ),
    )
    assert protected.sequence("main").tracks[0].clips[1].span == _span(10, 40)
    # Spans 40..50 are the genuinely empty gap; 31..39 lies inside "mid".
    gap_protected = apply(
        protected,
        Protect(
            protection=ProtectedRange(
                id="empty", span=_span(42, 48), tracks=("V1",)
            )
        ),
        Protect(
            protection=ProtectedRange(
                id="gap", span=_span(31, 39), tracks=("V1",)
            ),
            remove=True,
        ),
    )
    with pytest.raises(ValueError, match="Protected range empty"):
        apply(gap_protected, Clear(track="V1", op="lift", span=_span(44, 46)))
    with pytest.raises(ValueError, match="Protected range empty"):
        apply(gap_protected, RangeEdit(spans=(_span(44, 46),), tracks=("V1",)))
    with pytest.raises(ValueError, match="Protected range empty"):
        apply(
            gap_protected,
            Splice(
                track="V1",
                op="insert",
                clip=Clip(id="new", asset="cam", span=_span(44, 46)),
            ),
        )
    # Protecting a different track allows editing V1's empty gap.
    other_scope = apply(
        apply(
            gap_protected,
            Protect(
                protection=ProtectedRange(
                    id="empty", span=_span(42, 48), tracks=("A1",)
                )
            ),
        ),
        Clear(track="V1", op="lift", span=_span(44, 46)),
    )
    assert other_scope.sequence("main").protected[-1].tracks == ("A1",)


def test_ripple_and_page_shifts_cannot_move_content_through_protection():
    asset = Asset(id="cam", duration=20, streams=["video"], path="cam.mp4")
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=30,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="pre", asset="cam", span=_span(0, 10)),
                            Clip(id="keep", asset="cam", span=_span(20, 40)),
                        ],
                    )
                ],
            )
        ],
    )
    protected = apply(
        project,
        Protect(
            protection=ProtectedRange(
                id="gate", span=_span(22, 32), tracks=("V1",)
            )
        ),
    )
    with pytest.raises(ValueError, match="Protected range gate prevents editing"):
        apply(protected, Remove(track="V1", clip_id="pre", ripple=True))
    with pytest.raises(ValueError, match="Protected range gate prevents editing"):
        apply(protected, RangeEdit(spans=(_span(0, 5),), tracks=("V1",)))
    # Lift does not shift the protected clip, so removing "pre" is allowed.
    lifted = apply(protected, Remove(track="V1", clip_id="pre"))
    assert lifted.sequence("main").tracks[0].clips[0].id == "keep"
    assert lifted.sequence("main").tracks[0].clips[0].span == _span(20, 40)


def test_adjust_and_join_refuse_edits_overlapping_protection():
    asset = Asset(id="cam", duration=20, streams=["video"], path="cam.mp4")
    joined = Clip(id="right", asset="cam", span=_span(20, 40), source_in=Fraction(2, 3))
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=30,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="left", asset="cam", span=_span(0, 20)),
                            joined,
                        ],
                    )
                ],
            )
        ],
    )
    protected = apply(
        project,
        Protect(
            protection=ProtectedRange(
                id="cut", span=_span(15, 25), tracks=("V1",)
            )
        ),
    )
    with pytest.raises(ValueError, match="Protected range cut"):
        apply(protected, Join(track="V1", clip_id="left"))
    with pytest.raises(ValueError, match="Protected range cut"):
        apply(protected, Adjust(track="V1", clip_id="left", op="roll", frames=2))
    middle_project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=30,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="left", asset="cam", span=_span(0, 20)),
                            Clip(
                                id="middle",
                                asset="cam",
                                span=_span(20, 40),
                                source_in=Fraction(2, 3),
                            ),
                            Clip(id="right", asset="cam", span=_span(40, 60)),
                        ],
                    )
                ],
            )
        ],
    )
    slide_protected = apply(
        middle_project,
        Protect(
            protection=ProtectedRange(
                id="slide", span=_span(25, 35), tracks=("V1",)
            )
        ),
    )
    with pytest.raises(ValueError, match="Protected range slide"):
        apply(
            slide_protected,
            Adjust(track="V1", clip_id="middle", op="slide", frames=2),
        )
