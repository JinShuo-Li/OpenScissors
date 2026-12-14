import shutil

import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.captions import encode, read_cues
from openscissors.edit import apply
from openscissors.media import render


@pytest.mark.parametrize("fmt", ["srt", "vtt", "ass"])
def test_roundtrip(tmp_path, fmt):
    seq = Sequence(
        id="main",
        fps="30000/1001",
        cues=[dict(span=dict(start=30, end=65), text="Hello\n你好")],
    )
    path = tmp_path / f"text.{fmt}"
    path.write_text(encode(seq, fmt), encoding="utf8")
    assert read_cues(path, seq) == seq.cues


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_title_partial_export(tmp_path):
    import av

    p = apply(
        Project(sequences=[Sequence(id="main", width=320, height=180)]),
        dict(op="captions", cues=[dict(span=dict(start=30, end=60), text="Hello")]),
    )
    output = tmp_path / "title.mp4"
    render(p, "main", output, window=FrameRange(start=29, end=32))
    with av.open(str(output)) as f:
        frames = list(f.decode(video=0))
        video = f.streams.video[0]
        assert video.duration * video.time_base == 3 / p.sequence("main").fps
        assert len(frames) == 3
        assert frames[0].to_ndarray(format="rgb24").max() < 20
        assert frames[1].to_ndarray(format="rgb24").max() > 150
