import json
import shutil
import subprocess
from pathlib import Path

import pytest

from openscissors import Project, Sequence
from openscissors.motion import bake, initialize
from openscissors.store import ConflictError, Store


def test_workspace(tmp_path):
    workspace = tmp_path / "motion"
    initialize(workspace)
    manifest = json.loads((workspace / "package.json").read_text())
    assert manifest["dependencies"]["remotion"] == manifest["dependencies"]["@remotion/cli"]
    assert (workspace / "index.tsx").is_file()
    with pytest.raises(FileExistsError):
        initialize(workspace)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_bake_replacement_history_and_failures(monkeypatch, tmp_path):
    store = Store(tmp_path / "project.osc.json")
    store.create(Project(sequences=[Sequence(id="main", fps=30, width=64, height=48)]))

    def render(directory, entry, command, args, browser):
        assert command == "render" and "--pixel-format=yuva444p10le" in args
        props = json.loads(Path(args[2].split("=", 1)[1]).read_text())
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color={props['color']}@0.5:s=64x48:r=30:d=1,format=yuva444p10le",
                "-c:v",
                "prores_ks",
                "-profile:v",
                "4444",
                args[1],
            ],
            check=True,
        )

    monkeypatch.setattr("openscissors.motion._run", render)
    args = store, tmp_path, "LowerThird", "title"
    bake(*args, track="V2", at="1s", props={"color": "red"})
    first = store.load()
    assert first.sequence("main").tracks[0].clips[0].span.start == 30
    assert first.asset("title").info.alpha
    with pytest.raises(ConflictError):
        bake(*args, replace=True, expected=0)
    with pytest.raises(ValueError):
        bake(*args, props={"color": "blue"})
    assert store.load() == first
    bake(*args, replace=True, props={"color": "blue"})
    second = store.load()
    assert first.sequences == second.sequences
    assert first.assets != second.assets
    assert (tmp_path / first.asset("title").path).exists()
    assert store.undo().assets == first.assets
    assert store.redo().assets == second.assets
