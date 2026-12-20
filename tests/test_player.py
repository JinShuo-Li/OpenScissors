"""Tests for the self-contained embeddable HTML/JS preview player."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from openscissors.captions import Cue, Style
from openscissors.model import Asset, Clip, Marker, Project, Sequence, Track
from openscissors.player import (
    MANIFEST_FORMAT,
    PLAYER_FORMAT,
    PLAYER_VERSION,
    add_commands,
    build_player,
    create_player,
    execute,
    validate_player,
)
from openscissors.timing import FrameRange

HAS_FFMPEG = bool(shutil.which("ffmpeg"))
HAS_NODE = bool(shutil.which("node"))
requires_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
requires_node = pytest.mark.skipif(not HAS_NODE, reason="Node.js required")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def preview_video(tmp_path_factory) -> Path:
    if not HAS_FFMPEG:
        pytest.skip("FFmpeg tools required")
    path = tmp_path_factory.mktemp("player-preview") / "preview.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=24",
            "-frames:v",
            "12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )
    return path


def _project() -> Project:
    asset = Asset(id="bg", kind="solid", solid="#224466")
    sequence = Sequence(
        id="main",
        fps=24,
        width=64,
        height=48,
        markers=(
            Marker(id="intro", at=0, kind="event", text="Start"),
            Marker(id="beat", at=5, kind="beat", text="Hit"),
        ),
        cues=(
            Cue(
                id="cue-a",
                span=FrameRange(start=2, end=6),
                text="Hello & <world>",
                style="Default",
                speaker="Narrator",
            ),
            Cue(
                id="cue-b",
                span=FrameRange(start=7, end=10),
                text="Second line",
                style="Accent",
            ),
        ),
        styles=(
            Style(
                name="Default",
                font="Arial",
                size=24,
                color="#FFFFFF",
                outline_color="#000000",
            ),
            Style(name="Accent", font="Georgia", size=30, color="#FFAA00"),
        ),
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(id="bg-clip", asset="bg", span=FrameRange(start=0, end=12)),
                ),
            ),
        ),
    )
    return Project(revision=1, assets=(asset,), sequences=(sequence,))


def _copier(preview_video: Path, calls: list | None = None):
    def renderer(project, sequence, output, *, root, preview, overwrite):
        if calls is not None:
            calls.append(
                {
                    "sequence": sequence,
                    "root": str(root),
                    "preview": preview,
                    "overwrite": overwrite,
                    "output": str(output),
                }
            )
        shutil.copyfile(preview_video, output)

    return renderer


def test_create_player_from_preview_normalizes_data_and_thumbnails(
    preview_video, tmp_path
):
    output = tmp_path / "player"
    title = 'Demo <script>alert("x")</script> & "quoted"'
    result = create_player(
        output,
        preview=preview_video,
        fps=Fraction(24),
        duration_frames=12,
        width=64,
        height=48,
        title=title,
        markers=[
            {"id": "m1", "at": 3, "kind": "event", "text": "Marker one"},
            {"id": "m1", "frame": 4, "text": "Duplicate id"},
            {"id": "m2", "time": 0.25, "kind": "beat", "text": "From time"},
            {"id": "late", "at": 999, "text": "Clamped"},
        ],
        captions=[
            {
                "id": "c1",
                "startFrame": 1,
                "endFrame": 5,
                "text": "First caption",
                "style": "Default",
                "speaker": "SPK",
            },
            {
                "id": "c1",
                "start": 0.25,
                "end": 0.375,
                "text": "Second caption",
                "style": "Accent",
            },
        ],
        styles={
            "Default": Style(
                name="Default",
                font="Arial",
                size=24,
                color="#FFFFFF",
                outline_color="#000000",
            ),
            "Accent": {
                "color": "#FFAA00",
                "font": "Georgia",
                "size": 30,
                "outline_color": "not-a-color",
            },
        },
        props={"intensity": 4, "enabled": True, "title": "A & B", "count": 2},
        controls=[
            {
                "id": "intensity-ctl",
                "type": "range",
                "label": "Intensity",
                "prop": "intensity",
                "value": 99,
                "min": 0,
                "max": 10,
                "step": 0.5,
            },
            {
                "id": "enabled-ctl",
                "type": "checkbox",
                "prop": "enabled",
                "value": False,
            },
            {
                "id": "mode-ctl",
                "type": "select",
                "prop": "mode",
                "options": [{"label": "One", "value": 1}, "Two"],
                "value": 1,
            },
            {"id": "note-ctl", "type": "text", "prop": "note", "value": "hello"},
            {"id": "go", "type": "button", "label": "Go", "value": None},
        ],
        thumbnails=4,
    )
    assert result["format"] == PLAYER_FORMAT
    assert result["version"] == PLAYER_VERSION
    assert result["html"] == "player.html"
    assert result["entry"] == str(output / "player.html")
    assert result["data"]["format"] == PLAYER_FORMAT
    data = json.loads((output / "data.json").read_text())
    assert data == result["data"]
    assert data["title"] == title
    assert data["fps"] == "24"
    assert data["durationFrames"] == 12
    assert data["duration"] == 0.5
    assert data["width"] == 64
    assert data["height"] == 48
    assert data["preview"] == "preview.mp4"
    assert data["previewSha256"] == _sha(preview_video)
    assert (output / "preview.mp4").read_bytes() == preview_video.read_bytes()
    assert result["preview"]["sha256"] == data["previewSha256"]

    # Marker normalization, clamping, sorting and deterministic id de-duplication.
    markers = data["markers"]
    assert [marker["id"] for marker in markers] == ["m1", "m1_2", "m2", "late"]
    assert [marker["at"] for marker in markers] == [3, 4, 6, 12]
    assert all(marker["frame"] == marker["at"] for marker in markers)
    assert markers[2]["time"] == pytest.approx(0.25)
    assert markers[0]["kind"] == "event" and markers[0]["text"] == "Marker one"
    assert markers[2]["kind"] == "beat"
    assert markers[3]["frame"] == 12  # clamped to duration_frames

    captions = data["captions"]
    assert [caption["id"] for caption in captions] == ["c1", "c1_2"]
    assert [(item["startFrame"], item["endFrame"]) for item in captions] == [
        (1, 5),
        (6, 9),
    ]
    assert captions[0]["text"] == "First caption"
    assert captions[0]["speaker"] == "SPK"
    assert captions[1]["style"] == "Accent"
    assert captions[0]["start"] == pytest.approx(1 / 24)
    assert captions[0]["end"] == pytest.approx(5 / 24)

    styles = data["styles"]
    assert styles["Default"] == {
        "color": "#FFFFFF",
        "fontFamily": "Arial",
        "fontSize": "24.0px",
        "textShadow": "0 0 3px #000000",
    }
    assert styles["Accent"] == {
        "color": "#FFAA00",
        "fontFamily": "Georgia",
        "fontSize": "30.0px",
    }

    assert data["props"] == {
        "count": 2,
        "enabled": True,
        "intensity": 4,
        "title": "A & B",
        "mode": 1,
        "note": "hello",
    }
    controls = {item["id"]: item for item in data["controls"]}
    assert controls["intensity-ctl"]["min"] == 0
    assert controls["intensity-ctl"]["max"] == 10
    assert controls["intensity-ctl"]["step"] == 0.5
    assert controls["intensity-ctl"]["value"] == 4
    assert controls["enabled-ctl"]["value"] is True
    assert controls["mode-ctl"]["options"] == [
        {"label": "One", "value": 1},
        {"label": "Two", "value": "Two"},
    ]
    assert controls["mode-ctl"]["value"] == 1
    assert controls["note-ctl"]["value"] == "hello"
    assert controls["go"]["prop"] is None

    thumbnails = data["thumbnails"]
    assert len(thumbnails) == 4
    assert [item["frame"] for item in thumbnails] == [0, 4, 7, 11]
    assert data["poster"] == thumbnails[0]["src"]
    for item in thumbnails:
        thumb_path = output / item["src"]
        assert thumb_path.is_file()
        assert thumb_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert item["time"] == pytest.approx(item["frame"] / 24)
    assert result["preview"]["bytes"] == (output / "preview.mp4").stat().st_size

    # Generated files, manifest hashes and no external URLs.
    for name in (
        "player.html",
        "index.html",
        "player.js",
        "player.css",
        "data.json",
        "manifest.json",
        "preview.mp4",
    ):
        assert (output / name).is_file()
    assert (output / "player.html").read_bytes() == (output / "index.html").read_bytes()
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["format"] == MANIFEST_FORMAT
    assert manifest["version"] == PLAYER_VERSION
    assert set(manifest["files"]) == set(result["files"]) - {"manifest.json"}
    for relative, entry in manifest["files"].items():
        assert entry["sha256"] == _sha(output / relative)
        assert entry["bytes"] == (output / relative).stat().st_size
    assert "manifest.json" not in manifest["files"]

    html_text = (output / "player.html").read_text()
    assert "<title>Demo &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &quot;quoted&quot;</title>" in html_text
    assert "\\u003cscript\\u003e" in html_text
    assert '<script id="osc-player-data" type="application/json">' in html_text
    assert "https://" not in html_text and "http://" not in html_text
    player_js = (output / "player.js").read_text()
    player_css = (output / "player.css").read_text()
    assert "root.OpenScissorsPlayer = api" in player_js
    assert "OpenScissorsPlayer" in player_js
    assert "OpenScissorsPlayer.create" in html_text
    assert "function createStateMachine" in player_js
    assert "module.exports = api" in player_js
    assert "@media" in player_css
    assert "osc-captions" in player_css and "osc-controls" in player_css

    validation = validate_player(output)
    assert validation["ok"] is True
    assert validation["files"] == len(manifest["files"])
    assert validation["external_references"] == []
    assert validation["missing"] == []
    assert validation["mismatched"] == []
    assert validation["data"] == data


def test_player_build_is_deterministic_and_thumbnails_optional(preview_video, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    kwargs = {
        "preview": preview_video,
        "fps": 24,
        "duration_frames": 12,
        "width": 64,
        "height": 48,
        "title": "Same",
        "thumbnails": 3,
    }
    create_player(first, **kwargs)
    create_player(second, **kwargs)

    def snapshot(directory: Path) -> dict[str, str]:
        return {
            path.relative_to(directory).as_posix(): _sha(path)
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }

    assert snapshot(first) == snapshot(second)

    no_thumbs = tmp_path / "no-thumbs"
    result = create_player(
        no_thumbs,
        preview=preview_video,
        fps=24,
        duration_frames=12,
        width=64,
        height=48,
        thumbnails=False,
    )
    assert result["data"]["thumbnails"] == []
    assert result["data"]["poster"] is None
    assert not (no_thumbs / "thumbs").exists()
    assert validate_player(no_thumbs)["ok"] is True

    zero = tmp_path / "zero"
    create_player(
        zero,
        preview=preview_video,
        fps=24,
        duration_frames=12,
        width=64,
        height=48,
        thumbnails=0,
    )
    assert json.loads((zero / "data.json").read_text())["thumbnails"] == []

    # Default thumbnails=True requests 8, but only 12 source frames exist.
    default = tmp_path / "default-thumbs"
    create_player(
        default,
        preview=preview_video,
        fps=24,
        duration_frames=12,
        width=64,
        height=48,
    )
    default_data = json.loads((default / "data.json").read_text())
    assert len(default_data["thumbnails"]) == 8
    assert default_data["title"] == preview_video.stem


def test_project_mode_build_markers_cues_styles_and_preview_renderer(
    preview_video, tmp_path
):
    project = _project()
    output = tmp_path / "project-player"
    calls: list = []
    result = build_player(
        project,
        output,
        root=tmp_path,
        preview_renderer=_copier(preview_video, calls),
        thumbnails=2,
    )
    assert calls and calls[0]["sequence"] == "main"
    assert calls[0]["preview"] is True
    assert calls[0]["overwrite"] is True
    data = result["data"]
    assert data["title"] == "main"
    assert data["sequence"] == "main"
    assert data["fps"] == "24"
    assert data["durationFrames"] == 12
    assert [marker["id"] for marker in data["markers"]] == ["intro", "beat"]
    assert [marker["at"] for marker in data["markers"]] == [0, 5]
    assert data["markers"][1]["kind"] == "beat"
    assert [caption["id"] for caption in data["captions"]] == ["cue-a", "cue-b"]
    assert data["captions"][0]["text"] == "Hello & <world>"
    assert data["captions"][0]["startFrame"] == 2
    assert data["captions"][0]["endFrame"] == 6
    assert data["captions"][0]["speaker"] == "Narrator"
    assert data["captions"][0]["style"] == "Default"
    assert data["styles"]["Default"]["color"] == "#FFFFFF"
    assert data["styles"]["Default"]["fontFamily"] == "Arial"
    assert data["styles"]["Default"]["fontSize"] == "24.0px"
    assert data["styles"]["Default"]["textShadow"] == "0 0 3px #000000"
    assert data["styles"]["Accent"]["fontSize"] == "30.0px"
    assert validate_player(output)["ok"] is True

    # Custom override values win over project-derived defaults.
    custom = tmp_path / "custom"
    override = create_player(
        custom,
        project=project,
        root=tmp_path,
        preview_renderer=_copier(preview_video),
        title="Custom title",
        markers=[{"id": "only", "at": 1}],
        captions=[{"id": "only", "startFrame": 0, "endFrame": 2, "text": "Only"}],
        styles={},
        props={"x": 1},
        controls=[],
        thumbnails=0,
    )
    assert override["data"]["title"] == "Custom title"
    assert [marker["id"] for marker in override["data"]["markers"]] == ["only"]
    assert [caption["id"] for caption in override["data"]["captions"]] == ["only"]
    assert override["data"]["styles"] == {}
    assert override["data"]["props"] == {"x": 1}
    assert override["data"]["controls"] == []

    # A renderer that does not create the preview is rejected.
    broken = tmp_path / "broken"
    with pytest.raises(RuntimeError, match="no output"):
        create_player(
            broken,
            project=project,
            root=tmp_path,
            preview_renderer=lambda project, sequence, output, **kwargs: None,
        )
    assert not broken.exists()


def test_player_validation_errors(preview_video, tmp_path):
    with pytest.raises(ValueError, match="requires a project or a preview"):
        create_player(tmp_path / "none")
    with pytest.raises(ValueError, match="project must be"):
        create_player(tmp_path / "bad-project", project="nope")
    with pytest.raises(FileNotFoundError, match="Preview video not found"):
        create_player(
            tmp_path / "missing-preview",
            preview=tmp_path / "missing.mp4",
        )
    project = _project()
    with pytest.raises(ValueError, match="Explicit fps"):
        create_player(
            tmp_path / "bad-fps",
            project=project,
            preview=preview_video,
            fps=30,
        )
    with pytest.raises(ValueError, match="Explicit duration_frames"):
        create_player(
            tmp_path / "bad-duration",
            project=project,
            preview=preview_video,
            duration_frames=99,
        )
    with pytest.raises(ValueError, match="Explicit width"):
        create_player(
            tmp_path / "bad-width",
            project=project,
            preview=preview_video,
            width=99,
        )
    with pytest.raises(ValueError, match="Explicit height"):
        create_player(
            tmp_path / "bad-height",
            project=project,
            preview=preview_video,
            height=99,
        )
    with pytest.raises(ValueError, match="Unknown sequence"):
        create_player(
            tmp_path / "bad-seq",
            project=project,
            preview=preview_video,
            sequence="missing",
        )
    base = {
        "preview": preview_video,
        "fps": 24,
        "duration_frames": 12,
        "width": 64,
        "height": 48,
        "thumbnails": 0,
    }
    for thumbnails in (-1, 65, "four"):
        with pytest.raises(ValueError, match="thumbnails"):
            create_player(tmp_path / f"bad-thumb-{thumbnails}", **{**base, "thumbnails": thumbnails})
    with pytest.raises(ValueError, match="Caption"):
        create_player(
            tmp_path / "bad-caption",
            **base,
            captions=[{"id": "x", "startFrame": 0, "endFrame": 2, "text": ""}],
        )
    with pytest.raises(ValueError, match="Caption endFrame"):
        create_player(
            tmp_path / "bad-caption-range",
            **base,
            captions=[{"id": "x", "startFrame": 3, "endFrame": 3, "text": "x"}],
        )
    with pytest.raises(ValueError, match="Caption"):
        create_player(
            tmp_path / "bad-caption-missing",
            **base,
            captions=[{"id": "x", "text": "x"}],
        )
    with pytest.raises(ValueError, match="hex colour"):
        create_player(
            tmp_path / "bad-style-color",
            **base,
            styles={"Default": {"color": "red"}},
        )
    with pytest.raises(ValueError, match="font"):
        create_player(
            tmp_path / "bad-style-font",
            **base,
            styles={"Default": {"font": "bad;font"}},
        )
    with pytest.raises(ValueError, match="font size"):
        create_player(
            tmp_path / "bad-style-size",
            **base,
            styles={"Default": {"size": 0}},
        )
    with pytest.raises(ValueError, match="Unsupported control type"):
        create_player(
            tmp_path / "bad-control",
            **base,
            controls=[{"id": "x", "type": "slider"}],
        )
    with pytest.raises(ValueError, match="Each control"):
        create_player(tmp_path / "bad-control-shape", **base, controls=["x"])
    with pytest.raises(ValueError, match="Non-finite"):
        create_player(tmp_path / "bad-props", **base, props={"x": math.nan})
    with pytest.raises(ValueError, match="props must be"):
        create_player(tmp_path / "bad-props-list", **base, props=["x"])
    with pytest.raises(ValueError, match="Marker"):
        create_player(tmp_path / "bad-marker", **base, markers=[{"id": "x"}])
    with pytest.raises(ValueError, match="markers must be"):
        create_player(tmp_path / "bad-markers", **base, markers={"id": "x"})

    out = tmp_path / "existing"
    create_player(out, **base, title="one")
    with pytest.raises(FileExistsError):
        create_player(out, **base, title="two")
    replaced = create_player(out, **base, title="two", overwrite=True)
    assert replaced["data"]["title"] == "two"
    file_out = tmp_path / "file-out"
    file_out.write_text("x")
    with pytest.raises(FileExistsError):
        create_player(file_out, **base)


def test_validate_player_detects_tampering_and_external_refs(preview_video, tmp_path):
    output = tmp_path / "tamper"
    create_player(
        output,
        preview=preview_video,
        fps=24,
        duration_frames=12,
        width=64,
        height=48,
        thumbnails=1,
    )
    assert validate_player(output)["ok"] is True

    data_path = output / "data.json"
    original = data_path.read_bytes()
    data_path.write_bytes(original + b" ")
    report = validate_player(output)
    assert report["ok"] is False
    assert report["mismatched"] == ["data.json"]
    data_path.write_bytes(original)

    html_path = output / "player.html"
    html_original = html_path.read_bytes()
    html_path.write_text(
        html_path.read_text() + '<script src="https://cdn.example.net/lib.js"></script>'
    )
    report = validate_player(output)
    assert report["ok"] is False
    assert "https://cdn.example.net/lib.js" in report["external_references"]
    html_path.write_bytes(html_original)

    js_path = output / "player.js"
    js_original = js_path.read_bytes()
    js_path.write_text(js_path.read_text() + "\n// http://example.com/remote\n")
    assert validate_player(output)["external_references"] == ["http://example.com/remote"]
    js_path.write_bytes(js_original)

    manifest_path = output / "manifest.json"
    manifest_original = manifest_path.read_bytes()
    manifest = json.loads(manifest_original)
    manifest["files"]["data.json"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    assert validate_player(output)["mismatched"] == ["data.json"]
    manifest = json.loads(manifest_original)
    manifest["files"].pop("data.json")
    manifest_path.write_text(json.dumps(manifest))
    dropped_entry = validate_player(output)
    assert dropped_entry["unlisted"] == ["data.json"]
    assert dropped_entry["ok"] is False
    manifest_path.write_bytes(manifest_original)

    (output / "data.json").unlink()
    assert validate_player(output)["missing"] == ["data.json"]

    manifest = json.loads(manifest_original)
    manifest["files"] = {"../escape.txt": {"bytes": 1, "sha256": "0" * 64}}
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Unsafe path"):
        validate_player(output)

    manifest = json.loads(manifest_original)
    manifest["format"] = "wrong"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Unsupported player manifest"):
        validate_player(output)

    manifest_path.unlink()
    with pytest.raises(FileNotFoundError, match="player manifest"):
        validate_player(output)


@requires_node
def test_generated_js_passes_node_syntax_check_and_state_machine_script(
    preview_video, tmp_path
):
    output = tmp_path / "node-player"
    # Include rich markers/captions/props/controls in the persisted data.
    create_player(
        output,
        preview=preview_video,
        fps=Fraction(30000, 1001),
        duration_frames=30,
        width=64,
        height=48,
        title="Node state machine",
        markers=[
            {"id": "m0", "at": 0, "kind": "event", "text": "Start"},
            {"id": "m3a", "at": 3, "kind": "beat", "text": "One"},
            {"id": "m3b", "at": 3, "kind": "beat", "text": "Two"},
            {"id": "m10", "at": 10, "kind": "event", "text": "Ten"},
        ],
        captions=[
            {"id": "c1", "startFrame": 2, "endFrame": 6, "text": "Hi", "style": "Default"},
            {"id": "c2", "startFrame": 6, "endFrame": 9, "text": "Bye", "style": "Accent"},
        ],
        styles={
            "Default": {"color": "#ffffff", "font": "Arial", "size": 20},
        },
        props={"intensity": 4, "enabled": True, "mode": 1, "note": "hi"},
        controls=[
            {
                "id": "intensity",
                "type": "range",
                "prop": "intensity",
                "label": "Intensity",
                "min": 0,
                "max": 10,
                "step": 0.5,
                "value": 4,
            },
            {"id": "enabled", "type": "checkbox", "prop": "enabled", "value": True},
            {
                "id": "mode",
                "type": "select",
                "prop": "mode",
                "options": [
                    {"label": "One", "value": 1},
                    {"label": "Two", "value": 2},
                ],
                "value": 1,
            },
            {"id": "note", "type": "text", "prop": "note", "value": "hi"},
            {"id": "go", "type": "button", "label": "Go", "value": None},
        ],
        thumbnails=1,
    )
    player_js = output / "player.js"
    syntax = subprocess.run(
        ["node", "--check", str(player_js)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    script = r'''
"use strict";
const assert = require("assert");
const fs = require("fs");
const playerJs = process.argv[2];
const dataPath = process.argv[3];
const api = require(playerJs);
assert.strictEqual(typeof api.create, "function");
assert.strictEqual(typeof api.createStateMachine, "function");
assert.strictEqual(typeof api.normalizeData, "function");
assert.strictEqual(typeof api.parseRate, "function");

const data = JSON.parse(fs.readFileSync(dataPath, "utf8"));
const normalized = api.normalizeData(data);
assert.strictEqual(normalized.fps, "30000/1001");
assert.ok(Math.abs(normalized.fpsRate - 30000 / 1001) < 1e-9);
assert.strictEqual(normalized.durationFrames, 30);
assert.strictEqual(normalized.markers.length, 4);
assert.strictEqual(normalized.captions.length, 2);
assert.strictEqual(normalized.controls.length, 5);
assert.strictEqual(normalized.props.intensity, 4);
assert.ok(api.parseRate("30000/1001", 30) > 29.9);
assert.ok(api.parseRate("24", 30) === 24);
assert.strictEqual(api.parseRate("bogus", 25), 25);
assert.strictEqual(api.parseRate(-1, 25), 25);

// Normalization defaults and clamping on sparse/partial data.
const normalizedSparse = api.normalizeData({
  fps: "24",
  duration: 1,
  markers: [{id: "x", at: 999, text: "far"}, {id: "y", time: 0.25}],
  captions: [
    {id: "ok", start: 0.1, end: 0.2, text: "Ok"},
    {id: "bad", start: 0.4, end: 0.4, text: "Drop"},
    {id: "clamp", startFrame: 0, endFrame: 999, text: "Clamp"},
  ],
  controls: [{id: "c", type: "range", prop: "p", value: 50, min: 0, max: 10}],
  props: {p: 3},
  styles: {Bad: {color: "red", fontFamily: "Arial", fontSize: "12px"}},
  thumbnails: [{frame: 100, src: "thumb.png"}, {src: 5}],
});
assert.strictEqual(normalizedSparse.fpsRate, 24);
assert.strictEqual(normalizedSparse.durationFrames, 24);
assert.deepStrictEqual(normalizedSparse.markers.map(m => m.at), [6, 24]);
assert.deepStrictEqual(normalizedSparse.captions.map(c => c.id), ["clamp", "ok"]);
assert.strictEqual(normalizedSparse.captions[0].endFrame, 24);
assert.strictEqual(normalizedSparse.controls[0].value, 3);
assert.strictEqual(normalizedSparse.styles.Bad.color, undefined);
assert.strictEqual(normalizedSparse.styles.Bad.fontFamily, "Arial");
assert.strictEqual(normalizedSparse.thumbnails.length, 1);
assert.strictEqual(normalizedSparse.thumbnails[0].frame, 23);

// Emitter, events, independent instances and immutable snapshots.
const sm = api.createStateMachine(data);
const other = api.createStateMachine(data);
const events = [];
["play", "pause", "seek", "frame", "timeupdate", "marker", "loop", "ended", "prop", "props", "control", "controls", "captions", "error", "recover", "source", "reset", "destroy", "volume", "muted", "rate"].forEach(function (name) {
  sm.on(name, function (payload) { events.push([name, payload]); });
});
const sentinel = [];
const unsubscribe = sm.on("play", function () { sentinel.push(1); });
function clearEvents() { events.length = 0; }
function names() { return events.map(function (item) { return item[0]; }); }

let state = sm.getState();
assert.strictEqual(state.format, "openscissors.player/1");
assert.strictEqual(state.frame, 0);
assert.strictEqual(state.playing, false);
assert.strictEqual(state.durationFrames, 30);
assert.strictEqual(state.loop, false);
assert.strictEqual(state.captionsVisible, true);
assert.strictEqual(state.error, null);
assert.strictEqual(state.source, "preview.mp4");
assert.strictEqual(state.volume, 1);
assert.strictEqual(state.muted, false);
assert.strictEqual(state.playbackRate, 1);
assert.strictEqual(state.props.intensity, 4);
assert.strictEqual(state.marker.id, "m0");
assert.deepStrictEqual(sm.markersAt(3).map(function (m) { return m.id; }), ["m3a", "m3b"]);
assert.strictEqual(sm.markerAt(3).id, "m3a");
assert.strictEqual(sm.markerAt(4), null);
assert.strictEqual(sm.timeForFrame(3), 3 / (30000 / 1001));
assert.strictEqual(sm.frameForTime(3 / (30000 / 1001)), 3);

// Captions are half-open at the end frame.
assert.deepStrictEqual(sm.activeCaptions(1).map(function (c) { return c.id; }), []);
assert.deepStrictEqual(sm.activeCaptions(2).map(function (c) { return c.id; }), ["c1"]);
assert.deepStrictEqual(sm.activeCaptions(5).map(function (c) { return c.id; }), ["c1"]);
assert.deepStrictEqual(sm.activeCaptions(6).map(function (c) { return c.id; }), ["c2"]);
assert.deepStrictEqual(sm.activeCaptions(9).map(function (c) { return c.id; }), []);

// Seek, frame-step and marker/seek/frame events.
clearEvents();
assert.strictEqual(sm.seekFrame(3), 3);
assert.deepStrictEqual(names().slice(0, 3), ["seek", "frame", "timeupdate"]);
assert.strictEqual(events.filter(function (e) { return e[0] === "marker"; }).length, 2);
assert.strictEqual(sm.seekFrame(-5), 0);
assert.strictEqual(sm.seekFrame(999), 29);
assert.strictEqual(sm.seekTime(0.5), sm.frameForTime(0.5));
assert.strictEqual(sm.step(2), 17);
assert.strictEqual(sm.step(-2), 15);
assert.strictEqual(sm.frameStep(1), 16);
sm.seekFrame(10);
clearEvents();
sm.syncFrame(11);
assert.ok(!names().includes("seek"));
assert.ok(names().includes("frame"));
assert.ok(!names().includes("pause"));
sm.seekFrame(0);

// Playback, timing, playback rate and event emission.
clearEvents();
sm.play();
assert.strictEqual(sm.getState().playing, true);
assert.deepStrictEqual(names(), ["play"]);
assert.strictEqual(sentinel.length, 1);
unsubscribe();
sm.play();
assert.strictEqual(sentinel.length, 1);
assert.strictEqual(events.filter(function (e) { return e[0] === "play"; }).length, 1);
sm.setPlaybackRate(2);
assert.strictEqual(sm.getState().playbackRate, 2);
sm.seekFrame(0);
clearEvents();
sm.play();
sm.tick(0.1);
assert.strictEqual(sm.getState().frame, 5); // 0.1s * ~29.97 * 2
sm.pause();
assert.strictEqual(sm.getState().playing, false);
assert.ok(names().includes("pause"));
sm.pause();
assert.strictEqual(events.filter(function (e) { return e[0] === "pause"; }).length, 1);
assert.strictEqual(sm.toggle(), true);
assert.strictEqual(sm.getState().playing, true);
assert.strictEqual(sm.toggle(), false);
assert.strictEqual(sm.getState().playing, false);
sm.setPlaybackRate(1);
sm.tick(1);
assert.strictEqual(sm.getState().frame, 5);
assert.throws(function () { sm.setPlaybackRate(0); }, RangeError);
assert.strictEqual(sm.setPlaybackRate(1.5), 1.5);
sm.setPlaybackRate(1);

// End-of-timeline and loop range behavior.
sm.seekFrame(28);
clearEvents();
sm.play();
sm.tick(0.1); // 28 + 2.997 crosses the end; loop disabled -> ended
assert.strictEqual(sm.getState().ended, true);
assert.strictEqual(sm.getState().playing, false);
assert.strictEqual(sm.getState().frame, 29);
assert.ok(names().includes("ended"));
assert.strictEqual(events[events.length - 1][0], "pause");
assert.strictEqual(events[events.length - 1][1].ended, true);
clearEvents();
sm.play(); // ended -> restart from frame 0
assert.strictEqual(sm.getState().playing, true);
assert.strictEqual(sm.getState().frame, 0);
assert.strictEqual(sm.getState().ended, false);
assert.ok(names().includes("seek"));

clearEvents();
const loopState = sm.setLoop(true, {start: 10, end: 15});
assert.strictEqual(loopState.loop, true);
assert.deepStrictEqual(loopState.range, {start: 10, end: 15});
sm.seekFrame(14);
clearEvents();
sm.play();
sm.tick(0.04); // 14 + ~1.2 frames -> crosses end 15, wraps to start 10
state = sm.getState();
assert.strictEqual(state.playing, true);
assert.strictEqual(state.frame, 10);
const loopEvent = events.find(function (e) { return e[0] === "loop"; });
assert.ok(loopEvent);
assert.strictEqual(loopEvent[1].from, 14);
assert.strictEqual(loopEvent[1].to, 10);
assert.deepStrictEqual(loopEvent[1].range, {start: 10, end: 15});
sm.seekFrame(29);
sm.tick(0.2); // loop bounds clamp seeking to range? position recalculates from frame 29
sm.pause();
sm.setRange(2, 5);
assert.deepStrictEqual(sm.getState().loopRange, {start: 2, end: 5});
sm.clearRange();
assert.strictEqual(sm.getState().loopRange, null);
assert.throws(function () { sm.setRange(5, 2); }, RangeError);
sm.setLoop(false);
sm.clearRange();

// Props, controls and coercions.
clearEvents();
const propResult = sm.setProp("intensity", 7);
assert.strictEqual(propResult, 7);
assert.strictEqual(sm.controlById("intensity").value, 7);
assert.ok(names().includes("prop"));
assert.ok(names().includes("props"));
assert.ok(names().includes("control"));
sm.seekFrame(0);
clearEvents();
sm.updateProps({intensity: 2, newProp: {nested: true}});
assert.strictEqual(sm.getState().props.intensity, 2);
assert.deepStrictEqual(sm.getState().props.newProp, {nested: true});
assert.ok(names().includes("props"));
assert.ok(names().includes("control"));
assert.strictEqual(sm.controlById("intensity").value, 2);
assert.throws(function () { sm.updateProps(["bad"]); }, TypeError);
assert.throws(function () { sm.setControl("missing", 1); }, RangeError);
assert.strictEqual(sm.setControl("intensity", 99), 10);
assert.strictEqual(sm.getState().props.intensity, 10);
assert.strictEqual(sm.setControl("intensity", -5), 0);
assert.strictEqual(sm.setControl("enabled", 0), false);
assert.strictEqual(sm.setControl("mode", 2), 2);
assert.strictEqual(sm.setControl("mode", 99), 1);
assert.strictEqual(sm.setControl("note", 42), "42");
const updatedControls = sm.updateControls([
  {id: "fresh", type: "range", prop: "intensity", value: 1, min: 0, max: 5},
  {id: "check", type: "checkbox", value: true},
]);
assert.strictEqual(updatedControls.length, 2);
assert.strictEqual(updatedControls[0].value, 0); // existing prop wins over supplied control value
assert.throws(function () { sm.updateControls("bad"); }, TypeError);

const clonedState = sm.getState();
clonedState.props.intensity = 999;
clonedState.controls[0].value = 999;
assert.strictEqual(sm.getState().props.intensity, 0);
assert.strictEqual(sm.getState().controls[0].value, 0);
assert.notStrictEqual(sm.getState().props, clonedState.props);

// Captions visibility, volume, muted.
clearEvents();
assert.strictEqual(sm.setCaptionsVisible(false), false);
assert.strictEqual(sm.getState().captionsVisible, false);
assert.ok(names().includes("captions"));
assert.strictEqual(sm.setVolume(2), 1);
assert.strictEqual(sm.setVolume(-2), 0);
assert.strictEqual(sm.setVolume(0.5), 0.5);
assert.strictEqual(sm.setVolume("bogus"), 0.5);
assert.strictEqual(sm.setMuted(true), true);
assert.strictEqual(sm.getState().muted, true);
assert.ok(names().includes("volume"));
assert.ok(names().includes("muted"));

// Errors, recovery, source replacement, reset and destroy.
clearEvents();
sm.play();
const errorPayload = sm.fail({code: "decode", message: "bad data"});
assert.deepStrictEqual(errorPayload, {code: "decode", message: "bad data"});
assert.strictEqual(sm.getState().playing, false);
assert.strictEqual(sm.getState().error.code, "decode");
assert.ok(names().includes("error"));
assert.throws(function () { sm.play(); }, /recover/);
assert.strictEqual(sm.recover(), true);
assert.strictEqual(sm.getState().error, null);
assert.ok(names().includes("recover"));
sm.setSource("other.mp4", {poster: "poster.jpg"});
assert.strictEqual(sm.getState().source, "other.mp4");
assert.strictEqual(sm.getState().poster, "poster.jpg");
assert.ok(names().includes("source"));
sm.seekFrame(12);
sm.setProp("intensity", 3);
sm.reset();
assert.strictEqual(sm.getState().frame, 0);
assert.strictEqual(sm.getState().playing, false);
assert.strictEqual(sm.getState().error, null);
assert.strictEqual(sm.getState().props.intensity, 3); // reset keeps props
assert.ok(names().includes("reset"));

// Independence between instances.
assert.strictEqual(other.getState().props.intensity, 4);
assert.strictEqual(other.getState().frame, 0);
other.setProp("intensity", 6);
assert.strictEqual(other.getState().props.intensity, 6);
assert.strictEqual(sm.getState().props.intensity, 3);
other.seekFrame(8);
assert.strictEqual(other.getState().frame, 8);
assert.strictEqual(sm.getState().frame, 0);

clearEvents();
sm.destroy();
assert.strictEqual(sm.getState().destroyed, true);
assert.ok(names().includes("destroy"));
sm.play();
assert.strictEqual(sm.getState().playing, false);
sm.tick(1);
assert.strictEqual(sm.getState().frame, 0);
assert.strictEqual(other.getState().destroyed, false);

console.log(JSON.stringify({
  api: ["create", "createStateMachine", "normalizeData", "parseRate"],
  events: events.length,
  independent: true,
  durationFrames: normalized.durationFrames,
  fps: normalized.fps
}));
'''
    script_path = tmp_path / "state_machine_test.js"
    script_path.write_text(script)
    run = subprocess.run(
        ["node", str(script_path), str(player_js), str(output / "data.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    summary = json.loads(run.stdout.strip().splitlines()[-1])
    assert summary["api"] == ["create", "createStateMachine", "normalizeData", "parseRate"]
    assert summary["independent"] is True
    assert summary["durationFrames"] == 30
    assert summary["fps"] == "30000/1001"


def test_player_cli_helpers(preview_video, tmp_path):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    add_commands(commands)

    project = _project()

    class FakeStore:
        def __init__(self, p):
            self._project = p
            self.path = tmp_path / "project.osc.json"

        def load(self):
            return self._project

    store = FakeStore(project)
    output = tmp_path / "cli-player"
    args = parser.parse_args(
        [
            "player",
            "build",
            str(output),
            "--preview",
            str(preview_video),
            "--title",
            "CLI title",
            "--thumbnails",
            "0",
        ]
    )
    built = execute(store, args)
    assert built["data"]["title"] == "CLI title"
    assert built["data"]["sequence"] == "main"
    assert built["data"]["thumbnails"] == []
    verify_args = parser.parse_args(["player", "verify", str(output)])
    verified = execute(store, verify_args)
    assert verified["ok"] is True
    assert verified["data"]["title"] == "CLI title"
    with pytest.raises(FileExistsError):
        execute(store, parser.parse_args(["player", "build", str(output), "--preview", str(preview_video), "--thumbnails", "0"]))
    with pytest.raises(ValueError, match="Unknown player action"):
        execute(store, argparse.Namespace(player_action="unknown"))


def test_common_clamp_rejects_nan() -> None:
    from openscissors._common import clamp

    assert clamp(0.5, 0.0, 1.0) == 0.5
    assert clamp(-2.0, 0.0, 1.0) == 0.0
    assert clamp(5.0, 0.0, 1.0) == 1.0
    assert clamp(3, 0, 5) == 3
    with pytest.raises(ValueError, match="NaN"):
        clamp(float("nan"), 0.0, 1.0)
