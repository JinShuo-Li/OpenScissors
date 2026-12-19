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


@pytest.fixture
def media_cut(tmp_path):
    """A tiny 64x48 24 fps project with two colours and a tone for media tests."""
    import shutil
    import subprocess

    import pytest

    if not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")):
        pytest.skip("FFmpeg tools required")
    from openscissors.edit import AddTrack, Place, Register, apply
    from openscissors.media import probe

    def ffmpeg(*args):
        return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])

    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, hz in [("red", 440), ("blue", 880)]:
        path = tmp_path / f"{name}.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={name}:s=64x48:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate=48000:duration=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            path,
        )
        p = apply(p, Register(asset=probe(name, path)))
    return apply(
        p,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(track="V1", clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 48}}),
        Place(track="A1", clip={"id": "voice", "asset": "red", "span": {"start": 0, "end": 48}}),
    )
