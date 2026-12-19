"""Benchmark cold preview, single-edit preview and full delivery.

Synthetic fixtures are generated locally and labelled as such. Run:

    python examples/benchmark_iteration.py demo/iteration --seconds 4
"""

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from statistics import median

from openscissors import Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe, render

sys.path.insert(0, str(Path(__file__).resolve().parent))
from briefs import FPS, SIZE, _sources  # noqa: E402


def _build(folder: Path, seconds: int):
    sources = _sources(folder / "media", seconds, ("cam0", "cam1", "mic"))
    project = Project(
        assets=[probe(name, path) for name, path in sources.items()],
        sequences=[Sequence(id="main", fps=FPS, width=SIZE[0], height=SIZE[1])],
    )
    total = seconds * FPS
    half = max(1, total // 2)
    project = apply(
        project,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip=dict(id="head", asset="cam0", span=dict(start=0, end=half)),
        ),
        Place(
            track="V1",
            clip=dict(id="tail", asset="cam1", span=dict(start=half, end=total)),
        ),
        Place(
            track="A1",
            clip=dict(id="voice", asset="mic", span=dict(start=0, end=total)),
        ),
        dict(
            op="captions",
            cues=[
                dict(
                    span=dict(start=0, end=max(1, total // 2)),
                    text="First take",
                )
            ],
        ),
    )
    # A localized edit to the second shot: only the second preview region should miss.
    changed = apply(
        project,
        dict(
            op="picture",
            track="V1",
            clip_id="tail",
            settings=dict(grade=dict(exposure=0.25, saturation=0.9)),
        ),
    )
    return project, changed, total


def benchmark(
    root: Path,
    *,
    seconds: int = 4,
    repeat: int = 1,
) -> dict:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    project, changed, total = _build(root, seconds)
    cold_times = []
    edit_times = []
    full_times = []
    cold_stats = None
    edit_stats = None
    for iteration in range(repeat):
        cache = root / ".osc" / "frames"
        if cache.exists():
            shutil.rmtree(cache)
        cold_path = root / f"cold-{iteration}.mp4"
        stats = {}
        start = time.perf_counter()
        render(
            project,
            "main",
            cold_path,
            root=root,
            preview=True,
            stats=stats,
            overwrite=True,
        )
        cold_times.append((time.perf_counter() - start) * 1000)
        cold_stats = stats
        edited_path = root / f"edited-{iteration}.mp4"
        stats = {}
        start = time.perf_counter()
        render(
            changed,
            "main",
            edited_path,
            root=root,
            preview=True,
            stats=stats,
            overwrite=True,
        )
        edit_times.append((time.perf_counter() - start) * 1000)
        edit_stats = stats
        delivery_path = root / f"delivery-{iteration}.mp4"
        start = time.perf_counter()
        render(project, "main", delivery_path, root=root, overwrite=True)
        full_times.append((time.perf_counter() - start) * 1000)
    result = {
        "kind": "synthetic",
        "width": SIZE[0],
        "height": SIZE[1],
        "fps": FPS,
        "frames": total,
        "seconds": seconds,
        "repeat": repeat,
        "cold_preview": {
            "ms": round(median(cold_times), 2),
            "samples_ms": [round(value, 2) for value in cold_times],
            "cache": cold_stats,
        },
        "single_edit_preview": {
            "ms": round(median(edit_times), 2),
            "samples_ms": [round(value, 2) for value in edit_times],
            "cache": edit_stats,
        },
        "full_delivery": {
            "ms": round(median(full_times), 2),
            "samples_ms": [round(value, 2) for value in full_times],
        },
        "edit_speedup": round(
            median(cold_times) / max(median(edit_times), 1e-9), 3
        ),
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--seconds", type=int, default=4)
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args(argv)
    result = benchmark(args.root, seconds=args.seconds, repeat=args.repeat)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
