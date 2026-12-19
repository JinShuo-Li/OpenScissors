import pytest

from openscissors import Asset, Clip, Project, Sequence, Track


def _project(assets, clips, fps="30"):
    track = Track(
        id="V",
        kind="video",
        clips=[
            Clip(
                id=name,
                asset=asset,
                span=span,
                source_in=source,
                transition=transition,
            )
            for name, asset, span, source, transition in clips
        ],
    )
    return Project(assets=assets, sequences=[Sequence(id="main", fps=fps, tracks=[track])])


def test_outgoing_handle_error_reports_exact_shortfall():
    assets = [
        Asset(id="a", path="a.mkv", duration=1, streams=["video"]),
        Asset(id="long", path="long.mkv", duration=2, streams=["video"]),
    ]
    with pytest.raises(ValueError) as caught:
        _project(
            assets,
            [
                ("left", "a", {"start": 0, "end": 30}, 0, None),
                (
                    "right",
                    "long",
                    {"start": 30, "end": 60},
                    "1/2",
                    {"frames": 6},
                ),
            ],
        )
    message = str(caught.value)
    assert "Insufficient transition handles on left" in message
    assert "outgoing handle" in message
    assert "needs 3 frames (0.100 s)" in message
    assert "has 0 frames (0.000 s)" in message
    assert "short by 3 frames (0.100 s)" in message


def test_incoming_handle_error_reports_exact_shortfall():
    assets = [
        Asset(id="a", path="a.mkv", duration=1, streams=["video"]),
        Asset(id="long", path="long.mkv", duration=2, streams=["video"]),
    ]
    with pytest.raises(ValueError) as caught:
        _project(
            assets,
            [
                ("left", "long", {"start": 0, "end": 30}, 0, None),
                ("right", "a", {"start": 30, "end": 60}, 0, {"frames": 6}),
            ],
        )
    message = str(caught.value)
    assert "Insufficient transition handles on right" in message
    assert "incoming handle" in message
    assert "needs 3 frames (0.100 s)" in message
    assert "has 0 frames (0.000 s)" in message
    assert "short by 3 frames (0.100 s)" in message


def test_fractional_rate_handle_shortfall_uses_exact_seconds():
    assets = [
        Asset(id="a", path="a.mkv", duration=1, streams=["video"]),
        Asset(id="long", path="long.mkv", duration=2, streams=["video"]),
    ]
    with pytest.raises(ValueError) as caught:
        _project(
            assets,
            [
                ("left", "long", {"start": 0, "end": 30}, 0, None),
                ("right", "a", {"start": 30, "end": 60}, 0, {"frames": 6}),
            ],
            fps="30000/1001",
        )
    message = str(caught.value)
    # 3 frames at 30000/1001 fps is 1001/10000 s = 0.1001 s.
    assert "needs 3 frames (0.100 s)" in message
    assert "short by 3 frames" in message


def test_partial_available_handle_reports_remaining_shortfall():
    assets = [Asset(id="a", path="a.mkv", duration=1, streams=["video"])]
    # left ends at 0.9 s, leaving 0.1 s (3 frames) of outgoing handle in the
    # asset; a 12-frame transition wants 6 frames of outgoing handle.
    with pytest.raises(ValueError) as caught:
        _project(
            assets,
            [
                ("left", "a", {"start": 0, "end": 27}, 0, None),
                ("right", "a", {"start": 27, "end": 57}, 0, {"frames": 12}),
            ],
        )
    message = str(caught.value)
    assert "Insufficient transition handles on left" in message
    assert "needs 6 frames (0.200 s)" in message
    assert "has 3 frames (0.100 s)" in message
    assert "short by 3 frames (0.100 s)" in message
