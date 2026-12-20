"""Benchmark incremental preview and safe segment reuse on synthetic media.

All numbers come from locally generated synthetic fixtures. The real Waterline
film is never downloaded or measured. Reports warm ~720p preview-proxy seeks,
changed two-second loop readiness and warm title-revision delivery reuse against
a measured full rebuild.

Run:

    python examples/benchmark_incremental.py demo/benchmark-incremental
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from openscissors import (
    Clip,
    FrameRange,
    Project,
    Sequence,
    Track,
)
from openscissors.edit import Place, UpdateAsset, apply
from openscissors.media import probe
from openscissors.preview import (
    FrameCache,
    render_delivery_reuse,
    render_with_reuse,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import revision_fixture as rf  # noqa: E402

SCHEMA = "openscissors.incremental-benchmark/1"
LOOP_WINDOW = FrameRange(start=768, end=828)
GOP = 24
PROXY_FRAMES = 180
PROXY_FPS = 30
PROXY_WIDTH = 1280
PROXY_HEIGHT = 720
TARGETS = {
    "proxy_seek_720p_p95_ms": 250.0,
    "changed_loop_readiness_p95_ms": 2000.0,
    "title_revision_speedup_min": 3.0,
}


def _rounded(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _percentile_ms(samples: list[float], percentile: float) -> float:
    ordered = sorted(samples)
    index = max(0, math.ceil(percentile / 100 * len(ordered)) - 1)
    return _rounded(ordered[index])


def _timing(samples: list[float]) -> dict[str, Any]:
    return {
        "count": len(samples),
        "min_ms": _rounded(min(samples)),
        "p50_ms": _percentile_ms(samples, 50),
        "p95_ms": _percentile_ms(samples, 95),
        "max_ms": _rounded(max(samples)),
        "mean_ms": _rounded(sum(samples) / len(samples)),
        "samples_ms": [_rounded(value, 3) for value in samples],
    }


def _command_line(args: list[str]) -> str | None:
    executable = shutil.which(args[0])
    if not executable:
        return None
    result = subprocess.run([executable, *args[1:]], capture_output=True, text=True)
    if result.returncode:
        return None
    lines = result.stdout.strip().splitlines()
    return lines[0] if lines else None


def _cpu_model() -> str | None:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or None


def _memory_total_bytes() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def _environment() -> dict[str, Any]:
    return {
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": _cpu_model(),
        "cpu_count": os.cpu_count(),
        "memory_total_bytes": _memory_total_bytes(),
        "python": platform.python_version(),
        "ffmpeg": _command_line(["ffmpeg", "-version"]),
    }


def _run_ffmpeg(*args: str) -> None:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", *args],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"FFmpeg failed: {result.stderr[-2000:]}")


def _video_facts(path: Path) -> dict[str, Any]:
    import av

    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        frames = int(stream.frames or 0)
        if not frames:
            frames = sum(1 for _ in container.decode(video=0))
        rate = stream.average_rate
        return {
            "frames": frames,
            "fps": str(rate) if rate is not None else None,
            "width": stream.codec_context.width,
            "height": stream.codec_context.height,
            "codec": stream.codec_context.name,
            "bytes": path.stat().st_size,
        }


def _clear_directory(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _ensure_720p_media(directory: Path) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / "source-1080p.mp4"
    proxy = directory / "proxy-720p.mp4"
    if not source.is_file():
        _run_ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=1920x1080:rate={PROXY_FPS}:duration=6",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-frames:v",
            str(PROXY_FRAMES),
            "-an",
            str(source),
        )
    if not proxy.is_file():
        _run_ffmpeg(
            "-i",
            str(source),
            "-vf",
            f"scale={PROXY_WIDTH}:{PROXY_HEIGHT}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(proxy),
        )
    return source, proxy


def _proxy_project(directory: Path) -> tuple[Project, FrameCache]:
    source, proxy = _ensure_720p_media(directory)
    _clear_directory(directory / ".osc")
    asset = probe("source", source).model_copy(
        update={"path": source.name, "proxy": proxy.name}
    )
    sequence = Sequence(
        id="main",
        width=PROXY_WIDTH,
        height=PROXY_HEIGHT,
        fps=PROXY_FPS,
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="main",
                        asset="source",
                        span=FrameRange(start=0, end=PROXY_FRAMES),
                    ),
                ),
            ),
        ),
    )
    project = Project(assets=(asset,), sequences=(sequence,))
    return project, FrameCache(directory)


def _measure_proxy_seek(
    root: Path, samples: int
) -> dict[str, Any]:
    directory = root / "proxy-720p"
    project, cache = _proxy_project(directory)
    frame_bytes = PROXY_WIDTH * PROXY_HEIGHT * 3
    warm_region_frame = 75
    warm_stats: dict[str, int] = {}
    started = time.perf_counter()
    first = cache.seek_frame(
        project,
        "main",
        warm_region_frame,
        preview=True,
        stats=warm_stats,
    )
    warm_up_ms = (time.perf_counter() - started) * 1000.0
    if first["cached"] or len(first["rgb"]) != frame_bytes:
        raise RuntimeError("Warm-up proxy seek did not render a 720p region")
    if warm_stats != {"hits": 0, "misses": 1}:
        raise RuntimeError(f"Unexpected warm-up proxy stats: {warm_stats}")

    times: list[float] = []
    verified = 0
    for index in range(samples):
        frame = 60 + (index * 3) % 60
        stats: dict[str, int] = {}
        started = time.perf_counter()
        result = cache.seek_frame(
            project,
            "main",
            frame,
            preview=True,
            stats=stats,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if not result["cached"] or len(result["rgb"]) != frame_bytes:
            raise RuntimeError(f"Warm proxy seek missed at frame {frame}")
        if stats != {"hits": 1, "misses": 0}:
            raise RuntimeError(f"Unexpected warm proxy seek stats: {stats}")
        if result["region"] != {
            "start": 60,
            "end": 120,
            "frames": 60,
        }:
            raise RuntimeError(f"Unexpected warm region: {result['region']}")
        verified += 1
        times.append(elapsed_ms)
    timing = _timing(times)
    source, proxy = _ensure_720p_media(directory)
    source_info = probe("source", source).info
    proxy_info = probe("proxy", proxy).info
    _clear_directory(directory / ".osc")
    return {
        "description": (
            "Warm seek of a 720p RGB preview frame from a populated 2-second "
            "content-addressed region backed by a 720p proxy"
        ),
        "path": "proxy-720p",
        "sequence": {
            "width": PROXY_WIDTH,
            "height": PROXY_HEIGHT,
            "fps": PROXY_FPS,
            "frames": PROXY_FRAMES,
        },
        "source": {
            "codec": "H.264",
            "resolution": [source_info.width, source_info.height],
            "fps": str(source_info.fps),
        },
        "proxy": {
            "codec": "H.264",
            "resolution": [proxy_info.width, proxy_info.height],
            "fps": str(proxy_info.fps),
        },
        "frame_bytes": frame_bytes,
        "warm_region": {"start": 60, "end": 120, "frames": 60},
        "warm_up": {
            "frame": warm_region_frame,
            "ms": _rounded(warm_up_ms),
            "stats": warm_stats,
            "note": (
                "first access renders the whole 2-second region; this cold "
                "region cost is excluded from the warm seek timing"
            ),
        },
        "warm": {
            **timing,
            "verified_frames": verified,
            "cache_stats_per_sample": {"hits": 1, "misses": 0},
            "frame_cache_pruned_after_measurement": True,
        },
        "note": (
            "Measures preview-proxy frame seek only; final export encoding is "
            "reported separately below."
        ),
        "target_ms": TARGETS["proxy_seek_720p_p95_ms"],
        "target_met": timing["p95_ms"] < TARGETS["proxy_seek_720p_p95_ms"],
    }


def _repair_revision(original: Project, exposure: float) -> Project:
    base = rf.repair_clip()
    picture = base.picture.model_copy(
        update={
            "grade": base.picture.grade.model_copy(
                update={"exposure": exposure}
            )
        }
    )
    clip = base.model_copy(update={"picture": picture})
    return apply(
        original,
        Place(track="Repair", clip=clip.model_dump(mode="json")),
    )


def _measure_changed_loop(
    root: Path, original: Project, samples: int
) -> dict[str, Any]:
    output_dir = root / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / "loop.mp4"
    projects = [
        _repair_revision(original, 0.02 + 0.01 * index)
        for index in range(samples)
    ]
    _clear_directory(root / ".osc" / "frames")
    times: list[float] = []
    stats_seen: list[dict[str, int]] = []
    for project in projects:
        stats: dict[str, int] = {}
        started = time.perf_counter()
        result = render_with_reuse(
            project,
            "main",
            output,
            root=root,
            window=LOOP_WINDOW,
            preview=True,
            overwrite=True,
            stats=stats,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if result["mode"] != "preview" or result["frames"] != LOOP_WINDOW.length:
            raise RuntimeError(f"Unexpected loop preview result: {result['mode']}")
        if stats.get("hits") != 0 or stats.get("misses") != 2:
            raise RuntimeError(f"Unexpected loop preview stats: {stats}")
        times.append(elapsed_ms)
        stats_seen.append({"hits": int(stats["hits"]), "misses": int(stats["misses"])})
        _clear_directory(root / ".osc" / "frames")
    validation = _video_facts(output)
    if validation["frames"] != LOOP_WINDOW.length:
        raise RuntimeError(f"Loop output frame count mismatch: {validation}")
    timing = _timing(times)
    return {
        "description": (
            "Changed two-second preview loop readiness; each sample renders a "
            "unique repair-layer exposure revision with aligned frame regions "
            "missed and recomposited"
        ),
        "project": "original + repair-patch exposure revision",
        "window": {"start": LOOP_WINDOW.start, "end": LOOP_WINDOW.end},
        "frames": LOOP_WINDOW.length,
        "seconds": LOOP_WINDOW.length / rf.FPS,
        "preview": True,
        "proxy_resolution": list(rf.PROXY_SIZE),
        "output": "outputs/loop.mp4",
        "timing": timing,
        "cache_stats_per_sample": {"hits": 0, "misses": 2},
        "cache_unique_misses": sum(item["misses"] for item in stats_seen),
        "frame_cache_pruned_after_each_sample": True,
        "unique_revisions": len(projects),
        "validation": validation,
        "target_ms": TARGETS["changed_loop_readiness_p95_ms"],
        "target_met": timing["p95_ms"] < TARGETS["changed_loop_readiness_p95_ms"],
    }


def _title_variants(root: Path, count: int) -> list[Path]:
    variants = root / "variants"
    variants.mkdir(parents=True, exist_ok=True)
    source = root / "media" / "title-brush.png"
    with Image.open(source) as image:
        base = np.array(image.convert("RGBA"))
    paths = []
    for index in range(count):
        path = variants / f"title-brush-{index:02d}.png"
        if not path.is_file():
            array = base.copy()
            shift = ((index + 1) * 7) % 90
            array[..., 0] = np.clip(
                array[..., 0].astype(np.int16) + shift, 0, 255
            ).astype(np.uint8)
            Image.fromarray(array, "RGBA").save(path)
        paths.append(path)
    return paths


def _measure_title_revision(
    root: Path,
    original: Project,
    warm_samples: int,
    full_samples: int,
) -> dict[str, Any]:
    output_dir = root / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)
    _clear_directory(root / ".osc" / "segments")
    _clear_directory(root / ".osc" / "mixes")
    _clear_directory(root / ".osc" / "frames")

    baseline_output = output_dir / "baseline.mp4"
    baseline_started = time.perf_counter()
    baseline = render_delivery_reuse(
        original,
        "main",
        baseline_output,
        root=root,
        gop=GOP,
        overwrite=True,
    )
    baseline_ms = (time.perf_counter() - baseline_started) * 1000.0
    segment_count = baseline["summary"]["segments"]
    if baseline["summary"]["reused"] != 0 or baseline["summary"]["encoded"] != segment_count:
        raise RuntimeError(f"Unexpected baseline delivery result: {baseline['summary']}")
    if baseline["summary"]["full_render_required"]:
        raise RuntimeError(f"Baseline requires full render: {baseline['summary']}")

    base_brush = rf.apply_revision(original, "brush-title", root=root)
    projects = []
    for variant in _title_variants(root, warm_samples):
        asset = probe("title-brush", variant).model_copy(
            update={"path": str(variant.relative_to(root))}
        )
        projects.append(apply(base_brush, UpdateAsset(asset=asset), root=root))

    warm_output = output_dir / "warm-title.mp4"
    warm_times: list[float] = []
    warm_summaries: list[dict[str, int]] = []
    warm_cache: list[dict[str, int]] = []
    for project in projects:
        started = time.perf_counter()
        result = render_delivery_reuse(
            project,
            "main",
            warm_output,
            root=root,
            gop=GOP,
            overwrite=True,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        summary = result["summary"]
        if (
            result["mode"] != "delivery-reuse"
            or summary["full_render_required"]
            or summary["reused"] != segment_count - 2
            or summary["encoded"] != 2
        ):
            raise RuntimeError(
                f"Unexpected warm title revision reuse: {summary} "
                f"cache={result['cache']}"
            )
        if result["cache"] != {
            "hits": segment_count - 2,
            "misses": 2,
            "stored": 2,
        }:
            raise RuntimeError(f"Unexpected warm title cache stats: {result['cache']}")
        warm_times.append(elapsed_ms)
        warm_summaries.append(
            {
                "segments": int(summary["segments"]),
                "reused": int(summary["reused"]),
                "encoded": int(summary["encoded"]),
                "reused_frames": int(summary["reused_frames"]),
                "encoded_frames": int(summary["encoded_frames"]),
            }
        )
        warm_cache.append(dict(result["cache"]))

    full_output = output_dir / "full-rebuild.mp4"
    full_times: list[float] = []
    full_modes: set[str] = set()
    for index in range(full_samples):
        project = projects[index % len(projects)]
        started = time.perf_counter()
        result = render_delivery_reuse(
            project,
            "main",
            full_output,
            root=root,
            gop=GOP,
            reuse=False,
            overwrite=True,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if result["mode"] != "full":
            raise RuntimeError(f"Unexpected full rebuild mode: {result['mode']}")
        full_times.append(elapsed_ms)
        full_modes.add(str(result["mode"]))

    warm_timing = _timing(warm_times)
    full_timing = _timing(full_times)
    speedup_p50 = full_timing["p50_ms"] / warm_timing["p50_ms"]
    speedup_p95 = full_timing["p95_ms"] / warm_timing["p95_ms"]
    warm_facts = _video_facts(warm_output)
    full_facts = _video_facts(full_output)
    if warm_facts["frames"] != rf.FRAMES or full_facts["frames"] != rf.FRAMES:
        raise RuntimeError(
            f"Title revision output frame mismatch: warm={warm_facts} full={full_facts}"
        )
    for facts in (warm_facts, full_facts):
        facts.pop("bytes", None)
    return {
        "description": (
            "Warm title revision delivery export reusing encoded MPEG-TS "
            "segments, compared with measured full rebuilds of the same revisions"
        ),
        "codec": {
            "container": "mpegts segment cache + concat stream-copy MP4",
            "video": f"libx264 preset medium GOP {GOP} closed GOP",
            "audio": "continuous AAC from external PCM mix",
            "captions": "burned per encoded segment",
        },
        "segment_count": segment_count,
        "changed_segments": 2,
        "reused_segments": segment_count - 2,
        "changed_frames": 192,
        "baseline": {
            "ms": _rounded(baseline_ms),
            "mode": baseline["mode"],
            "summary": {
                "segments": int(baseline["summary"]["segments"]),
                "reused": int(baseline["summary"]["reused"]),
                "encoded": int(baseline["summary"]["encoded"]),
                "reused_frames": int(baseline["summary"]["reused_frames"]),
                "encoded_frames": int(baseline["summary"]["encoded_frames"]),
            },
            "cache": dict(baseline["cache"]),
            "note": "populates warm encoded segments; excluded from warm timing",
        },
        "warm": {
            **warm_timing,
            "samples": warm_samples,
            "cache_per_sample": warm_cache[0],
            "summary_per_sample": warm_summaries[0],
            "all_samples_uniform": all(
                item == warm_cache[0] for item in warm_cache
            )
            and all(item == warm_summaries[0] for item in warm_summaries),
        },
        "full_rebuild": {
            **full_timing,
            "samples": full_samples,
            "modes": sorted(full_modes),
            "reuse_disabled": True,
        },
        "speedup": {
            "p50": _rounded(speedup_p50),
            "p95": _rounded(speedup_p95),
            "target_min": TARGETS["title_revision_speedup_min"],
            "target_met": speedup_p50 >= TARGETS["title_revision_speedup_min"],
        },
        "validation": {
            "warm": warm_facts,
            "full_rebuild": full_facts,
            "frames_match_expected": warm_facts["frames"] == rf.FRAMES
            and full_facts["frames"] == rf.FRAMES,
        },
    }


def _summary_text(report: dict[str, Any]) -> str:
    seek = report["proxy_seek_720p"]
    loop = report["changed_loop_readiness"]
    title = report["title_revision_reuse"]
    environment = report["environment"]
    lines = [
        "OpenScissors incremental preview and reuse benchmark",
        f"Label: {report['label']} (synthetic fixture {report['fixture']}; real Waterline film not measured)",
        (
            f"Host: {environment['system']} {environment['release']} "
            f"({environment['machine']}), {environment['cpu_count']} logical CPUs, "
            f"Python {environment['python']}"
        ),
        f"Processor: {environment['processor']}",
        f"FFmpeg: {environment['ffmpeg']}",
        (
            f"Run counts: {report['run_counts']['warm_samples']} warm samples, "
            f"{report['run_counts']['full_samples']} full-rebuild samples"
        ),
        "",
        (
            f"Warm 720p proxy seek (target p95 < {seek['target_ms']:.0f} ms): "
            f"p50 {seek['warm']['p50_ms']:.2f} ms, p95 {seek['warm']['p95_ms']:.2f} ms, "
            f"max {seek['warm']['max_ms']:.2f} ms; target_met={seek['target_met']} "
            f"(cold warm-up {seek['warm_up']['ms']:.2f} ms excluded)"
        ),
        (
            f"Changed 2s loop readiness (target p95 < {loop['target_ms']:.0f} ms): "
            f"p50 {loop['timing']['p50_ms']:.2f} ms, p95 {loop['timing']['p95_ms']:.2f} ms, "
            f"max {loop['timing']['max_ms']:.2f} ms; cache {loop['cache_stats_per_sample']} "
            f"per unique revision; target_met={loop['target_met']}"
        ),
        (
            f"Warm title revision delivery (target speedup >= {title['speedup']['target_min']:.1f}x): "
            f"warm p50 {title['warm']['p50_ms']:.2f} ms, p95 {title['warm']['p95_ms']:.2f} ms; "
            f"full rebuild p50 {title['full_rebuild']['p50_ms']:.2f} ms, "
            f"p95 {title['full_rebuild']['p95_ms']:.2f} ms; "
            f"speedup p50 {title['speedup']['p50']:.2f}x, "
            f"p95 {title['speedup']['p95']:.2f}x; target_met={title['speedup']['target_met']}"
        ),
        (
            f"  segments: {title['segment_count']} total, "
            f"{title['reused_segments']} reused, {title['changed_segments']} encoded "
            f"({title['changed_frames']} changed frames per warm export)"
        ),
        "",
        "NOTE: all measurements are synthetic-fixture results. Proxy readiness is "
        "measured separately from final export encoding.",
    ]
    return "\n".join(lines)


def benchmark(
    root: Path,
    *,
    warm_samples: int = 20,
    full_samples: int = 3,
) -> dict[str, Any]:
    if warm_samples < 1 or full_samples < 1:
        raise ValueError("Warm and full sample counts must be positive")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    manifest = rf.generate_media(root)
    original = rf.build_project(root)
    seek = _measure_proxy_seek(root, warm_samples)
    loop = _measure_changed_loop(root, original, warm_samples)
    title = _measure_title_revision(
        root, original, warm_samples, full_samples
    )
    _clear_directory(root / ".osc" / "frames")
    report = {
        "schema": SCHEMA,
        "fixture": rf.FIXTURE_ID,
        "label": "synthetic",
        "run_counts": {
            "warm_samples": warm_samples,
            "full_samples": full_samples,
            "warm_samples_ge_20": warm_samples >= 20,
            "full_samples_ge_3": full_samples >= 3,
        },
        "targets": dict(TARGETS),
        "environment": _environment(),
        "media": {
            "fixture": {
                "resolution": manifest["resolution"],
                "proxy_resolution": manifest["proxy_resolution"],
                "fps": manifest["fps"],
                "frames": manifest["frames"],
                "seconds": manifest["seconds"],
                "sample_rate": manifest["sample_rate"],
                "files": sorted(manifest["files"]),
            },
            "source_codec": "H.264 (aerial.mp4) + PCM WAV score + PNG title art",
            "proxy_codec": "H.264 CRF 26 preview proxy",
            "preview_720p": seek["proxy"],
            "final_delivery_codec": "H.264 libx264 medium + AAC 48kHz",
        },
        "proxy_seek_720p": seek,
        "changed_loop_readiness": loop,
        "title_revision_reuse": title,
        "targets_met": {
            "proxy_seek_720p_p95": seek["target_met"],
            "changed_loop_readiness_p95": loop["target_met"],
            "title_revision_speedup": title["speedup"]["target_met"],
            "all": bool(
                seek["target_met"]
                and loop["target_met"]
                and title["speedup"]["target_met"]
            ),
        },
        "limitations": [
            "Synthetic fixture only; no real-media or hardware-transcode claims.",
            "Proxy seek measures warm frame-cache extraction; cold 2-second region rendering is reported as warm_up.",
            "Warm title revision samples vary title art content per sample so changed segments miss while unchanged middle segments reuse.",
            "Frame caches for unique changed loop regions are pruned after each sample to bound disk use; cache stats are reported per sample.",
        ],
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "root",
        nargs="?",
        default="demo/benchmark-incremental",
        help="directory for generated synthetic media, caches and reports",
    )
    parser.add_argument(
        "--warm-samples",
        type=int,
        default=20,
        help="warm samples for proxy seek, loop readiness and title reuse",
    )
    parser.add_argument(
        "--full-samples",
        type=int,
        default=3,
        help="full rebuild samples for title revision speedup",
    )
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--summary", type=Path, default=None)
    args = parser.parse_args(argv)
    root = Path(args.root)
    report = benchmark(
        root,
        warm_samples=args.warm_samples,
        full_samples=args.full_samples,
    )
    json_path = args.json.resolve() if args.json else root / "report.json"
    summary_path = args.summary.resolve() if args.summary else root / "report.txt"
    json_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
    summary = _summary_text(report)
    summary_path.write_text(summary + "\n", encoding="utf8")
    print(summary)
    print(f"\nJSON report: {json_path}")
    print(f"Summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
