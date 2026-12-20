"""Tests for an installed wheel release outside the source tree."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from openscissors import Clip, Project, Sequence, Track, packaging
from openscissors.media import probe
from openscissors.store import Store
from openscissors.timing import FrameRange

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_PACKAGE = REPO_ROOT / "src" / "openscissors"


def _installed_env(site_root: Path) -> dict[str, str]:
    from openscissors.workers import sanitized_environment

    env = sanitized_environment()
    env["PYTHONPATH"] = str(site_root)
    return env


def test_wheel_installs_outside_source_tree_and_renders(tmp_path):
    dist_one = tmp_path / "dist 发布 one"
    dist_two = tmp_path / "dist 发布 two"
    dist_one.mkdir()
    dist_two.mkdir()
    first = packaging.build_wheel(dist_one, source=REPO_ROOT, version="9.9.9")
    second = packaging.build_wheel(dist_two, source=REPO_ROOT, version="9.9.9")
    assert first["ok"] is True and second["ok"] is True
    assert Path(first["output"]).resolve().is_relative_to(dist_one.resolve())
    assert Path(first["output"]).resolve().parent != REPO_PACKAGE
    assert first["sha256"] == second["sha256"]
    assert first["filename"] == second["filename"] == "openscissors-9.9.9-py3-none-any.whl"
    assert "openscissors/handoff.py" in first["files"]
    assert "openscissors/packaging.py" in first["files"]
    assert "openscissors/scene/sdk/remotion_worker.mjs" in first["files"]

    site_root = tmp_path / "isolated release 环境"
    with zipfile.ZipFile(first["output"]) as wheel:
        wheel.extractall(site_root)
    record = packaging._verify_wheel(site_root)
    assert record["ok"] is True, record
    assert record["tags"] == ["py3-none-any"]
    assert record["metadata_name"] == "openscissors"
    assert record["metadata_version"] == "9.9.9"

    smoke = packaging.smoke_verify(site_root, python=sys.executable, run_launcher=False)
    assert smoke["ok"] is True, smoke
    assert smoke["import"]["inside_bundle"] is True
    imported = Path(smoke["import"]["file"]).resolve()
    assert imported.is_relative_to(site_root.resolve())
    assert not imported.is_relative_to(REPO_ROOT.resolve())
    assert smoke["cli_schema"]["ok"] is True

    env = _installed_env(site_root)
    probe_install = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, pathlib, importlib.metadata; "
            "import openscissors.handoff as handoff; "
            "print(json.dumps({'file': str(pathlib.Path(handoff.__file__).resolve()), "
            "'version': importlib.metadata.version('openscissors'), "
            "'engine': handoff.engine_info()['openscissors']}))",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe_install.stdout.strip().splitlines()[-1])
    handoff_path = Path(info["file"]).resolve()
    assert handoff_path.is_relative_to(site_root.resolve())
    assert not handoff_path.is_relative_to(REPO_ROOT.resolve())
    assert info["version"] == "9.9.9"
    assert info["engine"] == "9.9.9"

    project_root = tmp_path / "installed project 发布"
    media_dir = project_root / "media"
    media_dir.mkdir(parents=True)
    media_path = media_dir / "clip 视频.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=32x24:rate=12",
            "-frames:v",
            "8",
            "-c:v",
            "ffv1",
            str(media_path),
        ],
        check=True,
        capture_output=True,
    )
    asset = probe("clip", media_path).model_copy(update={"path": "media/clip 视频.mkv"})
    sequence = Sequence(
        id="main",
        fps=12,
        width=32,
        height=24,
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(Clip(id="clip", asset="clip", span=FrameRange(start=0, end=6)),),
            ),
        ),
    )
    Store(project_root / "project.osc.json").create(
        Project(assets=(asset,), sequences=(sequence,))
    )
    output = project_root / "short render 发布.mp4"
    cli_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "openscissors",
            "-p",
            "project.osc.json",
            "render",
            str(output),
            "--sequence",
            "main",
            "--no-segmented",
        ],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cli_run.returncode == 0, cli_run.stdout + cli_run.stderr
    assert output.is_file() and output.stat().st_size > 0
    result = probe("short", output)
    assert result.info.width == 32 and result.info.height == 24
    assert result.info.fps == 12
    assert "video" in result.streams
    assert result.duration is not None
    assert abs(float(result.duration) - 0.5) < 0.08

    schema_run = subprocess.run(
        [sys.executable, "-m", "openscissors", "schema"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert schema_run.returncode == 0, schema_run.stderr
    schema = json.loads(schema_run.stdout)
    assert "items" in schema and "$defs" in schema
    assert not Path(env["PYTHONPATH"]).resolve().is_relative_to(REPO_ROOT.resolve())
