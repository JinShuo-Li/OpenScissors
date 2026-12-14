from fractions import Fraction

import pytest

from openscissors.edit import apply


def video(p):
    return p.sequence("main").tracks[0].clips


def edit(p, op, **kw):
    return apply(p, dict(op=op, track="V1", **kw))


def test_insert_lift_and_extract(project):
    p = edit(
        project, "insert", clip=dict(id="insert", asset="cam", span=dict(start=20, end=27))
    )
    assert [c.span.start for c in video(p)] == [10, 20, 27]
    for kind, start in [("lift", 27), ("extract", 20)]:
        a, b = video(edit(p, kind, span=dict(start=20, end=27)))
        assert b.source_in == Fraction(4, 3) and b.span.start == start


def test_speed_split_and_inverse(project):
    p = edit(project, "retime", clip_id="one", rate="1/2", end_rate="3/2")
    c = video(p)[0]
    assert c.timeline_frame(c.source_time(31, 30), 30) == 31
    a, b = video(edit(p, "split", clip_id="one", at=24, right_id="tail"))
    for f in range(10, 41):
        assert (a if f < 24 else b).source_time(f, 30) == c.source_time(f, 30)
    assert video(edit(project, "retime", clip_id="one", duration=15))[0].rate == 2
    with pytest.raises(ValueError):
        edit(project, "retime", clip_id="one", rate=-3)


def test_adjacent_edits(project):
    p = edit(project, "split", clip_id="one", right_id="second", at=20)
    p = edit(p, "split", clip_id="second", right_id="third", at=30)
    p = edit(p, "slide", clip_id="second", frames=2)
    assert video(p)[1].source_in == Fraction(4, 3)
    p = edit(p, "roll", clip_id="one", frames=-2)
    assert video(p)[1].span.start == 20
    assert video(edit(p, "slip", clip_id="second", seconds="1/15"))[1].source_in == Fraction(
        4, 3
    )


def test_binding_locks_cycle_and_deleted_target(project):
    p = apply(
        project,
        dict(
            op="place",
            track="A1",
            clip=dict(
                id="mic",
                asset="cam",
                span=dict(start=0, end=9),
                anchor=dict(target="one", offset=2),
            ),
        ),
    )
    with pytest.raises(ValueError, match="cycle"):
        edit(p, "bind", clip_id="one", anchor=dict(target="mic"))
    locked = apply(p, dict(op="lock", track="A1", locked=True))
    with pytest.raises(ValueError, match="locked"):
        edit(locked, "move", clip_id="one", at=12)
    moved = edit(p, "move", clip_id="one", at=12)
    seq = edit(moved, "remove", clip_id="one").sequence("main")
    assert seq.orphans == ["mic"]
    assert seq.tracks[1].clips[0].span.start == 14


def test_beat_moves_linked_items_and_resolves_time(project):
    p = apply(
        project,
        dict(op="mark", marker=dict(id="hit", kind="beat", at=18)),
        dict(op="bind", track="V1", clip_id="one", anchor=dict(target="hit", offset=-3)),
    )
    seq = p.sequence("main")
    assert seq.resolve_time("@one") == seq.resolve_time("0.5s") == 15
    assert seq.resolve_time("@hit") == seq.resolve_time("18f") == 18
    p = apply(p, dict(op="mark", marker=dict(id="hit", kind="beat", at=33)))
    assert video(p)[0].span.start == 30


def test_reverse_and_join_preserve_source_interval(project):
    p = edit(project, "retime", clip_id="one", rate=-1)
    c = video(p)[0]
    assert c.source_in == 2 and c.source_time(40, 30) == 1
    p = edit(p, "split", clip_id="one", right_id="tail", at=25)
    assert video(edit(p, "join", clip_id="one")) == (c,)
    p = edit(p, "slip", clip_id="tail", seconds="1/2")
    with pytest.raises(ValueError, match="continuous"):
        edit(p, "join", clip_id="one")
