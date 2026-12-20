"""Tests for portable handoff manifests, packages, preflight and relink."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from fractions import Fraction
from pathlib import Path

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

from openscissors import Asset, Clip, Project, Sequence, Track
from openscissors.captions import Cue, Style
from openscissors.delivery import extract_archive, json_text, sha256_bytes, sha256_file
from openscissors.edit import UpdateAsset
from openscissors.effects import Card, CardText, Grade, Picture
from openscissors.handoff import (
    AUDIT_FORMAT,
    HANDOFF_FORMAT,
    NOTICE_FORMAT,
    PREFLIGHT_FORMAT,
    REBUILD_FORMAT,
    VERIFY_FORMAT,
    _manifest_disclosures,
    create_handoff_manifest,
    create_handoff_package,
    edit_handoff_project,
    engine_info,
    exchange_loss_audit,
    preflight_handoff,
    relink_handoff,
    reseal_handoff,
    verify_handoff,
    write_handoff_manifest,
)
from openscissors.media import probe, render
from openscissors.model import FrameRange, Marker
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)


def _ffmpeg(*args) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)],
        check=True,
        capture_output=True,
    )


def _write_font(path: Path) -> None:
    """Create a tiny valid synthetic TrueType font with ASCII glyphs."""
    chars = [chr(code) for code in range(32, 127)]
    names = {char: ("space" if char == " " else f"uni{ord(char):04X}") for char in chars}
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef", *(names[char] for char in chars)])
    builder.setupCharacterMap({ord(char): names[char] for char in chars})
    glyphs = {".notdef": TTGlyphPen(None).glyph()}
    for char in chars:
        pen = TTGlyphPen(None)
        if char != " ":
            x0, y0, x1, y1 = 60, 0, 460, 700
            pen.moveTo((x0, y0))
            pen.lineTo((x1, y0))
            pen.lineTo((x1, y1))
            pen.lineTo((x0, y1))
            pen.closePath()
            pen.moveTo((x0 + 80, y0 + 80))
            pen.lineTo((x0 + 80, y1 - 80))
            pen.lineTo((x1 - 80, y1 - 80))
            pen.lineTo((x1 - 80, y0 + 80))
            pen.closePath()
        glyphs[names[char]] = pen.glyph()
    builder.setupGlyf(glyphs)
    metrics = {names[char]: (500, 60 if char != " " else 0) for char in chars}
    metrics[".notdef"] = (500, 0)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "OpenScissors Test", "styleName": "Regular"})
    builder.setupOS2(
        sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200
    )
    builder.setupPost()
    builder.save(str(path))


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("handoff-media")
    paths = {
        "film": base / "film.mkv",
        "chart24": base / "chart24.mkv",
        "ntsc": base / "ntsc.mkv",
        "frozen": base / "frozen.wav",
        "panel": base / "panel.png",
        "lut": base / "neutral.cube",
        "font": base / "OpenScissorsTest.ttf",
        "svg": base / "mark.svg",
    }
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=30:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:v", "ffv1", "-c:a", "pcm_s16le", "-shortest", paths["film"],
    )
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=24:duration=2",
        "-c:v", "ffv1", paths["chart24"],
    )
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=30000/1001:duration=2",
        "-c:v", "ffv1", paths["ntsc"],
    )
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=660:duration=2",
        "-c:a", "pcm_s16le", paths["frozen"],
    )
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (96, 64), (18, 42, 60))
    draw = ImageDraw.Draw(image)
    draw.rectangle((8, 8, 88, 56), outline=(240, 220, 160), width=3)
    draw.line((0, 64, 96, 0), fill=(120, 200, 180), width=2)
    image.save(paths["panel"])
    cube = ["LUT_3D_SIZE 2"]
    for red in (0.0, 1.0):
        for green in (0.0, 1.0):
            for blue in (0.0, 1.0):
                cube.append(f"{red:.6f} {green:.6f} {blue:.6f}")
    paths["lut"].write_text("\n".join(cube) + "\n", encoding="utf8")
    _write_font(paths["font"])
    paths["svg"].write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="96" height="64">'
        '<rect width="96" height="64" fill="#102030"/>'
        '<circle cx="48" cy="32" r="20" fill="#f0dcA0"/></svg>\n',
        encoding="utf8",
    )
    return paths


def _extra_deps() -> list[dict]:
    return [
        {
            "id": "bank:piano",
            "kind": "sound_bank",
            "label": "Original soft piano bank",
            "path": "banks/piano.sfz",
            "frozen_path": "audio/frozen.wav",
            "metadata": {"engine": "fluidsynth"},
            "license": {
                "id": "owned-bank",
                "name": "Owned studio bank",
                "text": "Original synthetic bank fixture.\nSecond line verbatim.",
                "redistributable": True,
            },
        },
        {
            "id": "frozen:score",
            "kind": "frozen_audio",
            "label": "Frozen score audio",
            "path": "audio/frozen.wav",
            "license": {
                "id": "owned-audio",
                "name": "Owned frozen audio",
                "text": "Synthetic frozen audio fixture.",
                "redistributable": True,
            },
        },
        {
            "id": "art:mark",
            "kind": "source_art",
            "label": "Original SVG mark",
            "path": "art/mark.svg",
            "license": {
                "id": "owned-art",
                "name": "Original vector mark",
                "text": "Original SVG mark authored for the handoff fixture.",
                "redistributable": True,
            },
        },
    ]


def _font_license() -> dict:
    return {
        "id": "test-font",
        "name": "OpenScissors test font",
        "text": "Synthetic test font generated by the suite.\nRedistribution permitted.",
        "redistributable": True,
    }


def _setup_root(
    tmp_path: Path,
    media: dict[str, Path],
    name: str = "work",
    *,
    create_store: bool = True,
):
    root = tmp_path / name
    for relative in ("media", "audio", "luts", "fonts", "banks", "art"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(media["film"], root / "media/film.mkv")
    shutil.copyfile(media["chart24"], root / "media/chart24.mkv")
    shutil.copyfile(media["ntsc"], root / "media/ntsc.mkv")
    shutil.copyfile(media["panel"], root / "media/panel.png")
    shutil.copyfile(media["frozen"], root / "audio/frozen.wav")
    shutil.copyfile(media["lut"], root / "luts/neutral.cube")
    shutil.copyfile(media["font"], root / "fonts/OpenScissorsTest.ttf")
    shutil.copyfile(media["svg"], root / "art/mark.svg")
    (root / "banks/piano.sfz").write_text(
        "<group>\n<region> sample=sample.wav\n", encoding="utf8"
    )
    (root / "banks/sample.wav").write_bytes(b"RIFF-fake-bank-sample")
    project = None
    if create_store:
        project = _main_project(root)
        Store(root / "project.osc.json").create(project)
    return root, project


def _short_project(root: Path) -> Project:
    project = _main_project(root)
    seq = project.sequence("main")
    tracks = []
    for track in seq.tracks:
        first = track.clips[0].model_copy(update={"span": FrameRange(start=0, end=4)})
        tracks.append(track.model_copy(update={"clips": (first,)}))
    seq = seq.model_copy(
        update={
            "tracks": tuple(tracks),
            "cues": (Cue(id="cue-1", span=FrameRange(start=0, end=4), text="Handoff"),),
        }
    )
    return project.model_copy(update={"sequences": (seq,)})


def _main_project(root: Path) -> Project:
    film = probe("film", root / "media/film.mkv").model_copy(
        update={"path": "media/film.mkv"}
    )
    panel = probe("panel", root / "media/panel.png").model_copy(
        update={"path": "media/panel.png"}
    )
    score = probe("score", root / "audio/frozen.wav").model_copy(
        update={"path": "audio/frozen.wav"}
    )
    title = Asset(
        id="title",
        kind="card",
        card=Card(
            box=(0.1, 0.25, 0.8, 0.5),
            lines=(
                CardText(
                    text="Closing credit — OpenScissors",
                    size=0.12,
                    font_file="fonts/OpenScissorsTest.ttf",
                    align="center",
                    color="#FFFFFF",
                ),
            ),
        ),
    )
    sequence = Sequence(
        id="main",
        fps=30,
        width=96,
        height=64,
        markers=(Marker(id="start", at=0, text="start"),),
        cues=(Cue(id="cue-1", span=FrameRange(start=0, end=12), text="Handoff"),),
        styles=(Style(name="Default", font_file="fonts/OpenScissorsTest.ttf"),),
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="film-clip",
                        asset="film",
                        span=FrameRange(start=0, end=48),
                        picture=Picture(grade=Grade(lut="luts/neutral.cube")),
                    ),
                    Clip(
                        id="panel-clip",
                        asset="panel",
                        span=FrameRange(start=48, end=54),
                    ),
                ),
            ),
            Track(
                id="V2",
                kind="video",
                clips=(
                    Clip(
                        id="credit-clip",
                        asset="title",
                        span=FrameRange(start=54, end=60),
                    ),
                ),
            ),
            Track(
                id="A1",
                kind="audio",
                clips=(
                    Clip(
                        id="score-clip",
                        asset="score",
                        span=FrameRange(start=0, end=60),
                    ),
                ),
            ),
        ),
    )
    return Project(assets=(film, panel, score, title), sequences=(sequence,))


def _fake_preview(project, sequence, output, *, root, window, preview=True):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = f"fake-preview:{sequence}:{window.start}:{window.end}".encode()
    output.write_bytes(payload)


def _all_policies() -> dict[str, str]:
    return {"bank:piano": "freeze", "frozen:score": "freeze"}


def _policy_map(font_license_ok=True) -> dict:
    return {"font:fonts/OpenScissorsTest.ttf": _font_license()}


# ---------------------------------------------------------------------------
# Manifest coverage, determinism and validation


def test_manifest_covers_dependencies_tools_effects_and_roundtrips(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = {"font:fonts/OpenScissorsTest.ttf": _font_license()}
    manifest = create_handoff_manifest(
        project,
        root,
        name="Handoff fixture",
        dependencies=deps,
        licenses=licenses,
        policies={"font": "reference", **_all_policies()},
    )
    repeat = create_handoff_manifest(
        project,
        root,
        name="Handoff fixture",
        dependencies=deps,
        licenses=licenses,
        policies={"font": "reference", **_all_policies()},
    )
    assert manifest == repeat
    assert json_text(manifest) == json_text(repeat)
    assert manifest["format"] == HANDOFF_FORMAT
    assert manifest["layout"] == "manifest"
    assert manifest["clock"]["fps"] == "30"
    assert manifest["clock"]["duration_frames"] == 60
    assert manifest["clock"]["width"] == 96
    assert manifest["clock"]["height"] == 64
    assert manifest["engine"]["openscissors"] == engine_info()["openscissors"]
    assert manifest["engine"]["project_schema"] == 1
    tools = {entry["name"]: entry for entry in manifest["tools"]}
    assert tools["ffmpeg"]["required"] and tools["ffmpeg"]["found"]
    assert tools["ffprobe"]["required"]
    assert "fluidsynth" in tools and tools["fluidsynth"]["required"] is False
    kinds = {dep["kind"] for dep in manifest["dependencies"]}
    for expected_kind in (
        "media",
        "source_art",
        "font",
        "lut",
        "embedded_asset",
        "sound_bank",
        "frozen_audio",
    ):
        assert expected_kind in kinds
    effects = manifest["effects"]
    assert "cards" in effects["used"]
    assert "captions" in effects["used"]
    assert "picture.lut" in effects["used"] or "grade.lut" in effects["used"]
    assert "built_in" in effects and effects["engine"] == "openscissors"
    by_id = {dep["id"]: dep for dep in manifest["dependencies"]}
    film = by_id["asset:film"]
    assert film["policy"] == "include"
    assert film["path"] == "media/film.mkv"
    assert film["outside_root"] is False
    assert film["sha256"] == sha256_file(root / "media/film.mkv")
    font = by_id["font:fonts/OpenScissorsTest.ttf"]
    assert font["policy"] == "reference"
    assert font["owners"] == ["asset:title:card_line:0", "sequence:main:style:Default"]
    assert len(font["owners"]) == 2
    bank = by_id["bank:piano"]
    assert bank["policy"] == "freeze"
    assert bank["frozen"] is True
    assert bank["sha256"] == sha256_file(root / "banks/piano.sfz")
    assert bank["frozen_sha256"] == sha256_file(root / "audio/frozen.wav")
    assert bank["license"]["id"] == "owned-bank"
    notices = {notice["id"]: notice for notice in manifest["licenses"]["notices"]}
    assert manifest["licenses"]["format"] == NOTICE_FORMAT
    assert notices["owned-bank"]["dependencies"] == ["bank:piano"]
    assert "Second line verbatim." in notices["owned-bank"]["text"]
    assert "test-font" in notices
    assert manifest["preview"]["permitted"] is False  # font is reference-only
    assert manifest["project"]["file"] is None

    output = tmp_path / "handoff.json"
    record = write_handoff_manifest(manifest, output)
    assert record["format"] == HANDOFF_FORMAT
    assert record["sha256"] == sha256_bytes(output.read_bytes())
    loaded = json.loads(output.read_text(encoding="utf8"))
    assert loaded == manifest
    text = output.read_text(encoding="utf8")
    assert str(root) not in text
    assert str(tmp_path) not in text
    assert text.index('"clock"') < text.index('"dependencies"')
    assert _manifest_disclosures(manifest) == []

    preflight = preflight_handoff(manifest, root=root, check_tools=False)
    assert preflight["format"] == PREFLIGHT_FORMAT
    assert preflight["offline"] is True
    assert preflight["ok"] is True, preflight["blockers"]
    assert preflight["dependencies"]
    statuses = {entry["id"]: entry["status"] for entry in preflight["dependencies"]}
    assert statuses["asset:film"] == "verified"
    assert statuses["bank:piano"] == "verified" or statuses["bank:piano"] == "online"


def test_manifest_rejects_non_finite_invalid_states_disclosure_and_overwrites(
    tmp_path, media
):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    manifest = create_handoff_manifest(
        project, root, dependencies=deps, policies=_all_policies()
    )
    out = tmp_path / "manifest.json"
    write_handoff_manifest(manifest, out)
    with pytest.raises(FileExistsError):
        write_handoff_manifest(manifest, out)
    write_handoff_manifest(manifest, out, overwrite=True)

    bad_nan = json.loads(json_text(manifest))
    bad_nan["engine"]["temperature"] = float("nan")
    with pytest.raises(ValueError):
        write_handoff_manifest(bad_nan, tmp_path / "nan.json")
    with pytest.raises(ValueError):
        preflight_handoff(bad_nan, root=root, check_tools=False)
    with pytest.raises(ValueError):
        preflight_handoff({"format": "wrong"}, root=root)
    (tmp_path / "nan.json").write_text(
        '{"format":"openscissors.handoff/1","value":NaN}\n', encoding="utf8"
    )
    with pytest.raises(ValueError):
        preflight_handoff(tmp_path / "nan.json", root=root)

    with pytest.raises(ValueError):
        create_handoff_manifest(
            project, root, policies={"asset:film": "copy"}
        )
    with pytest.raises(ValueError):
        create_handoff_manifest(project, root, policies={"nope:unknown": "include"})
    with pytest.raises(ValueError):
        create_handoff_manifest(
            project,
            root,
            policies={"bank:piano": "freeze"},
            dependencies=[_extra_deps()[0]],
            licenses={"missing:dep": "x"},
        )
    duplicate = [*deps, {**deps[0]}]
    with pytest.raises(ValueError):
        create_handoff_manifest(
            project, root, dependencies=duplicate, policies=_all_policies()
        )
    with pytest.raises(ValueError):
        create_handoff_manifest(
            project,
            root,
            dependencies=[
                {
                    "id": "bank:raw",
                    "kind": "sound_bank",
                    "path": "banks/piano.sfz",
                }
            ],
            policies={"bank:raw": "freeze"},
        )
    with pytest.raises(ValueError):
        create_handoff_manifest(
            project,
            root,
            dependencies=[
                {
                    "id": "bank:raw",
                    "kind": "sound_bank",
                    "path": "banks/piano.sfz",
                    "frozen_path": "audio/frozen.wav",
                }
            ],
            policies={"bank:raw": "freeze"},
            licenses={"bank:raw": {"id": "no", "name": "No", "text": "No", "redistributable": False}},
        )
    # Non-redistributable dependencies may be referenced; bundling requires an
    # explicit override and is recorded.
    non_redistributable = [
        {
            "id": "bank:restricted",
            "kind": "sound_bank",
            "path": "banks/piano.sfz",
            "license": {
                "id": "restricted",
                "name": "Restricted bank",
                "text": "No redistribution.",
                "redistributable": False,
            },
        }
    ]
    referenced = create_handoff_manifest(
        project,
        root,
        dependencies=non_redistributable,
        policies={"bank:restricted": "reference"},
    )
    dep = next(d for d in referenced["dependencies"] if d["id"] == "bank:restricted")
    assert dep["policy"] == "reference"
    overridden = create_handoff_manifest(
        project,
        root,
        dependencies=non_redistributable,
        policies={"bank:restricted": "include"},
        allow_non_redistributable=True,
    )
    dep = next(d for d in overridden["dependencies"] if d["id"] == "bank:restricted")
    assert dep["policy"] == "include"
    assert dep["redistribution_override"] is True
    assert any(w["code"] == "redistribution_override" for w in overridden["warnings"])

    with pytest.raises(ValueError):
        create_handoff_manifest(
            project,
            root,
            dependencies=[
                {
                    "id": "bad:meta",
                    "kind": "external",
                    "path": "art/mark.svg",
                    "metadata": {"source_path": "/etc/passwd"},
                }
            ],
        )
    # Absolute project media outside the root is redacted to a logical path.
    outside = tmp_path / "outside studio"
    outside.mkdir()
    shutil.copyfile(media["film"], outside / "film outside.mkv")
    outside_root = tmp_path / "outside-root"
    outside_root.mkdir()
    external_asset = probe("ext", outside / "film outside.mkv").model_copy(
        update={"path": str(outside / "film outside.mkv")}
    )
    seq = Sequence(id="main", fps=30, width=96, height=64)
    ext_project = Project(assets=(external_asset,), sequences=(seq,))
    redacted = create_handoff_manifest(ext_project, outside_root)
    dep = next(d for d in redacted["dependencies"] if d["id"] == "asset:ext")
    assert dep["path"].startswith("external/")
    assert dep["outside_root"] is True
    serialized = json_text(redacted)
    assert str(outside) not in serialized
    assert str(outside_root) not in serialized

    # Package overwrite and output==root guards.
    output = tmp_path / "pkg-guarded"
    create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        policies=_all_policies(),
        preview=False,
    )
    with pytest.raises(FileExistsError):
        create_handoff_package(
            project,
            root,
            output,
            dependencies=deps,
            policies=_all_policies(),
            preview=False,
        )
    create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        policies=_all_policies(),
        preview=False,
        overwrite=True,
    )
    with pytest.raises(ValueError):
        create_handoff_package(project, root, root, overwrite=True)


def test_package_output_refuses_project_root_and_ancestors(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, name="studio/project")
    project = Store(root / "project.osc.json").load()
    ancestor = root.parent
    sibling = ancestor / "sibling.txt"
    sibling.write_text("keep me", encoding="utf8")
    original_project = (root / "project.osc.json").read_bytes()
    original_media = (root / "media/film.mkv").read_bytes()
    with pytest.raises(ValueError, match="project root or any ancestor"):
        create_handoff_package(
            project,
            root,
            ancestor,
            dependencies=_extra_deps(),
            policies=_all_policies(),
            preview=False,
            overwrite=True,
        )
    assert (root / "project.osc.json").read_bytes() == original_project
    assert (root / "media/film.mkv").read_bytes() == original_media
    assert sibling.read_text(encoding="utf8") == "keep me"
    assert not (ancestor / "handoff.json").exists()
    with pytest.raises(ValueError, match="project root or any ancestor"):
        create_handoff_package(
            project,
            root,
            ancestor,
            archive="zip",
            overwrite=True,
            preview=False,
        )
    assert sibling.read_text(encoding="utf8") == "keep me"
    assert not (ancestor / "bundle.zip").exists()


# ---------------------------------------------------------------------------
# Policies, licenses and preview permissions


def test_policies_include_reference_freeze_and_license_notices(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = _policy_map()
    output = tmp_path / "bundle 交付"
    result = create_handoff_package(
        project,
        root,
        output,
        name="Policies",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=True,
        preview_window=FrameRange(start=0, end=4),
        preview_renderer=_fake_preview,
    )
    assert result["format"] == HANDOFF_FORMAT
    assert result["preview"]["permitted"] is True
    assert result["preview"]["file"] == "preview/preview.mp4"
    assert result["preview"]["frames"] == 4
    assert (output / "preview/preview.mp4").is_file()
    assert result["licenses"]["notices"]
    by_id = {dep["id"]: dep for dep in result["dependencies"]}
    assert by_id["asset:film"]["policy"] == "include"
    assert by_id["asset:film"]["bundle_path"].startswith("dependencies/sha256/")
    assert by_id["font:fonts/OpenScissorsTest.ttf"]["policy"] == "include"
    bank = by_id["bank:piano"]
    assert bank["policy"] == "freeze" and bank["frozen"] is True
    assert bank["bundle_path"].endswith(".wav")
    assert bank["frozen_sha256"] == sha256_file(root / "audio/frozen.wav")
    assert bank["sha256"] == sha256_file(root / "banks/piano.sfz")
    frozen = by_id["frozen:score"]
    assert frozen["frozen"] is True and frozen["frozen_sha256"] == frozen["sha256"]
    notice_text = (output / "NOTICE.txt").read_text(encoding="utf8")
    assert "Original synthetic bank fixture.\nSecond line verbatim." in notice_text
    assert "Synthetic test font generated by the suite.\nRedistribution permitted." in notice_text
    assert "Owned frozen audio" in notice_text
    manifest = result["manifest"]
    assert manifest["notice"]["sha256"] == sha256_file(output / "NOTICE.txt")
    verified = verify_handoff(output)
    assert verified["format"] == VERIFY_FORMAT
    assert verified["ok"] is True and verified["ready"] is True
    assert verified["blockers"] == []
    assert verified["notice"]["ok"] is True
    assert verified["recipe"]["ok"] is True
    assert verified["preview"]["ok"] is True
    preflight = preflight_handoff(output, check_tools=False)
    assert preflight["ok"] is True, preflight["blockers"]

    # Reference-only dependency blocks the redistributable preview.
    blocked_output = tmp_path / "blocked bundle"
    blocked = create_handoff_package(
        project,
        root,
        blocked_output,
        dependencies=deps,
        licenses=licenses,
        policies={**_all_policies(), "font": "reference"},
        preview=True,
        preview_window=FrameRange(start=0, end=4),
    )
    assert blocked["preview"]["permitted"] is False
    assert blocked["preview"]["file"] is None
    assert "reference-only" in blocked["preview"]["reason"]
    assert not (blocked_output / "preview").exists()

    # Non-redistributable include is refused unless explicitly overridden and
    # still blocks preview redistribution.
    restricted = [
        {
            "id": "bank:restricted",
            "kind": "sound_bank",
            "path": "banks/piano.sfz",
            "license": {
                "id": "restricted",
                "name": "Restricted bank",
                "text": "No redistribution.",
                "redistributable": False,
            },
        }
    ]
    with pytest.raises(ValueError):
        create_handoff_package(
            project, root, tmp_path / "restricted fail", dependencies=restricted
        )
    restricted_output = tmp_path / "restricted ok"
    restricted_result = create_handoff_package(
        project,
        root,
        restricted_output,
        dependencies=restricted,
        allow_non_redistributable=True,
        preview=True,
        preview_renderer=_fake_preview,
    )
    assert restricted_result["preview"]["permitted"] is False
    assert "not redistributable" in restricted_result["preview"]["reason"]
    assert verify_handoff(restricted_output)["ok"] is True
    assert any(
        notice["id"] == "restricted"
        for notice in restricted_result["licenses"]["notices"]
    )

    # freeze_provider can supply a playable frozen artifact without frozen_path.
    provider_deps = [
        {
            "id": "bank:provider",
            "kind": "sound_bank",
            "path": "banks/piano.sfz",
        }
    ]
    seen = {}

    def provider(dep, location):
        seen["id"] = dep["id"]
        seen["path"] = location
        return root / "audio/frozen.wav"

    provider_output = tmp_path / "provider bundle"
    provider_result = create_handoff_package(
        project,
        root,
        provider_output,
        dependencies=provider_deps,
        policies={"bank:provider": "freeze"},
        preview=False,
        freeze_provider=provider,
    )
    provider_dep = next(
        dep for dep in provider_result["dependencies"] if dep["id"] == "bank:provider"
    )
    assert seen["id"] == "bank:provider"
    assert provider_dep["frozen"] is True
    assert provider_dep["frozen_sha256"] == sha256_file(root / "audio/frozen.wav")
    assert provider_dep["sha256"] == sha256_file(root / "banks/piano.sfz")

    # License notices survive relink, edit and reseal; tampering is detected.
    notice_before = (output / "NOTICE.txt").read_bytes()
    edit = edit_handoff_project(output)
    assert edit["changed"] is False
    assert (output / "NOTICE.txt").read_bytes() == notice_before
    assert verify_handoff(output)["notice"]["ok"] is True
    tampered = tmp_path / "notice tampered"
    shutil.copytree(output, tampered)
    (tampered / "NOTICE.txt").write_text("lost notice\n", encoding="utf8")
    tamper_report = verify_handoff(tampered)
    assert tamper_report["ok"] is False
    assert any(
        blocker["code"] == "license_notice_invalid"
        for blocker in tamper_report["blockers"]
    )


# ---------------------------------------------------------------------------
# Packages, archives, unicode paths, determinism and rebuild recipe


def test_package_archive_unicode_determinism_and_rebuild_recipe(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = _policy_map()
    first = tmp_path / "输出 dir one"
    second = tmp_path / "输出 dir two"
    one = create_handoff_package(
        project,
        root,
        first,
        name="Deterministic",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
    )
    two = create_handoff_package(
        project,
        root,
        second,
        name="Deterministic",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
    )
    assert one["manifest"] == two["manifest"]
    assert one["manifest_sha256"] == two["manifest_sha256"]
    for entry in one["files"]:
        relative = entry["path"]
        assert (first / relative).read_bytes() == (second / relative).read_bytes()
    assert (first / "checksums.sha256").read_bytes() == (
        second / "checksums.sha256"
    ).read_bytes()
    assert json.loads((first / "handoff.json").read_text()) == json.loads(
        (second / "handoff.json").read_text()
    )
    for text_file in ("handoff.json", "project.osc.json", "NOTICE.txt", "selection.json"):
        assert str(root) not in (first / text_file).read_text(encoding="utf8")
        assert str(tmp_path) not in (first / text_file).read_text(encoding="utf8")

    recipe = json.loads((first / "rebuild.json").read_text(encoding="utf8"))
    assert recipe["format"] == REBUILD_FORMAT
    assert [step["id"] for step in recipe["steps"]] == ["preflight", "render"]
    assert recipe["steps"][0]["command"][-2:] == ["preflight", "."]
    assert recipe["outputs"][0]["path"] == "output.mp4"
    assert recipe["outputs"][0]["frames"] == 60
    assert recipe["outputs"][0]["fps"] == "30"
    script_path = first / "rebuild.sh"
    script = script_path.read_text(encoding="utf8")
    assert "openscissors.handoff preflight ." in script
    assert "render" in script and '"$OUTPUT"' in script
    if os.name == "posix":
        assert script_path.stat().st_mode & stat.S_IXUSR
    assert one["manifest"]["rebuild"]["recipe_sha256"] == sha256_file(
        first / "rebuild.json"
    )
    assert one["manifest"]["rebuild"]["script_sha256"] == sha256_file(script_path)

    archive_path = tmp_path / "bundle 交付.zip"
    archived = create_handoff_package(
        project,
        root,
        archive_path,
        name="Deterministic",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
    )
    assert archived["archive"]["format"] == "zip"
    assert archived["archive"]["sha256"] == sha256_file(archive_path)
    assert archived["manifest"] == one["manifest"]
    with zipfile.ZipFile(archive_path) as bundle:
        names = set(bundle.namelist())
        assert "handoff.json" in names
        assert "rebuild.sh" in names
        info = bundle.getinfo("rebuild.sh")
        assert (info.external_attr >> 16) & stat.S_IXUSR
        assert "dependencies/sha256" in "\n".join(names)
    zip_check = verify_handoff(archive_path)
    assert zip_check["ok"] is True and zip_check["ready"] is True
    zip_preflight = preflight_handoff(archive_path, check_tools=False)
    assert zip_preflight["ok"] is True, zip_preflight["blockers"]
    second_archive = tmp_path / "bundle 交付 second.zip"
    archived_again = create_handoff_package(
        project,
        root,
        second_archive,
        name="Deterministic",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
    )
    assert archived_again["archive"]["sha256"] == archived["archive"]["sha256"]

    destination = tmp_path / "extracted 交付 dir"
    extraction = extract_archive(archive_path, destination)
    assert extraction["count"] >= 6
    extracted_verify = verify_handoff(destination)
    assert extracted_verify["ok"] is True and extracted_verify["ready"] is True
    with pytest.raises(FileExistsError):
        create_handoff_package(
            project,
            root,
            archive_path,
            name="Deterministic",
            dependencies=deps,
            licenses=licenses,
            policies=_all_policies(),
            preview=False,
        )
    create_handoff_package(
        project,
        root,
        archive_path,
        name="Deterministic",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
        overwrite=True,
    )
    assert verify_handoff(archive_path)["ok"] is True


def test_rebuild_recipe_honors_selection(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, create_store=False)
    Store(root / "project.osc.json").create(_short_project(root))
    project = Store(root / "project.osc.json").load()
    selection = FrameRange(start=1, end=4)
    manifest = create_handoff_manifest(project, root, selection=selection)
    assert manifest["selection"] == selection.model_dump()
    assert manifest["rebuild"]["outputs"][0]["frames"] == selection.length == 3
    output = tmp_path / "selection bundle"
    result = create_handoff_package(
        project,
        root,
        output,
        selection=selection,
        preview=False,
    )
    recipe = json.loads((output / "rebuild.json").read_text(encoding="utf8"))
    assert recipe["selection"] == selection.model_dump()
    assert recipe["outputs"][0]["frames"] == selection.length == 3
    assert recipe["steps"][1]["command"][4] == "output.mp4"
    assert recipe["steps"][1]["command"][-2:] == ["1", "4"]
    assert result["manifest"]["selection"] == selection.model_dump()
    assert result["manifest"]["rebuild"]["outputs"][0]["frames"] == 3
    selection_payload = json.loads(
        (output / "selection.json").read_text(encoding="utf8")
    )
    assert selection_payload["window"] == selection.model_dump()
    assert verify_handoff(output)["ok"] is True
    assert preflight_handoff(output, check_tools=False)["ok"] is True


def test_package_verify_preflight_tamper_unexpected_and_disclosure(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = _policy_map()
    output = tmp_path / "bundle"
    create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=False,
    )
    assert verify_handoff(output)["ok"] is True
    assert preflight_handoff(output, check_tools=False)["ok"] is True

    # Tamper a bundled dependency.
    tampered = tmp_path / "tampered dependency"
    shutil.copytree(output, tampered)
    bundled = [
        path
        for path in (tampered / "dependencies/sha256").rglob("*")
        if path.is_file()
    ]
    assert bundled
    bundled[0].write_bytes(bundled[0].read_bytes() + b"tamper")
    report = verify_handoff(tampered)
    assert report["ok"] is False
    codes = {blocker["code"] for blocker in report["blockers"]}
    assert {"file_changed", "checksums_invalid", "dependency_changed"} <= codes
    preflight_bad = preflight_handoff(tampered, check_tools=False)
    assert preflight_bad["ok"] is False

    # Unlisted extra file.
    unexpected = tmp_path / "unexpected file"
    shutil.copytree(output, unexpected)
    (unexpected / "rogue.txt").write_text("rogue", encoding="utf8")
    report = verify_handoff(unexpected)
    assert report["ok"] is False
    assert any(blocker["code"] == "unexpected_file" for blocker in report["blockers"])
    assert (
        preflight_handoff(unexpected, check_tools=False)["ok"] is False
    )

    # Manifest disclosure of an absolute local path is reported as a blocker
    # and never crashes verification or preflight.
    disclosed = tmp_path / "disclosed path"
    shutil.copytree(output, disclosed)
    manifest_path = disclosed / "handoff.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    for dep in manifest["dependencies"]:
        if dep["id"] == "asset:film":
            dep["path"] = "/home/private/studio/media/film.mkv"
    manifest_path.write_text(json_text(manifest), encoding="utf8")
    verify_report = verify_handoff(disclosed)
    assert verify_report["ok"] is False
    assert any(
        blocker["code"] == "local_path_disclosure"
        for blocker in verify_report["blockers"]
    )
    preflight_report = preflight_handoff(disclosed, check_tools=False)
    assert preflight_report["ok"] is False
    assert any(
        blocker["code"] == "local_path_disclosure"
        for blocker in preflight_report["blockers"]
    )


def test_manifest_unsafe_dependency_paths_report_blockers(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, name="unsafe studio")
    project = Store(root / "project.osc.json").load()
    deps = [
        *_extra_deps(),
        {"id": "dir:art", "kind": "external", "path": "art"},
    ]
    output = tmp_path / "unsafe path package"
    create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        licenses=_policy_map(),
        policies=_all_policies(),
        preview=False,
    )
    manifest = json.loads((output / "handoff.json").read_text(encoding="utf8"))
    art_dep = next(dep for dep in manifest["dependencies"] if dep["id"] == "dir:art")
    assert art_dep["files"] and art_dep["bundle_path"].startswith("dependencies/trees/")

    def tampered_copy(name, mutate):
        copy = tmp_path / name
        shutil.copytree(output, copy)
        manifest_path = copy / "handoff.json"
        data = json.loads(manifest_path.read_text(encoding="utf8"))
        mutate(next(dep for dep in data["dependencies"] if dep["id"] == "dir:art"))
        manifest_path.write_text(json_text(data), encoding="utf8")
        return copy

    absolute = tampered_copy(
        "absolute nested file",
        lambda dep: dep["files"][0].__setitem__("path", "/outside/private.txt"),
    )
    verify_report = verify_handoff(absolute)
    assert verify_report["ok"] is False
    assert any(
        blocker["code"] == "local_path_disclosure"
        and "files[0].path" in blocker["field"]
        for blocker in verify_report["blockers"]
    )
    assert any(
        entry["id"] == "dir:art" and entry["status"] != "verified"
        for entry in verify_report["dependencies"]
    )
    preflight_report = preflight_handoff(absolute, check_tools=False)
    assert preflight_report["ok"] is False
    assert any(
        blocker["code"] == "local_path_disclosure"
        and "files[0].path" in blocker["field"]
        for blocker in preflight_report["blockers"]
    )
    assert any(
        entry["id"] == "dir:art" and entry["status"] != "verified"
        for entry in preflight_report["dependencies"]
    )

    traversal = tampered_copy(
        "traversal nested file",
        lambda dep: dep["files"][0].__setitem__("path", "../escape.txt"),
    )
    with pytest.raises(ValueError, match="Unsafe bundle path"):
        verify_handoff(traversal)
    with pytest.raises(ValueError, match="Unsafe bundle path"):
        preflight_handoff(traversal, check_tools=False)

    unsafe_bundle = tampered_copy(
        "unsafe directory bundle",
        lambda dep: dep.__setitem__("bundle_path", "/outside/bundle/tree"),
    )
    verify_report = verify_handoff(unsafe_bundle)
    assert verify_report["ok"] is False
    assert any(
        blocker["code"] == "unsafe_dependency_path"
        and blocker.get("dependency") == "dir:art"
        for blocker in verify_report["blockers"]
    )
    preflight_report = preflight_handoff(unsafe_bundle, check_tools=False)
    assert preflight_report["ok"] is False
    assert any(
        blocker["code"] == "unsafe_dependency_path"
        and blocker.get("dependency") == "dir:art"
        for blocker in preflight_report["blockers"]
    )


def test_rebuild_script_executes_from_package_and_protects_output(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, create_store=False)
    # Short 4-frame sequence keeps the integration render fast.
    Store(root / "project.osc.json").create(_short_project(root))
    updated = Store(root / "project.osc.json").load()
    assert updated.sequence("main").duration_frames == 4
    output = tmp_path / "rebuild bundle 交付"
    create_handoff_package(
        updated, root, output, preview=False
    )
    cli = Path(sys.executable).with_name("openscissors")
    if not cli.exists():
        cli = tmp_path / "openscissors-cli"
        cli.write_text(
            f"#!{sys.executable}\nfrom openscissors.cli import main\nraise SystemExit(main())\n",
            encoding="utf8",
        )
        cli.chmod(0o755)
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "OPENSCISSORS": str(cli),
    }
    rendered = tmp_path / "rebuilt output.mp4"
    first = subprocess.run(
        ["sh", "rebuild.sh", str(rendered)],
        cwd=output,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert rendered.is_file() and rendered.stat().st_size > 0
    info = probe("rebuilt", rendered)
    assert info.info.width == 96 and info.info.height == 64
    second = subprocess.run(
        ["sh", "rebuild.sh", str(rendered)],
        cwd=output,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert second.returncode != 0
    assert verify_handoff(output)["ok"] is True


# ---------------------------------------------------------------------------
# Relinking: reference search, copy, replace and manifest-only preflight


def test_relink_reference_search_copy_replace_and_manifest_only(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = _policy_map()
    reference_policies = {"asset:film": "reference", "font": "reference", **_all_policies()}
    output = tmp_path / "reference bundle"
    result = create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        licenses=licenses,
        policies=reference_policies,
        preview=False,
    )
    by_id = {dep["id"]: dep for dep in result["dependencies"]}
    assert by_id["asset:film"]["policy"] == "reference"
    assert by_id["asset:film"]["bundle_path"] is None
    assert by_id["font:fonts/OpenScissorsTest.ttf"]["policy"] == "reference"
    verified = verify_handoff(output)
    assert verified["ok"] is True and verified["ready"] is False
    preflight = preflight_handoff(output, check_tools=False)
    assert preflight["ok"] is False
    missing = {
        blocker["dependency"]
        for blocker in preflight["blockers"]
        if blocker["code"] == "dependency_missing"
    }
    assert {"asset:film", "font:fonts/OpenScissorsTest.ttf"} <= missing

    # Move the original film (renamed) and font to a relocated library.
    library = tmp_path / "relocated library"
    library.mkdir()
    moved_film = library / "film renamed.mkv"
    shutil.move(str(root / "media/film.mkv"), str(moved_film))
    moved_font = library / "OpenScissorsTest.ttf"
    shutil.move(str(root / "fonts/OpenScissorsTest.ttf"), str(moved_font))

    dry = relink_handoff(output, search_roots=[library], write=False)
    assert dry["ok"] is True
    assert dry["written"] is False
    statuses = {entry["id"]: entry["status"] for entry in dry["dependencies"]}
    assert statuses["asset:film"] == "relinked"
    assert statuses["font:fonts/OpenScissorsTest.ttf"] == "relinked"
    assert preflight_handoff(output, check_tools=False)["ok"] is False

    relinked = relink_handoff(output, search_roots=[library], require_online=True)
    assert relinked["ok"] is True and relinked["written"] is True
    assert relinked["relinked"]
    manifest_text = (output / "handoff.json").read_text(encoding="utf8")
    assert str(library) not in manifest_text
    assert str(tmp_path) not in manifest_text
    manifest = json.loads(manifest_text)
    assert _manifest_disclosures(manifest) == []
    project_after = Store(output / "project.osc.json").load()
    assert project_after.asset("film").path == str(moved_film.resolve())
    assert project_after.sequence("main").styles[0].font_file == str(
        moved_font.resolve()
    )
    assert verify_handoff(output)["ok"] is True
    assert verify_handoff(output)["ready"] is True
    after_preflight = preflight_handoff(output, check_tools=False)
    assert after_preflight["ok"] is True, after_preflight["blockers"]
    rendered = output / "relinked preview.mp4"
    render(
        project_after,
        "main",
        rendered,
        root=output,
        window=FrameRange(start=0, end=4),
        preview=True,
    )
    assert rendered.is_file() and rendered.stat().st_size > 0

    # Copy relink turns reference dependencies into content-addressed bundled
    # bytes, so the bundle is self-contained without the external library.
    copy_output = tmp_path / "copy bundle"
    create_handoff_package(
        project,
        root,
        copy_output,
        dependencies=deps,
        licenses=licenses,
        policies=reference_policies,
        preview=False,
        allow_missing=False,
    )
    copy_result = relink_handoff(
        copy_output,
        resolve={
            "asset:film": str(moved_film),
            "font:fonts/OpenScissorsTest.ttf": str(moved_font),
        },
        copy=True,
        require_online=True,
    )
    assert copy_result["ok"] is True
    assert len(copy_result["copied"]) == 2
    copy_manifest = json.loads((copy_output / "handoff.json").read_text(encoding="utf8"))
    copy_deps = {dep["id"]: dep for dep in copy_manifest["dependencies"]}
    assert copy_deps["asset:film"]["policy"] == "include"
    assert copy_deps["asset:film"]["bundle_path"].startswith("dependencies/sha256/")
    assert copy_deps["font:fonts/OpenScissorsTest.ttf"]["policy"] == "include"
    copy_project = Store(copy_output / "project.osc.json").load()
    assert copy_project.asset("film").path.startswith("dependencies/sha256/")
    assert copy_project.sequence("main").styles[0].font_file.startswith(
        "dependencies/sha256/"
    )
    copy_preflight = preflight_handoff(copy_output, check_tools=False)
    assert copy_preflight["ok"] is True, copy_preflight["blockers"]
    copy_verify = verify_handoff(copy_output)
    assert copy_verify["ok"] is True and copy_verify["ready"] is True
    assert str(moved_film) not in (copy_output / "handoff.json").read_text(
        encoding="utf8"
    )

    # `--replace` accepts changed content only when requested explicitly.
    changed = library / "film changed.mkv"
    changed.write_bytes(moved_film.read_bytes() + b"changed-tail")
    replace_root, _ = _setup_root(tmp_path, media, name="replace studio")
    replace_output = tmp_path / "replace bundle"
    create_handoff_package(
        Store(replace_root / "project.osc.json").load(),
        replace_root,
        replace_output,
        dependencies=deps,
        licenses=licenses,
        policies=reference_policies,
        preview=False,
    )
    changed_digest = sha256_file(changed)
    replace_resolve = {
        "asset:film": str(changed),
        "font:fonts/OpenScissorsTest.ttf": str(
            replace_root / "fonts/OpenScissorsTest.ttf"
        ),
    }
    rejected = relink_handoff(
        replace_output, resolve=replace_resolve, write=False
    )
    assert rejected["ok"] is False
    film_report = next(
        entry for entry in rejected["dependencies"] if entry["id"] == "asset:film"
    )
    assert film_report["status"] == "changed"
    assert film_report["reason"] == "checksum_mismatch"
    replaced = relink_handoff(
        replace_output, resolve=replace_resolve, replace=True
    )
    assert replaced["ok"] is True
    assert replaced["replaced"] and replaced["replaced"][0]["new_sha256"] == changed_digest
    replace_manifest = json.loads(
        (replace_output / "handoff.json").read_text(encoding="utf8")
    )
    film_dep = next(
        dep for dep in replace_manifest["dependencies"] if dep["id"] == "asset:film"
    )
    assert film_dep["sha256"] == changed_digest
    replace_project = Store(replace_output / "project.osc.json").load()
    assert replace_project.asset("film").info.fingerprint == changed_digest
    assert preflight_handoff(replace_output, check_tools=False)["ok"] is True

    # Manifest-only layout resolves moved files via search roots or explicit
    # mapping without embedding local absolute paths.
    mroot, _ = _setup_root(tmp_path, media, name="manifest studio")
    manifest_project = Store(mroot / "project.osc.json").load()
    manifest = create_handoff_manifest(
        manifest_project,
        mroot,
        dependencies=deps,
        licenses=licenses,
        policies=reference_policies,
    )
    manifest_path = mroot / "handoff.json"
    write_handoff_manifest(manifest, manifest_path)
    assert preflight_handoff(manifest_path, check_tools=False)["ok"] is True
    m_library = tmp_path / "manifest library"
    m_library.mkdir()
    shutil.move(str(mroot / "media/film.mkv"), str(m_library / "moved film.mkv"))
    shutil.move(str(mroot / "fonts/OpenScissorsTest.ttf"), str(m_library / "OpenScissorsTest.ttf"))
    missing_manifest = preflight_handoff(manifest_path, check_tools=False)
    assert missing_manifest["ok"] is False
    found_manifest = preflight_handoff(
        manifest_path, search_roots=[m_library], check_tools=False
    )
    assert found_manifest["ok"] is True, found_manifest["blockers"]
    statuses = {entry["id"]: entry["status"] for entry in found_manifest["dependencies"]}
    assert statuses["asset:film"] == "verified"
    resolved_manifest = preflight_handoff(
        manifest_path,
        resolve={
            "asset:film": str(m_library / "moved film.mkv"),
            "font:fonts/OpenScissorsTest.ttf": str(
                m_library / "OpenScissorsTest.ttf"
            ),
        },
        check_tools=False,
    )
    assert resolved_manifest["ok"] is True


def test_relink_replace_bundled_include_and_frozen_dependencies(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, name="bundled replace studio")
    project = Store(root / "project.osc.json").load()
    deps = [
        *_extra_deps(),
        {"id": "dir:art", "kind": "external", "path": "art"},
    ]
    output = tmp_path / "bundled replace bundle"
    result = create_handoff_package(
        project,
        root,
        output,
        dependencies=deps,
        licenses=_policy_map(),
        policies=_all_policies(),
        preview=False,
    )
    before = {dep["id"]: dep for dep in result["dependencies"]}
    film = before["asset:film"]
    frozen = before["frozen:score"]
    art = before["dir:art"]
    old_film_bundle = output / film["bundle_path"]
    old_frozen_bundle = output / frozen["bundle_path"]
    old_art_bundle = output / art["bundle_path"]
    assert old_film_bundle.is_file()
    assert old_frozen_bundle.is_file()
    assert old_art_bundle.is_dir()
    changed_film = tmp_path / "changed film.mkv"
    changed_film.write_bytes(old_film_bundle.read_bytes() + b"changed-film")
    changed_frozen = tmp_path / "changed frozen.wav"
    changed_frozen.write_bytes(old_frozen_bundle.read_bytes() + b"changed-frozen")
    changed_art = tmp_path / "changed art"
    shutil.copytree(root / "art", changed_art)
    (changed_art / "mark.svg").write_text(
        (root / "art/mark.svg").read_text(encoding="utf8") + "<!-- changed -->\n",
        encoding="utf8",
    )
    film_digest = sha256_file(changed_film)
    frozen_digest = sha256_file(changed_frozen)
    relinked = relink_handoff(
        output,
        resolve={
            "asset:film": str(changed_film),
            "frozen:score": str(changed_frozen),
            "dir:art": str(changed_art),
        },
        replace=True,
        require_online=True,
    )
    assert relinked["ok"] is True and relinked["written"] is True
    reports = {entry["id"]: entry for entry in relinked["dependencies"]}
    assert reports["asset:film"]["status"] == "replaced"
    assert reports["frozen:score"]["status"] == "replaced"
    assert reports["dir:art"]["status"] == "replaced"
    assert {entry["id"] for entry in relinked["replaced"]} >= {
        "asset:film",
        "frozen:score",
        "dir:art",
    }
    manifest = json.loads((output / "handoff.json").read_text(encoding="utf8"))
    after = {dep["id"]: dep for dep in manifest["dependencies"]}
    assert after["asset:film"]["sha256"] == film_digest
    assert after["asset:film"]["bundle_path"] != film["bundle_path"]
    assert (output / after["asset:film"]["bundle_path"]).read_bytes() == (
        changed_film.read_bytes()
    )
    assert after["frozen:score"]["frozen_sha256"] == frozen_digest
    assert after["frozen:score"]["sha256"] == frozen["sha256"]
    assert after["frozen:score"]["bundle_path"] != frozen["bundle_path"]
    assert (output / after["frozen:score"]["bundle_path"]).read_bytes() == (
        changed_frozen.read_bytes()
    )
    assert after["dir:art"]["bundle_path"] != art["bundle_path"]
    new_art_tree = output / after["dir:art"]["bundle_path"]
    assert (new_art_tree / "mark.svg").read_text(encoding="utf8") == (
        changed_art / "mark.svg"
    ).read_text(encoding="utf8")
    assert not old_film_bundle.exists()
    assert not old_art_bundle.exists()
    assert old_frozen_bundle.exists()
    project_after = Store(output / "project.osc.json").load()
    assert project_after.asset("film").path == after["asset:film"]["bundle_path"]
    assert project_after.asset("film").info.fingerprint == film_digest
    verified = verify_handoff(output)
    assert verified["ok"] is True, verified["blockers"]
    assert verified["ready"] is True, verified["blockers"]
    preflight = preflight_handoff(output, check_tools=False)
    assert preflight["ok"] is True, preflight["blockers"]


# ---------------------------------------------------------------------------
# Full machine-move flow: remove font and bank, relink film, revise and render


def test_machine_move_remove_font_and_bank_relink_film_revise_credit_and_render(
    tmp_path, media
):
    root, _ = _setup_root(tmp_path, media, name="studio source 演示")
    project = Store(root / "project.osc.json").load()
    deps = _extra_deps()
    licenses = _policy_map()
    flow_policies = {
        "asset:film": "reference",
        "font": "reference",
        "bank:piano": "freeze",
        "frozen:score": "freeze",
    }
    review_output = tmp_path / "studio export" / "review handoff 交付"
    review = create_handoff_package(
        project,
        root,
        review_output,
        name="Waterline handoff fixture",
        dependencies=deps,
        licenses=licenses,
        policies=flow_policies,
        preview=True,
        preview_window=FrameRange(start=54, end=60),
    )
    assert review["preview"]["permitted"] is False
    assert review["preview"]["file"] is None
    assert "reference-only" in review["preview"]["reason"]
    review_manifest = review["manifest"]
    assert verify_handoff(review_output)["ok"] is True

    # A distributable package with the same project but all dependencies
    # included/frozen produces the small permitted preview.
    distribution_output = tmp_path / "studio export" / "distribution 交付"
    distribution = create_handoff_package(
        project,
        root,
        distribution_output,
        name="Waterline distribution fixture",
        dependencies=deps,
        licenses=licenses,
        policies=_all_policies(),
        preview=True,
        preview_window=FrameRange(start=54, end=60),
        preview_renderer=_fake_preview,
    )
    assert distribution["preview"]["permitted"] is True
    assert distribution["preview"]["file"] == "preview/preview.mp4"
    assert distribution["preview"]["frames"] == 6
    assert (distribution_output / "preview/preview.mp4").is_file()
    assert verify_handoff(distribution_output)["ok"] is True
    assert verify_handoff(distribution_output)["ready"] is True
    assert preflight_handoff(distribution_output, check_tools=False)["ok"] is True

    # Simulate a second machine: copy the package into a path with spaces and
    # Unicode, relocate the original film and font into libraries, and remove
    # the studio source folder including the original sound bank.
    machine = tmp_path / "machine two"
    moved_package = machine / "delivered copy 交付"
    moved_package.parent.mkdir(parents=True)
    shutil.copytree(review_output, moved_package)
    film_library = machine / "film library"
    font_library = machine / "font library"
    film_library.mkdir()
    font_library.mkdir()
    moved_film = film_library / "original film renamed.mkv"
    moved_font = font_library / "OpenScissorsTest.ttf"
    shutil.move(str(root / "media/film.mkv"), str(moved_film))
    shutil.move(str(root / "fonts/OpenScissorsTest.ttf"), str(moved_font))
    shutil.rmtree(root)

    moved_preflight = preflight_handoff(moved_package, check_tools=False)
    assert moved_preflight["ok"] is False
    blocker_codes = {(b["code"], b.get("dependency")) for b in moved_preflight["blockers"]}
    assert ("dependency_missing", "asset:film") in blocker_codes
    assert ("dependency_missing", "font:fonts/OpenScissorsTest.ttf") in blocker_codes
    moved_verify = verify_handoff(moved_package)
    assert moved_verify["ok"] is True and moved_verify["ready"] is False
    frozen_status = {
        entry["id"]: entry for entry in moved_preflight["dependencies"]
    }
    assert frozen_status["bank:piano"]["status"] == "verified"
    assert frozen_status["frozen:score"]["status"] == "verified"
    notice_before = (moved_package / "NOTICE.txt").read_bytes()

    relinked = relink_handoff(
        moved_package,
        search_roots=[film_library, font_library],
        require_online=True,
    )
    assert relinked["ok"] is True
    statuses = {entry["id"]: entry["status"] for entry in relinked["dependencies"]}
    assert statuses["asset:film"] == "relinked"
    assert statuses["font:fonts/OpenScissorsTest.ttf"] == "relinked"
    assert statuses["bank:piano"] == "verified"
    assert statuses["frozen:score"] == "verified"
    assert str(film_library) not in (moved_package / "handoff.json").read_text(
        encoding="utf8"
    )
    relinked_preflight = preflight_handoff(moved_package, check_tools=False)
    assert relinked_preflight["ok"] is True, relinked_preflight["blockers"]
    relinked_verify = verify_handoff(moved_package)
    assert relinked_verify["ok"] is True and relinked_verify["ready"] is True
    assert (moved_package / "NOTICE.txt").read_bytes() == notice_before

    # Render the closing credit before revision, revise it with an ordinary
    # Store edit on the moved copy, reseal, and render again.
    before_output = machine / "before revision.mp4"
    project_before = Store(moved_package / "project.osc.json").load()
    assert project_before.asset("score").path.startswith("dependencies/sha256/")
    render(
        project_before,
        "main",
        before_output,
        root=moved_package,
        window=FrameRange(start=54, end=60),
        preview=True,
    )
    before_sha = sha256_file(before_output)

    store = Store(moved_package / "project.osc.json")
    document = store.load()
    original_card = document.asset("title")
    revised_line = original_card.card.lines[0].model_copy(
        update={"text": "Closing credit — Revised 2026"}
    )
    revised_asset = original_card.model_copy(
        update={"card": original_card.card.model_copy(update={"lines": (revised_line,)})}
    )
    revised_project = store.commit(
        UpdateAsset(asset=revised_asset), expected=document.revision
    )
    assert revised_project.revision == document.revision + 1
    assert "Revised 2026" in revised_project.asset("title").card.lines[0].text
    seal = reseal_handoff(moved_package)
    assert seal["sealed"] is True and seal["revision"] == revised_project.revision
    assert (moved_package / "NOTICE.txt").read_bytes() == notice_before
    resealed_manifest = json.loads(
        (moved_package / "handoff.json").read_text(encoding="utf8")
    )
    assert resealed_manifest["revision"] == revised_project.revision
    assert resealed_manifest["project"]["revision"] == revised_project.revision
    assert verify_handoff(moved_package)["ok"] is True
    assert preflight_handoff(moved_package, check_tools=False)["ok"] is True

    after_output = machine / "after revision.mp4"
    final_output = machine / "final film.mp4"
    project_after = Store(moved_package / "project.osc.json").load()
    render(
        project_after,
        "main",
        after_output,
        root=moved_package,
        window=FrameRange(start=54, end=60),
        preview=True,
    )
    render(project_after, "main", final_output, root=moved_package)
    after_sha = sha256_file(after_output)
    assert after_sha != before_sha
    final_info = probe("final", final_output)
    assert final_info.info.width == 96 and final_info.info.height == 64
    assert "video" in final_info.streams and "audio" in final_info.streams
    assert final_info.duration is not None
    assert abs(float(final_info.duration) - 2.0) < 0.1
    # Rendering inside the package creates local frame cache entries under
    # .osc/frames, which are runtime artifacts rather than bundle files.
    final_verify = verify_handoff(moved_package, check_unlisted=False)
    assert final_verify["ok"] is True, final_verify["blockers"]
    final_preflight = preflight_handoff(
        moved_package, check_tools=False, check_unlisted=False
    )
    assert final_preflight["ok"] is True, final_preflight["blockers"]
    assert review_manifest["notice"]["file"] == "NOTICE.txt"


# ---------------------------------------------------------------------------
# Mixed-rate long timeline and vertical export


def test_mixed_rate_long_timeline_and_vertical_export(tmp_path, media):
    root, _ = _setup_root(tmp_path, media, create_store=False)
    project = _main_project(root)
    film = project.asset("film").model_copy(update={"path": "media/film.mkv"})
    chart = probe("chart24", root / "media/chart24.mkv").model_copy(
        update={"path": "media/chart24.mkv"}
    )
    ntsc = probe("ntsc", root / "media/ntsc.mkv").model_copy(
        update={"path": "media/ntsc.mkv"}
    )
    mixed_assets = (film, chart, ntsc)
    from openscissors.model import Marker

    def long_sequence(seq_id, fps, asset, clip_frames, count):
        clips = tuple(
            Clip(
                id=f"{seq_id}-{index}",
                asset=asset,
                span=FrameRange(
                    start=index * clip_frames, end=(index + 1) * clip_frames
                ),
            )
            for index in range(count)
        )
        return Sequence(
            id=seq_id,
            fps=fps,
            width=96,
            height=64,
            markers=(Marker(id=f"{seq_id}-start", at=0, text="start"),),
            tracks=(Track(id="V1", kind="video", clips=clips),),
        )

    sequences = (
        long_sequence("cut24", 24, "chart24", 48, 5),
        long_sequence("cut30", 30, "film", 60, 5),
        long_sequence("cutntsc", Fraction(30000, 1001), "ntsc", 60, 5),
    )
    mixed = Project(assets=mixed_assets, sequences=sequences)
    timeline_checks = {}
    expected = {"cut24": (240, "24"), "cut30": (300, "30"), "cutntsc": (300, "30000/1001")}
    for seq in mixed.sequences:
        frames, fps = expected[seq.id]
        assert seq.duration_frames == frames
        assert str(seq.fps) == fps
        video = seq.tracks[0]
        assert video.clips[0].span.start == 0
        assert video.clips[-1].span.end == frames
        assert all(
            left.span.end == right.span.start
            for left, right in zip(video.clips, video.clips[1:], strict=False)
        )
        assert sum(clip.span.length for clip in video.clips) == frames
        manifest = create_handoff_manifest(
            mixed, root, sequence=seq.id, name=f"Mixed {seq.id}"
        )
        assert manifest["clock"]["fps"] == fps
        assert manifest["clock"]["duration_frames"] == frames
        preflight = preflight_handoff(manifest, root=root, check_tools=False)
        assert preflight["ok"] is True, preflight["blockers"]
        timeline_checks[seq.id] = {
            "frames": frames,
            "fps": fps,
            "clips": len(video.clips),
        }
    assert timeline_checks == {
        "cut24": {"frames": 240, "fps": "24", "clips": 5},
        "cut30": {"frames": 300, "fps": "30", "clips": 5},
        "cutntsc": {"frames": 300, "fps": "30000/1001", "clips": 5},
    }
    windowed = root / "mixed window.mp4"
    render(
        mixed,
        "cutntsc",
        windowed,
        root=root,
        window=FrameRange(start=296, end=300),
        preview=True,
    )
    windowed_info = probe("window", windowed)
    assert windowed_info.info.width == 96 and windowed_info.info.height == 64
    assert "video" in windowed_info.streams
    assert windowed_info.duration is not None
    assert abs(float(windowed_info.duration) - float(Fraction(4) / Fraction(30000, 1001))) < 0.12

    # Short vertical export at 540x960 with text and an image layer.
    vertical_assets = (
        project.asset("panel"),
        project.asset("title"),
    )
    vertical_sequence = Sequence(
        id="vertical",
        fps=24,
        width=540,
        height=960,
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="panel",
                        asset="panel",
                        span=FrameRange(start=0, end=8),
                        picture=Picture(x=0.5, y=0.5),
                    ),
                ),
            ),
            Track(
                id="V2",
                kind="video",
                clips=(
                    Clip(
                        id="credit",
                        asset="title",
                        span=FrameRange(start=0, end=8),
                    ),
                ),
            ),
        ),
    )
    vertical = Project(assets=vertical_assets, sequences=(vertical_sequence,))
    vertical_manifest = create_handoff_manifest(vertical, root, sequence="vertical")
    assert vertical_manifest["clock"] == {
        "sequence": "vertical",
        "fps": "24",
        "sample_rate": vertical_sequence.sample_rate,
        "width": 540,
        "height": 960,
        "duration_frames": 8,
    }
    preflight_vertical = preflight_handoff(vertical_manifest, root=root, check_tools=False)
    assert preflight_vertical["ok"] is True, preflight_vertical["blockers"]
    vertical_output = root / "vertical.mp4"
    started = time.perf_counter()
    render(vertical, "vertical", vertical_output, root=root)
    elapsed = time.perf_counter() - started
    assert elapsed < 30
    vertical_info = probe("vertical", vertical_output)
    assert vertical_info.info.width == 540 and vertical_info.info.height == 960
    assert vertical_info.info.fps == 24
    assert "video" in vertical_info.streams
    assert vertical_info.duration is not None
    assert abs(float(vertical_info.duration) - 8 / 24) < 0.08


# ---------------------------------------------------------------------------
# NLE exchange loss report audit


def test_exchange_loss_audit_independent_validator(tmp_path, media):
    root, _ = _setup_root(tmp_path, media)
    project = Store(root / "project.osc.json").load()
    audit = exchange_loss_audit(project, include_extensions=False)
    assert audit["format"] == AUDIT_FORMAT
    assert audit["ok"] is True
    assert audit["include_extensions"] is False
    assert set(audit["formats"]) == {"edl", "fcpxml", "otio"}
    for fmt, entry in audit["formats"].items():
        assert entry["format"] == fmt
        assert entry["valid"] is True, entry
        assert entry["structure"]["valid"] is True
        assert entry["structure"]["checks"]
        assert entry["loss_report_valid"] is True
        assert entry["loss_count"] > 0
        assert entry["extensions"] is False
        assert "captions.unsupported" in entry["loss_codes"]
        assert "embedded.asset" in entry["loss_codes"]
        assert entry["loss_counts"]["by_severity"]
    external = audit["external"]
    assert external["validator"]
    if not external["opentimelineio_installed"]:
        assert any("OpenTimelineIO" in text for text in external["limitations"])
    if not external["nle_binaries"]:
        assert any("NLE binary" in text for text in external["limitations"])

    with_extensions = exchange_loss_audit(project, include_extensions=True)
    assert with_extensions["ok"] is True
    for entry in with_extensions["formats"].values():
        assert entry["extensions"] is True
        assert entry["valid"] is True
        assert entry["loss_report_valid"] is True
