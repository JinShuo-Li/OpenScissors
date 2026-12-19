import shutil
import subprocess

import numpy as np
import pytest

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.composite import transition
from openscissors.edit import (
    AddTrack,
    GroupTransitionEdit,
    Place,
    Register,
    apply,
)
from openscissors.effects import Picture, Transition
from openscissors.media import probe
from openscissors.model import GroupTransition
from openscissors.video import frames


def _pixel(image, row, col):
    return tuple(int(v) for v in image[row, col])


def _frame(project, n, root):
    seq = project.sequence("main")
    data = next(frames(project, seq, FrameRange(start=n, end=n + 1), root))
    return np.frombuffer(data, dtype=np.uint8).reshape(seq.height, seq.width, 3)


def _clip_project(transition_spec):
    return apply(
        Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)]),
        Register(asset=Asset(id="red", kind="solid", solid="#FF0000")),
        Register(asset=Asset(id="blue", kind="solid", solid="#0000FF")),
        AddTrack(track="V1", kind="video"),
        Place(
            track="V1",
            clip={"id": "left", "asset": "red", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="V1",
            clip={
                "id": "right",
                "asset": "blue",
                "span": {"start": 24, "end": 48},
                "transition": transition_spec,
            },
        ),
    )


def test_clip_transition_ease_changes_progress_and_reaches_endpoints(tmp_path):
    smooth = _clip_project({"frames": 8, "ease": "smooth"})
    linear = _clip_project({"frames": 8})
    frame_before = _frame(smooth, 19, tmp_path)
    assert _pixel(frame_before, 0, 0) == (255, 0, 0)
    # Frame 22 has raw progress 3/9; smooth yields 0.259259.
    a = _frame(smooth, 22, tmp_path)
    b = _frame(linear, 22, tmp_path)
    assert _pixel(a, 0, 0)[0] == pytest.approx(255 * (1 - 0.259259), abs=1.5)
    assert _pixel(a, 0, 0)[2] == pytest.approx(255 * 0.259259, abs=1.5)
    assert _pixel(b, 0, 0)[0] == pytest.approx(255 * (1 - 3 / 9), abs=1.5)
    assert _pixel(b, 0, 0)[2] == pytest.approx(255 * (3 / 9), abs=1.5)
    # Frame 27 raw progress 8/9; smooth approaches but does not fully reach blue.
    late = _frame(smooth, 27, tmp_path)
    assert _pixel(late, 0, 0)[2] == pytest.approx(255 * (704 / 729), abs=1.5)
    assert _pixel(_frame(smooth, 28, tmp_path), 0, 0) == (0, 0, 255)


def test_feathered_wipe_and_push_soften_the_edge(tmp_path):
    project = _clip_project({"kind": "wipe", "frames": 12, "feather": 0.25})
    image = _frame(project, 24, tmp_path)
    # Linear t=7/13, cut at column 34, soft edge half-width 6 pixels.
    assert _pixel(image, 10, 0) == (0, 0, 255)
    assert _pixel(image, 10, 63) == (255, 0, 0)
    middle = _pixel(image, 10, 34)
    assert 110 < middle[0] < 145 and 110 < middle[2] < 145
    hard = _clip_project({"kind": "wipe", "frames": 12})
    assert _pixel(_frame(hard, 24, tmp_path), 10, 34) == (255, 0, 0)

    a = np.full((16, 32, 3), (0, 0, 255), np.uint8)
    b = np.full((16, 32, 3), (255, 0, 0), np.uint8)
    assert np.array_equal(transition(a, b, "wipe", 0, feather=0.2), a)
    assert np.array_equal(transition(a, b, "wipe", 1, feather=0.2), b)
    assert np.array_equal(transition(a, b, "push", 0, feather=0.2), a)
    assert np.array_equal(transition(a, b, "push", 1, feather=0.2), b)
    mixed = transition(a, b, "push", 0.5, feather=0.25)
    assert tuple(int(v) for v in mixed[8, 10]) == (0, 0, 255)
    assert tuple(int(v) for v in mixed[8, 21]) == (255, 0, 0)
    seam = tuple(int(v) for v in mixed[8, 16])
    assert abs(seam[0] - 128) <= 1 and seam[1] == 0 and abs(seam[2] - 128) <= 1
    wide = transition(a, b, "push", 0.5, feather=0.5)
    assert tuple(int(v) for v in wide[8, 11]) == (0, 0, 255)
    assert tuple(int(v) for v in wide[8, 21]) == (255, 0, 0)
    assert 0 < int(wide[8, 14, 0]) < 255 and 0 < int(wide[8, 16, 0]) < 255


def _grid_project(transition_spec, *, next_span=(24, 36), extra=None):
    ops = [
        Register(asset=Asset(id="red", kind="solid", solid="#FF0000")),
        Register(asset=Asset(id="green", kind="solid", solid="#00FF00")),
        Register(asset=Asset(id="blue", kind="solid", solid="#0000FF")),
        Register(asset=Asset(id="yellow", kind="solid", solid="#FFFF00")),
        Register(asset=Asset(id="aqua", kind="solid", solid="#00FFFF")),
        AddTrack(track="V1", kind="video"),
        AddTrack(track="V2", kind="video"),
        AddTrack(track="V3", kind="video"),
        AddTrack(track="V4", kind="video"),
        Place(
            track="V1",
            clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="V2",
            clip={
                "id": "tile-left",
                "asset": "green",
                "span": {"start": 0, "end": 24},
                "picture": {"scale": 0.5, "x": 0.25, "y": 0.25},
            },
        ),
        Place(
            track="V3",
            clip={
                "id": "tile-right",
                "asset": "blue",
                "span": {"start": 0, "end": 24},
                "picture": {"scale": 0.5, "x": 0.75, "y": 0.75},
            },
        ),
        Place(
            track="V4",
            clip={
                "id": "tile-top",
                "asset": "yellow",
                "span": {"start": 0, "end": 24},
                "picture": {"scale": 0.25, "x": 0.75, "y": 0.25},
            },
        ),
        Place(
            track="V1",
            clip={
                "id": "next",
                "asset": "aqua",
                "span": {"start": next_span[0], "end": next_span[1]},
            },
        ),
        GroupTransitionEdit(
            transition=GroupTransition(
                id="cut",
                at=24,
                transition=Transition(**transition_spec),
                outgoing=("V1", "V2", "V3", "V4"),
                incoming=("V1",),
            )
        ),
    ]
    if extra:
        ops.extend(extra)
    return apply(Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)]), *ops)


def test_group_transition_crossfades_layered_grid_to_next_shot(tmp_path):
    project = _grid_project({"kind": "dissolve", "frames": 8})
    before = _frame(project, 19, tmp_path)
    assert _pixel(before, 10, 10) == (0, 255, 0)
    assert _pixel(before, 40, 50) == (0, 0, 255)
    assert _pixel(before, 10, 45) == (255, 255, 0)
    # Incoming frame 20: progress 1/9 blends full outgoing grid into aqua.
    first = _frame(project, 20, tmp_path)
    assert _pixel(first, 10, 10)[0] == 0
    assert _pixel(first, 10, 10)[1] == 255
    assert _pixel(first, 10, 10)[2] == pytest.approx(255 / 9, abs=1.5)
    assert _pixel(first, 40, 50)[1] == pytest.approx(255 / 9, abs=1.5)
    # Frame 27 raw progress 8/9; frame 28 is the untouched incoming shot.
    last = _frame(project, 27, tmp_path)
    assert _pixel(last, 10, 10)[2] == pytest.approx(255 * 8 / 9, abs=1.5)
    after = _frame(project, 28, tmp_path)
    assert _pixel(after, 10, 10) == (0, 255, 255)
    assert _pixel(after, 40, 50) == (0, 255, 255)
    assert project.sequence("main").tracks[0].clips[-1].span.start == 24
    assert [t.clips[0].id for t in project.sequence("main").tracks[1:]] == [
        "tile-left",
        "tile-right",
        "tile-top",
    ]


def test_group_transition_ease_wipe_feather_and_edit_lifecycle(tmp_path):
    eased = _grid_project({"kind": "dissolve", "frames": 8, "ease": "smooth"})
    image = _frame(eased, 22, tmp_path)
    # raw 3/9; smooth 0.259259; aqua blue channel target ~66.
    assert _pixel(image, 10, 10)[2] == pytest.approx(255 * 0.259259, abs=1.5)
    wiped = _grid_project({"kind": "wipe", "frames": 8, "feather": 0.25})
    soft = _frame(wiped, 24, tmp_path)
    # Progress 5/9 at frame 24 cuts at column 36 with a 12-pixel soft edge.
    assert _pixel(soft, 40, 1) == (0, 255, 255)
    assert _pixel(soft, 2, 62) == (255, 0, 0)
    middle = _pixel(soft, 2, 36)
    assert 110 < middle[0] < 145 and 110 < middle[1] < 175

    group = _grid_project({"kind": "dissolve", "frames": 8})
    seq = group.sequence("main")
    removed = apply(
        group,
        GroupTransitionEdit(transition=seq.transitions[0], remove=True),
    )
    assert removed.sequence("main").transitions == ()
    # After removal the outgoing zones persist until each track clip ends.
    assert _pixel(_frame(removed, 22, tmp_path), 10, 10) == (0, 255, 0)


def test_group_transition_validation_diagnostics():
    red = Asset(id="red", kind="solid", solid="#FF0000")
    aqua = Asset(id="aqua", kind="solid", solid="#00FFFF")
    long = Asset(id="long", path="long.mkv", duration=2, streams=["video"])
    short = Asset(id="short", path="short.mkv", duration="1/4", streams=["video"])
    tiny = Asset(id="tiny", path="tiny.mkv", duration="1/8", streams=["video"])

    def seq(clips, transitions, extra=()):
        return Project(
            assets=[red, aqua, long, short, tiny],
            sequences=[
                Sequence(
                    id="main",
                    tracks=[
                        Track(id="V1", kind="video", clips=clips),
                        *extra,
                    ],
                    transitions=transitions,
                )
            ],
        )

    def group(transition=None, outgoing=("V1",), incoming=("V1",), at=24):
        return GroupTransition(
            id="cut",
            at=at,
            transition=transition or Transition(frames=6),
            outgoing=outgoing,
            incoming=incoming,
        )

    valid = Project(
        assets=[red, aqua, long, short, tiny],
        sequences=[
            Sequence(
                id="main",
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="base", asset="red", span={"start": 0, "end": 21}),
                            Clip(
                                id="next",
                                asset="long",
                                span={"start": 21, "end": 36},
                                source_in="1/8",
                            ),
                        ],
                    )
                ],
                transitions=[group()],
            )
        ],
    )
    # With cut at 24 and 6-frame transition, the window is [21, 27).
    assert (valid.sequence("main").transitions[0].start, valid.sequence("main").transitions[0].end) == (21, 27)

    with pytest.raises(ValueError, match="unknown video track"):
        seq(
            [Clip(id="base", asset="red", span={"start": 0, "end": 48})],
            [group(outgoing=("V1", "V9"))],
        )
    with pytest.raises(ValueError, match="cut must lie inside"):
        seq(
            [Clip(id="base", asset="red", span={"start": 0, "end": 48})],
            [group(at=0)],
        )
    with pytest.raises(ValueError, match="without group membership"):
        seq(
            [Clip(id="base", asset="red", span={"start": 0, "end": 48})],
            [group()],
            extra=[
                Track(
                    id="V2",
                    kind="video",
                    clips=[Clip(id="over", asset="red", span={"start": 0, "end": 48})],
                )
            ],
        )
    with pytest.raises(ValueError, match="overlaps a clip transition"):
        seq(
            [
                Clip(id="base", asset="red", span={"start": 0, "end": 24}),
                Clip(
                    id="next",
                    asset="aqua",
                    span={"start": 24, "end": 48},
                    transition=Transition(frames=10),
                ),
            ],
            [group()],
        )
    with pytest.raises(ValueError, match="starts before outgoing clip"):
        seq(
            [
                Clip(id="base", asset="red", span={"start": 22, "end": 24}),
                Clip(id="next", asset="aqua", span={"start": 24, "end": 48}),
            ],
            [group()],
        )
    with pytest.raises(ValueError, match="ends after incoming clip"):
        seq(
            [
                Clip(id="base", asset="red", span={"start": 0, "end": 24}),
                Clip(id="next", asset="aqua", span={"start": 24, "end": 26}),
                Clip(id="filler", asset="aqua", span={"start": 26, "end": 48}),
            ],
            [group()],
        )
    with pytest.raises(ValueError, match="windows overlap"):
        seq(
            [Clip(id="base", asset="red", span={"start": 0, "end": 48})],
            [
                group(transition=Transition(frames=10)),
                GroupTransition(
                    id="two",
                    at=28,
                    transition=Transition(frames=10),
                    outgoing=("V1",),
                    incoming=("V1",),
                ),
            ],
        )
    with pytest.raises(ValueError, match="Duplicate outgoing group track"):
        group(outgoing=("V1", "V1"))
    with pytest.raises(ValueError, match="Insufficient transition handles on next"):
        seq(
            [
                Clip(id="base", asset="red", span={"start": 0, "end": 24}),
                Clip(id="next", asset="short", span={"start": 24, "end": 27}),
            ],
            [group()],
        )
    with pytest.raises(ValueError, match="Insufficient transition handles on base"):
        seq(
            [
                Clip(id="base", asset="tiny", span={"start": 21, "end": 24}),
                Clip(id="next", asset="aqua", span={"start": 24, "end": 48}),
            ],
            [group()],
        )
