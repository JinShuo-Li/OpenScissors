from fractions import Fraction

import pytest

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track


def test_project_checks_cross_references_and_limits():
    asset = Asset(id="src", path="a.mov", duration=1, streams=["video"])
    clip = Clip(id="c", asset="src", span={"start": 0, "end": 30})
    track = Track(id="V", kind="video", clips=[clip])
    seq = Sequence(id="s", tracks=[track])
    Project(assets=[asset], sequences=[seq])
    with pytest.raises(ValueError, match="Unknown asset"):
        Project(sequences=[seq])
    with pytest.raises(ValueError, match="exceeds"):
        Project(assets=[asset], sequences=[Sequence(id="s", fps=24, tracks=[track])])
    with pytest.raises(ValueError, match="no audio"):
        Project(
            assets=[asset],
            sequences=[Sequence(id="s", tracks=[Track(id="A", kind="audio", clips=[clip])])],
        )
    with pytest.raises(ValueError, match="overlap"):
        Track(id="V", kind="video", clips=[clip, clip])
    with pytest.raises(ValueError, match="Duplicate clip"):
        Sequence(id="s", tracks=[track, Track(id="V2", kind="video", clips=[clip])])


def test_source_clock_survives_save_and_reload():
    asset = Asset(id="cam", path="test.mov", duration=10, streams=["video"])
    clip = Clip(id="A", asset="cam", span=FrameRange(start=4, end=9), source_in="1/10")
    track = Track(id="V", kind="video", clips=[clip])
    seq = Sequence(id="main", fps="30000/1001", tracks=[track])
    project = Project(assets=[asset], sequences=[seq])
    assert clip.source_time(9, seq.fps) == Fraction(1, 10) + Fraction(5005, 30000)
    assert Project.model_validate_json(project.model_dump_json()) == project
