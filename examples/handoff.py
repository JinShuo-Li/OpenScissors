"""Portable handoff evidence run for OpenScissors (roadmap R8).

This example generates a small synthetic studio (film, still, frozen music,
sound-bank source, font, LUT, SVG art), then exercises the full R8 workflow with
measured timings and a JSON report:

1. Build and preflight a portable manifest with explicit include/reference/freeze
   policies, license notices and external tool versions.
2. Build a reference-heavy review package (preview blocked by reference-only
   dependencies) and a fully redistributable distribution package/archive with
   a small rendered preview.
3. Verify and preflight both layouts, extract the archive into a new directory
   with spaces and Unicode characters, and build/install a deterministic wheel
   release into another such directory to run CLI discovery and a short render
   from the installed copy.
4. Audit EDL/FCPXML/OTIO loss reports with the independent structural validator.
5. Check a long mixed-rate timeline (24, 30 and 30000/1001 fps) structurally at
   full length plus a windowed render, and render a short 540x960 vertical
   export.
6. Simulate a move to another machine with spaces/Unicode paths: remove the
   original font and sound bank, relink the moved film and font from a search
   library, verify checksums and license notices, revise the closing credit
   with an ordinary Store edit, reseal and render before/after plus a full film.

No third-party media is downloaded or bundled. External tools and packages that
are unavailable (NLE binaries, OpenTimelineIO, a package installer) are recorded
explicitly in the report's ``known_losses`` and ``exceptions`` lists.

    python examples/handoff.py demo/handoff
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from PIL import Image, ImageDraw

from openscissors import Asset, Clip, Project, Sequence, Track, packaging
from openscissors.captions import Cue, Style
from openscissors.delivery import extract_archive, json_text, sha256_file
from openscissors.edit import UpdateAsset
from openscissors.effects import Card, CardText, Grade, Picture
from openscissors.handoff import (
    create_handoff_manifest,
    create_handoff_package,
    detect_tools,
    engine_info,
    exchange_loss_audit,
    preflight_handoff,
    relink_handoff,
    reseal_handoff,
    verify_handoff,
    write_handoff_manifest,
)
from openscissors.media import probe, render
from openscissors.model import Marker
from openscissors.store import Store
from openscissors.timing import FrameRange
from openscissors.workers import sanitized_environment

FIXTURE_ID = "openscissors-handoff-example/1"
WIDTH, HEIGHT = 160, 90
MAIN_FRAMES = 36
CREDIT_START = 30
REPO_ROOT = Path(__file__).resolve().parents[1]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


@contextmanager
def _timed(timings: dict[str, float], name: str):
    started = time.perf_counter()
    yield
    timings[name] = round(time.perf_counter() - started, 4)


def _ffmpeg(*args) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)],
        check=True,
        capture_output=True,
    )


def _write_font(path: Path) -> None:
    """Create a tiny valid synthetic TrueType font covering ASCII."""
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
    metrics = {names[char]: (500, 0 if char == " " else 60) for char in chars}
    metrics[".notdef"] = (500, 0)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "OpenScissors Example", "styleName": "Regular"})
    builder.setupOS2(
        sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200
    )
    builder.setupPost()
    builder.save(str(path))


def _generate_studio(root: Path) -> None:
    for relative in ("media", "audio", "luts", "fonts", "banks", "art"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={WIDTH}x{HEIGHT}:rate=30:duration=5",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=5",
        "-c:v",
        "ffv1",
        "-c:a",
        "pcm_s16le",
        "-shortest",
        root / "media/film.mkv",
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=96x64:rate=24:duration=6",
        "-c:v",
        "ffv1",
        root / "media/chart24.mkv",
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=96x64:rate=30000/1001:duration=6",
        "-c:v",
        "ffv1",
        root / "media/ntsc.mkv",
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=660:duration=5",
        "-c:a",
        "pcm_s16le",
        root / "audio/frozen.wav",
    )
    image = Image.new("RGB", (WIDTH, HEIGHT), (18, 42, 60))
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, WIDTH - 10, HEIGHT - 10), outline=(240, 220, 160), width=3)
    draw.line((0, HEIGHT, WIDTH, 0), fill=(120, 200, 180), width=2)
    image.save(root / "media/panel.png")
    cube = ["LUT_3D_SIZE 2"]
    for red in (0.0, 1.0):
        for green in (0.0, 1.0):
            for blue in (0.0, 1.0):
                cube.append(f"{red:.6f} {green:.6f} {blue:.6f}")
    (root / "luts/neutral.cube").write_text("\n".join(cube) + "\n", encoding="utf8")
    _write_font(root / "fonts/OpenScissorsTest.ttf")
    (root / "art/mark.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="96" height="64">'
        '<rect width="96" height="64" fill="#102030"/>'
        '<circle cx="48" cy="32" r="20" fill="#F0DCA0"/></svg>\n',
        encoding="utf8",
    )
    (root / "banks/soft_piano.sfz").write_text(
        "<group>\n<region> sample=sample.wav\n", encoding="utf8"
    )
    (root / "banks/sample.wav").write_bytes(b"RIFF-synthetic-bank-sample")


def _extra_dependencies() -> list[dict]:
    return [
        {
            "id": "bank:piano",
            "kind": "sound_bank",
            "label": "Original soft piano sound bank",
            "path": "banks/soft_piano.sfz",
            "frozen_path": "audio/frozen.wav",
            "metadata": {"engine": "fluidsynth"},
            "license": {
                "id": "example-bank",
                "name": "Example soft piano bank",
                "text": "Original synthetic bank fixture.\nSecond line preserved verbatim.",
                "redistributable": True,
            },
        },
        {
            "id": "frozen:score",
            "kind": "frozen_audio",
            "label": "Frozen score mix",
            "path": "audio/frozen.wav",
            "license": {
                "id": "example-frozen-audio",
                "name": "Example frozen score audio",
                "text": "Synthetic frozen score audio authored for this example.",
                "redistributable": True,
            },
        },
        {
            "id": "art:mark",
            "kind": "source_art",
            "label": "Original vector mark",
            "path": "art/mark.svg",
            "license": {
                "id": "example-art",
                "name": "Example vector mark",
                "text": "Original SVG mark authored for this example.",
                "redistributable": True,
            },
        },
    ]


def _licenses() -> dict:
    return {
        "font:fonts/OpenScissorsTest.ttf": {
            "id": "example-font",
            "name": "Example synthetic font",
            "text": "Synthetic test font generated by this example.\nRedistribution permitted.",
            "redistributable": True,
        }
    }


def _build_main_project(root: Path) -> Project:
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
        width=WIDTH,
        height=HEIGHT,
        markers=(Marker(id="start", at=0, text="start"),),
        cues=(Cue(id="cue-1", span=FrameRange(start=0, end=12), text="Handoff"),),
        styles=(
            Style(name="Default", font_file="fonts/OpenScissorsTest.ttf"),
        ),
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="film-clip",
                        asset="film",
                        span=FrameRange(start=0, end=24),
                        picture=Picture(grade=Grade(lut="luts/neutral.cube")),
                    ),
                    Clip(
                        id="panel-clip",
                        asset="panel",
                        span=FrameRange(start=24, end=30),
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
                        span=FrameRange(start=CREDIT_START, end=MAIN_FRAMES),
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
                        span=FrameRange(start=0, end=MAIN_FRAMES),
                    ),
                ),
            ),
        ),
    )
    return Project(assets=(film, panel, score, title), sequences=(sequence,))


def _probe_summary(path: Path) -> dict:
    asset = probe("output", path)
    duration = float(asset.duration) if asset.duration is not None else None
    return {
        "width": asset.info.width,
        "height": asset.info.height,
        "fps": str(asset.info.fps) if asset.info.fps is not None else None,
        "streams": list(asset.streams),
        "duration_seconds": round(duration, 4) if duration is not None else None,
    }


def _rel(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(path)


def _dir_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _clean_runtime_cache(root: Path) -> list[str]:
    removed = []
    for name in ("frames", "nested", "active"):
        candidate = root / ".osc" / name
        if candidate.exists():
            shutil.rmtree(candidate)
            removed.append(f".osc/{name}")
    return removed


def _memory_bytes() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def _hardware() -> dict:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "memory_bytes": _memory_bytes(),
        "python": platform.python_version(),
        "engine": engine_info(),
        "tools": detect_tools(),
    }


def _mixed_rate_project(root: Path) -> Project:
    film = probe("film", root / "media/film.mkv").model_copy(
        update={"path": "media/film.mkv"}
    )
    chart = probe("chart24", root / "media/chart24.mkv").model_copy(
        update={"path": "media/chart24.mkv"}
    )
    ntsc = probe("ntsc", root / "media/ntsc.mkv").model_copy(
        update={"path": "media/ntsc.mkv"}
    )

    def long_sequence(seq_id: str, fps, asset_id: str, length: int = 120, count: int = 150):
        clips = tuple(
            Clip(
                id=f"{seq_id}-{index}",
                asset=asset_id,
                span=FrameRange(start=index * length, end=(index + 1) * length),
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
        long_sequence("cut24", 24, "chart24"),
        long_sequence("cut30", 30, "film"),
        long_sequence("cutntsc", Fraction(30000, 1001), "ntsc"),
    )
    return Project(assets=(film, chart, ntsc), sequences=sequences)


def _vertical_project(main_project: Project) -> Project:
    sequence = Sequence(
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
    return Project(
        assets=(main_project.asset("panel"), main_project.asset("title")),
        sequences=(sequence,),
    )


def _revise_closing_credit(bundle: Path) -> dict:
    store = Store(bundle / "project.osc.json")
    document = store.load()
    original = document.asset("title")
    revised_line = original.card.lines[0].model_copy(
        update={"text": "Closing credit — Revised 2026"}
    )
    revised_asset = original.model_copy(
        update={"card": original.card.model_copy(update={"lines": (revised_line,)})}
    )
    revised = store.commit(UpdateAsset(asset=revised_asset), expected=document.revision)
    _require(revised.revision == document.revision + 1, "Store edit did not advance revision")
    seal = reseal_handoff(bundle)
    return {
        "revision_before": document.revision,
        "revision_after": revised.revision,
        "text": revised.asset("title").card.lines[0].text,
        "seal": {
            "sealed": seal["sealed"],
            "revision": seal["revision"],
            "manifest_sha256": seal["manifest_sha256"],
        },
    }


def run(directory: Path, *, force: bool = False) -> dict:
    directory = Path(directory).resolve()
    if directory.exists():
        if not directory.is_dir():
            raise FileExistsError(f"Work directory is not a directory: {directory}")
        if any(directory.iterdir()):
            if not force:
                raise FileExistsError(
                    f"Refusing to overwrite non-empty work directory: {directory}. "
                    "Pass --force to regenerate it."
                )
            shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    timings: dict[str, float] = {}
    outputs_dir = directory / "outputs 输出"
    outputs_dir.mkdir()

    hardware = _hardware()
    root = directory / "studio source 演示"
    with _timed(timings, "generate_studio"):
        _generate_studio(root)
    project = _build_main_project(root)
    Store(root / "project.osc.json").create(project)
    dependencies = _extra_dependencies()
    licenses = _licenses()
    reference_policies = {
        "asset:film": "reference",
        "font": "reference",
        "bank:piano": "freeze",
        "frozen:score": "freeze",
    }
    include_policies = {"bank:piano": "freeze", "frozen:score": "freeze"}

    with _timed(timings, "exchange_audit"):
        audit_standard = exchange_loss_audit(project, include_extensions=False)
        audit_extensions = exchange_loss_audit(project, include_extensions=True)
    _require(audit_standard["ok"], "standard exchange loss audit failed")
    _require(audit_extensions["ok"], "extended exchange loss audit failed")

    manifest_dir = directory / "manifest 交付"
    manifest_dir.mkdir()
    with _timed(timings, "manifest_build"):
        manifest = create_handoff_manifest(
            project,
            root,
            name="Handoff example manifest",
            dependencies=dependencies,
            licenses=licenses,
            policies=reference_policies,
        )
        manifest_path = manifest_dir / "handoff.json"
        manifest_write = write_handoff_manifest(manifest, manifest_path)
    with _timed(timings, "manifest_preflight"):
        manifest_preflight = preflight_handoff(manifest_path, root=root, check_tools=True)
    _require(manifest_preflight["ok"], "manifest preflight failed")

    exports_dir = directory / "exports 导出"
    exports_dir.mkdir()
    review_output = exports_dir / "review handoff 交付"
    with _timed(timings, "review_package"):
        review = create_handoff_package(
            project,
            root,
            review_output,
            name="Handoff review package",
            dependencies=dependencies,
            licenses=licenses,
            policies=reference_policies,
        )
    _require(review["preview"]["permitted"] is False, "reference package preview was allowed")
    _require("reference-only" in review["preview"]["reason"], "preview reason missing")
    with _timed(timings, "review_verify_preflight"):
        review_verify = verify_handoff(review_output)
        review_preflight = preflight_handoff(review_output, check_tools=False)
    _require(review_verify["ok"], "review package integrity failed")
    _require(review_preflight["ok"] is False, "reference package preflight should need relink")

    distribution_output = exports_dir / "distribution 交付"
    with _timed(timings, "distribution_package"):
        distribution = create_handoff_package(
            project,
            root,
            distribution_output,
            name="Handoff distribution package",
            dependencies=dependencies,
            licenses=licenses,
            policies=include_policies,
            preview=True,
            preview_window=FrameRange(start=CREDIT_START, end=MAIN_FRAMES),
        )
    _require(distribution["preview"]["permitted"] is True, "distribution preview blocked")
    _require(distribution["preview"]["file"] == "preview/preview.mp4", "missing preview file")
    with _timed(timings, "distribution_verify_preflight"):
        distribution_verify = verify_handoff(distribution_output)
        distribution_preflight = preflight_handoff(
            distribution_output, check_tools=False
        )
    _require(distribution_verify["ok"] and distribution_verify["ready"], "distribution invalid")
    _require(distribution_preflight["ok"], "distribution preflight failed")

    archive_path = exports_dir / "distribution 交付.zip"
    with _timed(timings, "distribution_archive"):
        archived = create_handoff_package(
            project,
            root,
            archive_path,
            name="Handoff distribution package",
            dependencies=dependencies,
            licenses=licenses,
            policies=include_policies,
            preview=True,
            preview_window=FrameRange(start=CREDIT_START, end=MAIN_FRAMES),
            archive="zip",
        )
    installed_package = directory / "installed package 安装"
    with _timed(timings, "archive_extract_verify"):
        extraction = extract_archive(archive_path, installed_package)
        archive_verify = verify_handoff(archive_path)
        extracted_verify = verify_handoff(installed_package)
        extracted_preflight = preflight_handoff(installed_package, check_tools=False)
    _require(archive_verify["ok"] and extracted_verify["ready"], "archive verification failed")
    _require(extracted_preflight["ok"], "extracted package preflight failed")

    release_dir = directory / "release 发布"
    dist_dir = release_dir / "dist"
    dist_dir.mkdir(parents=True)
    release_root = release_dir / "installed env 环境"
    with _timed(timings, "wheel_build_install"):
        wheel = packaging.build_wheel(dist_dir, source=REPO_ROOT)
        with zipfile.ZipFile(wheel["output"]) as archive:
            archive.extractall(release_root)
        wheel_smoke = packaging.smoke_verify(
            release_root, python=sys.executable, run_launcher=False
        )
    _require(wheel_smoke["ok"], "installed wheel smoke verify failed")
    installed_env = sanitized_environment()
    installed_env["PYTHONPATH"] = str(release_root)
    installed_import = subprocess.run(
        [
            sys.executable,
            "-c",
            "import pathlib, openscissors.handoff as handoff; "
            "print(pathlib.Path(handoff.__file__).resolve())",
        ],
        cwd=directory,
        env=installed_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    installed_handoff = Path(installed_import.stdout.strip().splitlines()[-1]).resolve()
    _require(
        installed_handoff.is_relative_to(release_root.resolve()),
        "installed wheel imported source-tree handoff module",
    )
    installed_render_path = outputs_dir / "installed release window.mp4"
    with _timed(timings, "installed_cli_render"):
        installed_cli = subprocess.run(
            [
                sys.executable,
                "-m",
                "openscissors",
                "-p",
                "project.osc.json",
                "render",
                str(installed_render_path),
                "--sequence",
                "main",
                "--range",
                str(CREDIT_START),
                str(MAIN_FRAMES),
                "--overwrite",
                "--no-segmented",
            ],
            cwd=root,
            env=installed_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    _require(installed_cli.returncode == 0, installed_cli.stdout + installed_cli.stderr)
    _require(installed_render_path.is_file(), "installed CLI render produced no output")

    mixed = _mixed_rate_project(root)
    with _timed(timings, "mixed_rate_checks"):
        mixed_sequences: dict[str, dict] = {}
        for sequence in mixed.sequences:
            asset = mixed.asset(sequence.tracks[0].clips[0].asset)
            clips = sequence.tracks[0].clips
            contiguous = all(
                left.span.end == right.span.start
                for left, right in zip(clips, clips[1:], strict=False)
            )
            source_bounds = True
            max_source = Fraction(0)
            for clip in clips:
                end_time = clip.source_time(clip.span.end, sequence.fps)
                max_source = max(max_source, end_time)
                if asset.duration is None or end_time > asset.duration:
                    source_bounds = False
            long_manifest = create_handoff_manifest(
                mixed, root, sequence=sequence.id, name=f"Mixed {sequence.id}"
            )
            long_preflight = preflight_handoff(
                long_manifest, root=root, check_tools=False
            )
            checks = {
                "fps": str(sequence.fps),
                "duration_frames": sequence.duration_frames,
                "clip_count": len(clips),
                "first_start": clips[0].span.start,
                "last_end": clips[-1].span.end,
                "contiguous": contiguous,
                "source_bounds_ok": source_bounds,
                "max_source_seconds": round(float(max_source), 4),
                "manifest_duration_frames": long_manifest["clock"]["duration_frames"],
                "manifest_fps": long_manifest["clock"]["fps"],
                "preflight_ok": long_preflight["ok"],
            }
            _require(
                contiguous
                and source_bounds
                and sequence.duration_frames == 18000
                and long_preflight["ok"],
                f"mixed-rate sequence checks failed for {sequence.id}",
            )
            mixed_sequences[sequence.id] = checks
    mixed_window_path = outputs_dir / "mixed ntsc window.mp4"
    with _timed(timings, "mixed_window_render"):
        render(
            mixed,
            "cutntsc",
            mixed_window_path,
            root=root,
            window=FrameRange(start=17996, end=18000),
            preview=True,
        )
    mixed_window_summary = _probe_summary(mixed_window_path)

    vertical = _vertical_project(project)
    vertical_output = outputs_dir / "vertical 540x960.mp4"
    with _timed(timings, "vertical_render"):
        render(vertical, "vertical", vertical_output, root=root)
    vertical_summary = _probe_summary(vertical_output)
    _require(
        vertical_summary["width"] == 540
        and vertical_summary["height"] == 960
        and vertical_summary["fps"] == "24",
        "vertical export metadata mismatch",
    )

    machine_two = directory / "machine two 机器二"
    moved_copy = machine_two / "delivered handoff 交付"
    moved_copy.parent.mkdir(parents=True)
    shutil.copytree(review_output, moved_copy)
    film_library = machine_two / "film library 片库"
    font_library = machine_two / "font library 字库"
    film_library.mkdir()
    font_library.mkdir()
    moved_film = film_library / "original film renamed.mkv"
    moved_font = font_library / "OpenScissorsTest.ttf"
    notice_before = (moved_copy / "NOTICE.txt").read_bytes()
    shutil.move(str(root / "media/film.mkv"), str(moved_film))
    shutil.move(str(root / "fonts/OpenScissorsTest.ttf"), str(moved_font))
    shutil.rmtree(root)

    with _timed(timings, "moved_preflight"):
        moved_preflight = preflight_handoff(moved_copy, check_tools=False)
        moved_verify = verify_handoff(moved_copy)
    missing_dependencies = sorted(
        blocker["dependency"]
        for blocker in moved_preflight["blockers"]
        if blocker["code"] == "dependency_missing"
    )
    moved_statuses = {entry["id"]: entry["status"] for entry in moved_preflight["dependencies"]}
    _require(
        missing_dependencies
        == ["asset:film", "font:fonts/OpenScissorsTest.ttf"],
        f"unexpected missing dependencies after move: {missing_dependencies}",
    )
    _require(
        moved_statuses["bank:piano"] == "verified"
        and moved_statuses["frozen:score"] == "verified",
        "frozen dependencies were not playable without the original bank",
    )
    _require(moved_verify["ok"] and moved_verify["ready"] is False, "moved verify state wrong")

    with _timed(timings, "relink"):
        relinked = relink_handoff(
            moved_copy,
            search_roots=[film_library, font_library],
            require_online=True,
        )
        relink_verify = verify_handoff(moved_copy)
        relink_preflight = preflight_handoff(moved_copy, check_tools=False)
    _require(relinked["ok"], "relink failed")
    _require(relink_verify["ok"] and relink_verify["ready"], "relinked package not ready")
    _require(relink_preflight["ok"], "relinked preflight failed")
    relink_statuses = {entry["id"]: entry["status"] for entry in relinked["dependencies"]}
    _require(
        relink_statuses["asset:film"] == "relinked"
        and relink_statuses["font:fonts/OpenScissorsTest.ttf"] == "relinked",
        "expected film and font to report relinked",
    )
    manifest_after_relink = (moved_copy / "handoff.json").read_text(encoding="utf8")
    _require(
        str(film_library) not in manifest_after_relink
        and str(font_library) not in manifest_after_relink
        and str(directory) not in manifest_after_relink,
        "manifest disclosed a local absolute path after relink",
    )
    notice_after_relink = (moved_copy / "NOTICE.txt").read_bytes()
    _require(notice_after_relink == notice_before, "NOTICE.txt changed during relink")
    notice_text = notice_after_relink.decode("utf8")
    for expected in (
        "Original synthetic bank fixture.\nSecond line preserved verbatim.",
        "Synthetic frozen score audio authored for this example.",
        "Original SVG mark authored for this example.",
        "Synthetic test font generated by this example.\nRedistribution permitted.",
    ):
        _require(expected in notice_text, "license notice text was not preserved")

    before_output = outputs_dir / "before revision window.mp4"
    before_project = Store(moved_copy / "project.osc.json").load()
    with _timed(timings, "before_revision_render"):
        render(
            before_project,
            "main",
            before_output,
            root=moved_copy,
            window=FrameRange(start=CREDIT_START, end=MAIN_FRAMES),
            preview=True,
        )
    before_sha = sha256_file(before_output)
    cleared_cache = _clean_runtime_cache(moved_copy)
    with _timed(timings, "edit_and_reseal"):
        revision = _revise_closing_credit(moved_copy)
        edit_verify = verify_handoff(moved_copy)
        edit_preflight = preflight_handoff(moved_copy, check_tools=False)
    _require(edit_verify["ok"] and edit_preflight["ok"], "resealed package failed checks")
    _require(
        (moved_copy / "NOTICE.txt").read_bytes() == notice_before,
        "NOTICE.txt changed after edit and reseal",
    )

    after_output = outputs_dir / "after revision window.mp4"
    after_project = Store(moved_copy / "project.osc.json").load()
    with _timed(timings, "after_revision_render"):
        render(
            after_project,
            "main",
            after_output,
            root=moved_copy,
            window=FrameRange(start=CREDIT_START, end=MAIN_FRAMES),
            preview=True,
        )
    after_sha = sha256_file(after_output)
    _require(after_sha != before_sha, "closing-credit revision did not change rendered output")

    final_output = outputs_dir / "final film 成片.mp4"
    with _timed(timings, "final_render"):
        final_project = Store(moved_copy / "project.osc.json").load()
        render(final_project, "main", final_output, root=moved_copy)
    final_summary = _probe_summary(final_output)
    final_sha = sha256_file(final_output)
    final_bytes = final_output.stat().st_size
    _require(
        final_summary["width"] == WIDTH
        and final_summary["height"] == HEIGHT
        and "video" in final_summary["streams"],
        "final render metadata mismatch",
    )
    with _timed(timings, "final_verify"):
        final_verify = verify_handoff(moved_copy, check_unlisted=False)
        final_preflight = preflight_handoff(
            moved_copy, check_tools=False, check_unlisted=False
        )
    _require(final_verify["ok"] and final_preflight["ok"], "final package check failed")

    preview_path = distribution_output / "preview/preview.mp4"
    preview_summary = _probe_summary(preview_path)
    preview_bytes = preview_path.stat().st_size
    _require(preview_bytes < final_bytes, "preview is not smaller than the final render")

    manifest_report = {
        "format": manifest["format"],
        "layout": manifest["layout"],
        "file": _rel(manifest_path, directory),
        "sha256": manifest_write["sha256"],
        "sequence": manifest["sequence"],
        "clock": manifest["clock"],
        "engine": manifest["engine"],
        "dependencies": [
            {
                "id": dep["id"],
                "kind": dep["kind"],
                "policy": dep["policy"],
                "sha256": dep["sha256"],
                "bundle_path": dep["bundle_path"],
                "frozen_sha256": dep["frozen_sha256"],
            }
            for dep in manifest["dependencies"]
        ],
        "license_notices": [
            {"id": notice["id"], "name": notice["name"], "dependencies": notice["dependencies"]}
            for notice in manifest["licenses"]["notices"]
        ],
        "preview": {
            "permitted": manifest["preview"]["permitted"],
            "reason": manifest["preview"]["reason"],
        },
        "effects_used": manifest["effects"]["used"],
        "tools": [
            {
                "name": tool["name"],
                "required": tool["required"],
                "found": tool["found"],
                "version": tool["version"],
            }
            for tool in manifest["tools"]
        ],
        "preflight_ok": manifest_preflight["ok"],
    }

    packages_report = {
        "review": {
            "path": _rel(review_output, directory),
            "sha256": review["manifest_sha256"],
            "files": len(review["files"]),
            "bytes": _dir_size(review_output),
            "verify_ok": review_verify["ok"],
            "verify_ready": review_verify["ready"],
            "preflight_ok": review_preflight["ok"],
            "preflight_blockers": [
                {"code": blocker["code"], "dependency": blocker.get("dependency")}
                for blocker in review_preflight["blockers"]
            ],
            "preview": review["preview"],
        },
        "distribution": {
            "path": _rel(distribution_output, directory),
            "sha256": distribution["manifest_sha256"],
            "files": len(distribution["files"]),
            "bytes": _dir_size(distribution_output),
            "verify_ok": distribution_verify["ok"],
            "verify_ready": distribution_verify["ready"],
            "preflight_ok": distribution_preflight["ok"],
            "preview": distribution["preview"],
        },
        "archive": {
            "path": _rel(archive_path, directory),
            "format": archived["archive"]["format"],
            "files": archived["archive"]["files"],
            "bytes": archived["archive"]["size"],
            "sha256": archived["archive"]["sha256"],
            "verify_ok": archive_verify["ok"],
            "verify_ready": archive_verify["ready"],
        },
        "installed_package": {
            "path": _rel(installed_package, directory),
            "extracted_files": extraction["count"],
            "verify_ok": extracted_verify["ok"],
            "verify_ready": extracted_verify["ready"],
            "preflight_ok": extracted_preflight["ok"],
        },
        "preview_vs_final": {
            "preview_frames": distribution["preview"]["frames"],
            "preview_bytes": preview_bytes,
            "final_frames": MAIN_FRAMES,
            "final_bytes": final_bytes,
            "ratio": round(preview_bytes / final_bytes, 4),
            "preview_probe": preview_summary,
        },
    }

    installed_release_report = {
        "wheel": {
            "file": _rel(Path(wheel["output"]), directory),
            "filename": wheel["filename"],
            "version": wheel["version"],
            "bytes": wheel["bytes"],
            "sha256": wheel["sha256"],
            "file_count": len(wheel["files"]),
            "includes_handoff": "openscissors/handoff.py" in wheel["files"],
        },
        "installed_dir": _rel(release_root, directory),
        "smoke_ok": wheel_smoke["ok"],
        "import_inside_installed": wheel_smoke["import"]["inside_bundle"],
        "cli_schema_ok": wheel_smoke["cli_schema"]["ok"],
        "handoff_module": _rel(installed_handoff, directory),
        "cli_render": {
            "returncode": installed_cli.returncode,
            "output": _rel(installed_render_path, directory),
            "bytes": installed_render_path.stat().st_size,
            "sha256": sha256_file(installed_render_path),
            "probe": _probe_summary(installed_render_path),
        },
    }

    exchange_report = {
        "standard": {
            "ok": audit_standard["ok"],
            "formats": {
                fmt: {
                    "valid": entry["valid"],
                    "loss_count": entry["loss_count"],
                    "loss_codes": entry["loss_codes"],
                    "loss_counts": entry["loss_counts"],
                }
                for fmt, entry in audit_standard["formats"].items()
            },
            "external": audit_standard["external"],
        },
        "with_extensions": {
            "ok": audit_extensions["ok"],
            "formats": {
                fmt: {
                    "valid": entry["valid"],
                    "loss_count": entry["loss_count"],
                    "loss_codes": entry["loss_codes"],
                }
                for fmt, entry in audit_extensions["formats"].items()
            },
            "external": audit_extensions["external"],
        },
    }

    mixed_report = {
        "frames_per_sequence": 18000,
        "sequences": mixed_sequences,
        "window_render": {
            "output": _rel(mixed_window_path, directory),
            "window": [17996, 18000],
            "bytes": mixed_window_path.stat().st_size,
            "sha256": sha256_file(mixed_window_path),
            "probe": mixed_window_summary,
        },
    }

    vertical_report = {
        "output": _rel(vertical_output, directory),
        "bytes": vertical_output.stat().st_size,
        "sha256": sha256_file(vertical_output),
        "probe": vertical_summary,
    }

    machine_move_report = {
        "moved_copy": _rel(moved_copy, directory),
        "removed_original_studio": True,
        "preflight_ok": moved_preflight["ok"],
        "verify_ok": moved_verify["ok"],
        "verify_ready": moved_verify["ready"],
        "missing_dependencies": missing_dependencies,
        "pre_relink_statuses": moved_statuses,
        "relink": {
            "ok": relinked["ok"],
            "statuses": relink_statuses,
            "relinked": [
                {
                    **item,
                    "new_path": (
                        _rel(Path(item["new_path"]), directory)
                        if Path(item["new_path"]).is_absolute()
                        else item["new_path"]
                    ),
                }
                for item in relinked["relinked"]
            ],
            "copied": relinked["copied"],
            "unresolved": relinked["unresolved"],
            "manifest_sha256": relinked["manifest_sha256"],
        },
        "post_relink_verify_ok": relink_verify["ok"],
        "post_relink_verify_ready": relink_verify["ready"],
        "post_relink_preflight_ok": relink_preflight["ok"],
        "manifest_discloses_local_paths": False,
        "license_notices": {
            "file": "NOTICE.txt",
            "sha256": sha256_file(moved_copy / "NOTICE.txt"),
            "preserved": True,
            "count": review["licenses"]["count"],
        },
    }

    revision_report = {
        **revision,
        "verify_ok": edit_verify["ok"],
        "preflight_ok": edit_preflight["ok"],
        "notice_preserved": True,
        "runtime_cache_cleaned_before_reseal": cleared_cache,
        "before_render": {
            "output": _rel(before_output, directory),
            "bytes": before_output.stat().st_size,
            "sha256": before_sha,
        },
        "after_render": {
            "output": _rel(after_output, directory),
            "bytes": after_output.stat().st_size,
            "sha256": after_sha,
            "changed": True,
        },
        "final_render": {
            "output": _rel(final_output, directory),
            "bytes": final_bytes,
            "sha256": final_sha,
            "probe": final_summary,
        },
        "post_render_verify_ok": final_verify["ok"],
        "post_render_preflight_ok": final_preflight["ok"],
        "runtime_cache_present_after_final_render": (moved_copy / ".osc/frames").exists(),
    }

    known_losses = [
        "Exchange exports are lossy where target formats lack captions, embedded cards/solids or nested sequences; loss reports list each code per format.",
        "Archive handoff bundles must be extracted before relink, edit or reseal; archives are verified read-only.",
        "Reference-only or non-redistributable dependencies block the package preview; the preview is omitted with an explicit reason.",
        "Rendering inside a package writes runtime frame cache entries under .osc/frames; strict verify/preflight check unlisted files on pristine packages, so use check_unlisted=False after local renders.",
        "Frozen sound-bank artifacts are a playable rendered audio snapshot, not a re-audition of the original bank; no real instrument/bank playback is tested here.",
        "The example fixture is completely synthetic and tiny; its timings and sizes are not real-media benchmarks.",
    ]
    exceptions = []
    external_nle = audit_standard["external"]
    if external_nle["nle_binaries"]:
        exceptions.append(
            "Detected NLE binaries: " + ", ".join(external_nle["nle_binaries"])
        )
    else:
        exceptions.append(
            "No NLE binary (Kdenlive, Shotcut, Resolve, melt, Blender) is installed; "
            "exchange validation used the independent structural validator, not an editor import."
        )
    if external_nle["opentimelineio_installed"]:
        exceptions.append("OpenTimelineIO Python package is installed.")
    else:
        exceptions.append(
            "OpenTimelineIO Python package is not installed; OTIO JSON was checked structurally."
        )
    optional_missing = [
        tool["name"]
        for tool in manifest["tools"]
        if not tool["found"] and not tool["required"]
    ]
    if optional_missing:
        exceptions.append(
            "Optional external tools missing in this environment: " + ", ".join(optional_missing)
        )
    exceptions.append(
        "No pip/network dependency installation was available; the wheel release was verified "
        "by deterministic build, RECORD extraction into a new spaces/Unicode directory and "
        "smoke import/CLI/short render from that isolated tree."
    )
    exceptions.append(
        "Only Linux/WSL2 was exercised; Windows and macOS launcher behavior is not claimed."
    )

    timings["total"] = round(time.perf_counter() - started, 4)
    report = {
        "format": FIXTURE_ID,
        "work_directory": str(directory),
        "hardware": hardware,
        "timings_seconds": timings,
        "manifest": manifest_report,
        "packages": packages_report,
        "installed_release": installed_release_report,
        "exchange": exchange_report,
        "mixed_rate": mixed_report,
        "vertical_export": vertical_report,
        "machine_move": machine_move_report,
        "revision": revision_report,
        "known_losses": known_losses,
        "exceptions": exceptions,
        "reproduction_commands": [
            "python examples/handoff.py <empty-or-force-directory>",
            "python -m openscissors.handoff verify "
            + _rel(distribution_output, directory),
            "python -m openscissors.handoff preflight "
            + _rel(installed_package, directory)
            + " --no-tools",
            "python -m pytest -q tests/test_handoff.py tests/test_portable_release.py",
        ],
    }
    report_path = directory / "handoff-report.json"
    report["report_file"] = report_path.name
    report_path.write_text(json_text(report), encoding="utf8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Work directory for the evidence run")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate an existing non-empty work directory",
    )
    args = parser.parse_args(argv)
    report = run(args.directory, force=args.force)
    print(json_text(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
