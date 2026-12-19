import json
import shutil
import subprocess

import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe, render
from openscissors.viewer import view

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def _ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


@pytest.fixture
def cut(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, hz in [("red", 440), ("blue", 880)]:
        path = tmp_path / f"{name}.mkv"
        _ffmpeg(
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
        AddTrack(track="bottom", kind="video"),
        AddTrack(track="top", kind="video"),
        AddTrack(track="mic", kind="audio"),
        Place(
            track="bottom",
            clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
        Place(
            track="top",
            clip={"id": "insert", "asset": "blue", "span": {"start": 12, "end": 24}},
        ),
        Place(
            track="mic",
            clip={"id": "main", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
    )


def test_render_requires_opt_in_to_replace_outputs(cut, tmp_path):
    out = tmp_path / "out.mp4"
    render(cut, "main", out, window=FrameRange(start=0, end=4))
    first = out.read_bytes()
    with pytest.raises(FileExistsError):
        render(cut, "main", out, window=FrameRange(start=0, end=8))
    assert out.read_bytes() == first
    render(cut, "main", out, window=FrameRange(start=0, end=12), overwrite=True)
    assert out.read_bytes() != first
    assert out.stat().st_size > 0


def test_failed_overwrite_keeps_previous_output(cut, tmp_path):
    out = tmp_path / "out.mp4"
    render(cut, "main", out, window=FrameRange(start=0, end=4))
    first = out.read_bytes()
    with pytest.raises(ValueError, match="exceeds"):
        render(cut, "main", out, window=FrameRange(start=0, end=999), overwrite=True)
    assert out.read_bytes() == first


def test_cli_overwrite_flag(cut, tmp_path, capsys, monkeypatch):
    from openscissors.cli import main
    from openscissors.store import Store

    project_path = tmp_path / "project.osc.json"
    Store(project_path).create(cut)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "clip.mp4"
    args = ["-p", str(project_path), "render", str(out), "--range", "0", "4"]
    assert main(args) == 0
    capsys.readouterr()
    assert main(args) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "command_failed"
    assert main([*args, "--overwrite"]) == 0
    assert json.loads(capsys.readouterr().out)["frames"] == 4


def test_inspect_overwrite(cut, tmp_path):
    from openscissors.inspection import inspect

    window = FrameRange(start=12, end=24)
    for kind, suffix in (("peek", ".png"), ("sheet", ".png"), ("listen", ".wav")):
        out = tmp_path / f"{kind}{suffix}"
        inspect(cut, tmp_path, kind, out, window=window, solo="mic")
        before = out.stat().st_mtime_ns
        with pytest.raises(FileExistsError):
            inspect(cut, tmp_path, kind, out, window=window, solo="mic")
        inspect(cut, tmp_path, kind, out, window=window, solo="mic", overwrite=True)
        assert out.stat().st_size > 50
        assert out.stat().st_mtime_ns >= before


def test_viewer_overwrite(project, tmp_path, monkeypatch):
    from openscissors.plan import plan

    monkeypatch.setattr(
        "openscissors.viewer.render", lambda p, seq, *a, **kw: plan(p.sequence(seq), kw["window"])
    )
    page = tmp_path / "timeline.html"
    view(project, "main", page, tmp_path)
    with pytest.raises(FileExistsError):
        view(project, "main", page, tmp_path)
    view(project, "main", page, tmp_path, overwrite=True)
