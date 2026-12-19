"""Generate the four reproducible briefs used by roadmap slice A evidence.

Each brief writes a synthetic source set, an editable project, a selection
manifest, a relocated portable project and a reference export. Synthetic
substitutes are labelled as such; real-media comparisons are recorded
separately.

    python examples/briefs.py demo/briefs --seconds 4
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

from openscissors import FrameRange, Project, Sequence
from openscissors.edit import apply
from openscissors.manifest import (
    portable_project,
    record_manifest,
    source_manifest,
    verify,
    write_project,
)
from openscissors.media import probe, render
from openscissors.multicam import Multicam
from openscissors.store import Store

SIZE = (320, 180)
FPS = 30


def _ffmpeg(*args):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-n", *map(str, args)]
    )


def _make_video(path: Path, seconds: int, *, pattern: str, hue: int, tone: int):
    """Synthetic camera: moving chart plus a modulated tone for timing cues."""
    video = f"{pattern}=size={SIZE[0]}x{SIZE[1]}:rate={FPS}:duration={seconds},hue=h={hue}"
    audio = (
        f"sine=f={tone}:r=48000:d={seconds},"
        "volume='if(between(t,1,1.15),4,0.25)':eval=frame"
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        video,
        "-f",
        "lavfi",
        "-i",
        audio,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "pcm_s16le",
        str(path),
    )


def _make_audio(path: Path, seconds: int, tone: int, *, pulsed: bool = False):
    source = f"sine=f={tone}:r=48000:d={seconds}"
    if pulsed:
        source += ",volume='if(lt(mod(t,0.5),0.12),0.9,0.05)':eval=frame"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        source,
        "-c:a",
        "pcm_s16le",
        str(path),
    )


def _make_still(path: Path, color: str):
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color={color}:s={SIZE[0]}x{SIZE[1]}",
        "-frames:v",
        "1",
        str(path),
    )


def _sources(folder: Path, seconds: int, names: tuple[str, ...]):
    folder.mkdir(parents=True, exist_ok=True)
    total = seconds + 1
    for index, name in enumerate(names):
        if name.startswith("mic") or name.startswith("music"):
            _make_audio(
                folder / f"{name}.mkv",
                total,
                220 + index * 55,
                pulsed=name.startswith("mic"),
            )
        elif name.startswith("card"):
            _make_still(folder / f"{name}.png", "navy")
        else:
            pattern = "testsrc2" if index % 2 == 0 else "smptebars"
            _make_video(
                folder / f"{name}.mkv",
                total,
                pattern=pattern,
                hue=index * 60,
                tone=330 + index * 90,
            )
    return {name: folder / f"{name}.mkv" for name in names if not name.startswith("card")} | {
        name: folder / f"{name}.png" for name in names if name.startswith("card")
    }


def _project(folder: Path, sources: dict[str, Path], *, width=SIZE[0], height=SIZE[1]):
    project = Project(
        assets=[probe(name, path) for name, path in sources.items()],
        sequences=[Sequence(id="main", fps=FPS, width=width, height=height)],
    )
    return project


def build_interview(folder: Path, seconds: int) -> tuple[Project, FrameRange]:
    sources = _sources(folder / "media", seconds, ("cam0", "cam1", "mic", "broll", "music"))
    project = _project(folder, sources)
    offsets = {"cam0": 0, "cam1": 0}
    cut = (seconds * FPS) // 2
    camera = Multicam(
        master="mic",
        offsets=offsets,
        end=2 * cut,
        switches=[{"at": 0, "angle": "cam0"}, {"at": cut, "angle": "cam1"}],
    )
    base = apply(project, *camera.edits(project))
    tracks = {t.id: t for t in base.sequence("main").tracks}
    assert "mc.video" in tracks and "mc.master" in tracks
    base = apply(
        base,
        dict(op="track", track="V2", kind="video"),
        dict(
            op="place",
            track="V2",
            clip=dict(
                id="broll",
                asset="broll",
                span=dict(start=cut // 2, end=cut // 2 + min(cut, FPS * 2)),
                picture=dict(
                    scale=0.42,
                    x=0.78,
                    y=0.26,
                    grade=dict(exposure=0.2, temperature=0.1),
                ),
            ),
        ),
        dict(op="transition", track="mc.video", clip_id="mc.video.1", value=dict(frames=6)),
        dict(op="track", track="music", kind="audio"),
        dict(
            op="place",
            track="music",
            clip=dict(
                id="score", asset="music", span=dict(start=0, end=2 * cut), rate=1
            ),
        ),
        dict(
            op="mix",
            track="music",
            duck_by="mc.master",
            settings=dict(gain_db=-9, fade_out=12),
        ),
        dict(
            op="captions",
            styles=[dict(size=18, color="white", outline=1)],
            cues=[
                dict(
                    span=dict(start=0, end=cut),
                    text="Meet the team\n认识团队",
                ),
                dict(
                    span=dict(start=cut, end=2 * cut),
                    text="Build with motion\n用运动构建",
                ),
            ],
        ),
        dict(op="mark", marker=dict(id="beat-1", kind="beat", at=cut)),
    )
    selection = FrameRange(start=max(0, cut - 15), end=min(2 * cut, cut + 15))
    return base, selection


def build_promo(folder: Path, seconds: int) -> tuple[Project, FrameRange]:
    sources = _sources(folder / "media", seconds, ("cam0", "cam1", "cam2", "cam3", "music"))
    project = _project(folder, sources)
    cut = (seconds * FPS) // 2
    grid = Multicam(
        master="cam0",
        offsets={"cam0": 0, "cam1": 0, "cam2": 0, "cam3": 0},
        end=2 * cut,
        grid=True,
    )
    base = apply(project, *grid.edits(project))
    # Switch the monitor grid to a full-screen angle on the musical accent.
    base = apply(
        base,
        dict(op="track", track="hero", kind="video"),
        dict(
            op="place",
            track="hero",
            clip=dict(
                id="hero-shot",
                asset="cam3",
                span=dict(start=cut, end=2 * cut),
                source_in=0,
                picture=dict(
                    grade=dict(exposure=0.25, temperature=0.15),
                    keys=[
                        dict(channel="scale", frame=0, value=1.12),
                        dict(channel="scale", frame=cut, value=1, ease="smooth"),
                    ],
                ),
            ),
        ),
        dict(op="track", track="music", kind="audio"),
        dict(
            op="place",
            track="music",
            clip=dict(
                id="score", asset="music", span=dict(start=0, end=2 * cut), rate=1
            ),
        ),
        dict(op="mark", marker=dict(id="accent", kind="beat", at=cut)),
    )
    selection = FrameRange(start=max(0, cut - 15), end=min(2 * cut, cut + 15))
    return base, selection


def build_lecture(folder: Path, seconds: int) -> tuple[Project, FrameRange]:
    sources = _sources(folder / "media", seconds, ("cam0", "slide", "mic"))
    project = _project(folder, sources)
    length = seconds * FPS
    base = apply(
        project,
        dict(op="track", track="V1", kind="video"),
        dict(op="track", track="V2", kind="video"),
        dict(op="track", track="A1", kind="audio"),
        dict(
            op="place",
            track="V1",
            clip=dict(id="slide", asset="slide", span=dict(start=0, end=length)),
        ),
        dict(
            op="place",
            track="V2",
            clip=dict(
                id="presenter",
                asset="cam0",
                span=dict(start=0, end=length),
                picture=dict(scale=0.3, x=0.2, y=0.76),
            ),
        ),
        dict(
            op="place",
            track="A1",
            clip=dict(id="voice", asset="mic", span=dict(start=0, end=length)),
        ),
        dict(
            op="captions",
            styles=[dict(name="Default", size=20, color="white", outline=1)],
            cues=[
                dict(
                    span=dict(start=10, end=max(20, length - 10)),
                    text="Motion and time\n运动与时间",
                )
            ],
        ),
    )
    selection = FrameRange(start=max(0, length // 4), end=max(1, (3 * length) // 4))
    return base, selection


def build_research(folder: Path, seconds: int) -> tuple[Project, FrameRange]:
    sources = _sources(folder / "media", seconds, ("cam0", "cam1", "mic"))
    project = _project(folder, sources)
    length = seconds * FPS
    base = apply(
        project,
        dict(op="track", track="left", kind="video"),
        dict(op="track", track="right", kind="video"),
        dict(op="track", track="A1", kind="audio"),
        dict(
            op="place",
            track="left",
            clip=dict(
                id="reference",
                asset="cam0",
                span=dict(start=0, end=length),
                picture=dict(scale=0.5, x=0.25, y=0.5, fit="cover", crop=(0, 0, 0.5, 1)),
            ),
        ),
        dict(
            op="place",
            track="right",
            clip=dict(
                id="treatment",
                asset="cam1",
                span=dict(start=0, end=length),
                picture=dict(scale=0.5, x=0.75, y=0.5, fit="cover", crop=(0.5, 0, 1, 1)),
            ),
        ),
        dict(
            op="place",
            track="A1",
            clip=dict(id="voice", asset="mic", span=dict(start=0, end=length)),
        ),
        dict(
            op="captions",
            cues=[dict(span=dict(start=0, end=length), text="Baseline | Treatment")],
        ),
        dict(op="mark", marker=dict(id="comparison", kind="event", at=length // 2)),
    )
    selection = FrameRange(start=max(0, length // 2 - 10), end=min(length, length // 2 + 10))
    return base, selection


BRIEFS = {
    "interview": build_interview,
    "promo": build_promo,
    "lecture": build_lecture,
    "research": build_research,
}


def generate(
    root: Path,
    *,
    seconds: int = 4,
    names: list[str] | None = None,
    overwrite: bool = False,
) -> dict:
    """Build brief folders and return a report keyed by brief name."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    report = {}
    for name in names or list(BRIEFS):
        folder = root / name
        if folder.exists() and not overwrite:
            raise FileExistsError(f"Brief folder already exists: {folder}")
        folder.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        project, selection = BRIEFS[name](folder, seconds)
        store = Store(folder / "project.osc.json")
        if store.path.exists():
            store.path.unlink()
        store.create(project)
        manifest = source_manifest(
            store.load(),
            folder,
            selection=selection,
            name=name,
        )
        record_manifest(manifest, folder / "sources.manifest.json", overwrite=True)
        saved, portable = portable_project(
            store.load(), folder, folder / "portable.osc.json"
        )
        write_project(saved, folder / "portable.osc.json", overwrite=True)
        reference = folder / "reference.mp4"
        preview_start = time.perf_counter()
        plan_result = render(
            store.load(),
            "main",
            reference,
            root=folder,
            overwrite=True,
        )
        export_ms = round((time.perf_counter() - preview_start) * 1000, 2)
        verification = verify(store.load(), folder, manifest)
        selection_path = folder / "selection.json"
        selection_path.write_text(
            json.dumps(
                {
                    "brief": name,
                    "selection": selection.model_dump(),
                    "duration_frames": plan_result.window.length,
                    "sources_manifest": "sources.manifest.json",
                    "portable_project": "portable.osc.json",
                    "reference": "reference.mp4",
                },
                indent=2,
            )
            + "\n",
            encoding="utf8",
        )
        report[name] = {
            "folder": str(folder),
            "kind": "synthetic",
            "revision": store.load().revision,
            "selection": selection.model_dump(),
            "duration_frames": plan_result.window.length,
            "reference": str(reference),
            "portable": portable,
            "verified": verification["ok"],
            "export_ms": export_ms,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    (root / "briefs.report.json").write_text(
        json.dumps({"kind": "synthetic", "briefs": report}, indent=2) + "\n",
        encoding="utf8",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--seconds", type=int, default=4)
    parser.add_argument("--only", action="append", choices=sorted(BRIEFS))
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    report = generate(
        args.root,
        seconds=args.seconds,
        names=args.only,
        overwrite=args.overwrite,
    )
    print(json.dumps({"kind": "synthetic", "briefs": report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
