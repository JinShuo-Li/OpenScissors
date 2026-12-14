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


def test_rich_cue_roundtrip(tmp_path):
    import pysubs2

    seq = Sequence(
        id="main",
        styles=[
            dict(),
            dict(
                name="Accent",
                font="Lato",
                weight=700,
                color="rgba(255,0,0,0.5)",
                italic=True,
                scale_x=90,
                spacing=3,
                shadow=2,
                underline=True,
            ),
        ],
        cues=[
            dict(
                text="The cut",
                span=dict(start=0, end=30),
                position=(50, 100),
                emphasis=[dict(start=4, end=7, style="Accent")],
            )
        ],
    )
    raw = encode(seq, "ass")
    s = pysubs2.SSAFile.from_string(raw, format_="ass")
    assert s[0].plaintext == "The cut"
    assert r"{\rAccent\b700}cut" in raw and r"\pos(50,100)" in raw
    accent = s.styles["Accent"]
    assert accent.primarycolor == pysubs2.Color(255, 0, 0, 127)
    assert accent.italic and accent.underline and accent.scalex == 90 and accent.spacing == 3
    assert "The cut" in encode(seq, "srt")
    with pytest.raises(ValueError, match="Emphasis"):
        Sequence(
            id="main",
            cues=[
                dict(
                    text="abc",
                    span=dict(start=0, end=10),
                    emphasis=[dict(start=0, end=4, style="Default")],
                )
            ],
        )


def test_custom_font_file(tmp_path):
    import subprocess

    if not shutil.which("fc-match"):
        pytest.skip("Needs a system font")
    font = subprocess.check_output(["fc-match", "-f", "%{file}", "Lato"], text=True)
    if not font or not font.lower().endswith((".ttf", ".otf", ".ttc")):
        pytest.skip("No OpenType font found")
    from pathlib import Path

    name = "custom face" + Path(font).suffix
    shutil.copyfile(font, tmp_path / name)
    seq = Sequence(
        id="main",
        width=320,
        height=180,
        styles=[dict(font_file=name, color="gold", italic=True)],
        cues=[dict(text="Motion", span=dict(start=0, end=6))],
    )
    assert "Arial" not in encode(seq, "ass", root=tmp_path)
    render(Project(sequences=[seq]), "main", tmp_path / "type.mp4", root=tmp_path)
