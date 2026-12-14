import pytest

from openscissors import Asset, Clip, Project, Sequence, Track


@pytest.fixture
def project():
    clip = Clip(id="one", asset="cam", source_in=1, span={"start": 10, "end": 40})
    return Project(
        assets=[Asset(id="cam", duration=8, streams=["video", "audio"], path="cam.mp4")],
        sequences=[
            Sequence(
                id="main",
                tracks=[
                    Track(id="V1", kind="video", clips=[clip]),
                    Track(id="A1", kind="audio"),
                ],
            )
        ],
    )
