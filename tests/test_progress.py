import asyncio
import json
import shutil
import subprocess
import sys

import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe, render

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def _ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


@pytest.fixture
def cut(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    path = tmp_path / "source.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=64x48:rate=24:duration=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:v",
        "ffv1",
        "-c:a",
        "pcm_s16le",
        path,
    )
    p = apply(p, Register(asset=probe("cam", path)))
    return apply(
        p,
        AddTrack(track="V", kind="video"),
        AddTrack(track="A", kind="audio"),
        Place(track="V", clip={"id": "v", "asset": "cam", "span": {"start": 0, "end": 48}}),
        Place(track="A", clip={"id": "a", "asset": "cam", "span": {"start": 0, "end": 48}}),
    )


def test_software_render_reports_every_frame_and_phases(cut, tmp_path):
    events = []
    render(
        cut,
        "main",
        tmp_path / "soft.mp4",
        window=FrameRange(start=0, end=12),
        preview=True,
        progress=events.append,
    )
    rendering = [e for e in events if e["phase"] == "rendering"]
    assert [e["rendered"] for e in rendering] == list(range(13))
    assert all(e["total"] == 12 for e in events)
    assert events[-1] == {"phase": "finished", "rendered": 12, "total": 12}


def test_native_render_reports_encoding_progress(cut, tmp_path):
    events = []
    render(
        cut,
        "main",
        tmp_path / "native.mp4",
        window=FrameRange(start=0, end=24),
        progress=events.append,
    )
    phases = [e["phase"] for e in events]
    assert "encoding" in phases and phases[-1] == "finished"
    assert events[-1]["rendered"] == events[-1]["total"] == 24
    assert all(0 <= e["rendered"] <= 24 for e in events)
    # FFmpeg progress lines advance the frame counter on the native path.
    assert max(e["rendered"] for e in events if e["phase"] == "encoding") > 0


def test_cli_progress_json_lines_on_stderr(cut, tmp_path, capsys, monkeypatch):
    from openscissors.cli import main
    from openscissors.store import Store

    project = tmp_path / "project.osc.json"
    Store(project).create(cut)
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            [
                "-p",
                str(project),
                "render",
                "clip.mp4",
                "--range",
                "0",
                "8",
                "--progress",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["frames"] == 8
    lines = [json.loads(line) for line in captured.err.splitlines() if line.strip()]
    assert lines and lines[-1] == {"phase": "finished", "rendered": 8, "total": 8}
    assert all({"phase", "rendered", "total"} <= set(line) for line in lines)
    # The flag is opt-in: ordinary renders keep stderr clean.
    assert main(["-p", str(project), "render", "quiet.mp4", "--range", "0", "4"]) == 0
    assert capsys.readouterr().err == ""


def test_mcp_jobs_report_progress(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from openscissors.store import Store

    store = Store(tmp_path / "studio.json")
    store.create(Project(sequences=[Sequence(id="main", width=64, height=48)]))
    # A tiny captions-only clip keeps the render inside the software path and
    # lets the job expose frame-by-frame progress.
    op = dict(op="captions", cues=[dict(span=dict(start=0, end=4), text="Go")])

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(store.path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("edit", {"operations": [op]})
            assert not result.isError
            job = (
                await session.call_tool("render", {"output": "out.mp4"})
            ).structuredContent
            seen = None
            for _ in range(100):
                state = (
                    await session.call_tool("jobs", {"job_id": job["id"]})
                ).structuredContent
                seen = state[job["id"]]
                if seen["status"] == "done":
                    break
                assert {"phase", "rendered", "total"} <= set(seen["progress"])
                await asyncio.sleep(0.02)
            assert seen["status"] == "done", seen
            assert seen["progress"]["total"] == 4
            assert seen["progress"]["rendered"] == 4

    asyncio.run(exercise())
