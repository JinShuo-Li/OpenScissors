"""Benchmark the synthetic Waterline revision fixture and verify its invariants.

All reported numbers come from the locally generated synthetic twin. The real
Waterline film remains an external reference only and is never downloaded.

Run:

    python examples/benchmark_revision.py demo/revision --samples 20
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import resource
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from openscissors import FrameRange, cost, edit
from openscissors.media import render
from openscissors.sound import gain_db_at
from openscissors.store import Store
from openscissors.video import frames, region_spec

sys.path.insert(0, str(Path(__file__).resolve().parent))
import revision_fixture as rf  # noqa: E402

SCHEMA = "openscissors.revision-benchmark/1"
FIRST_FRAME = 768
LOOP_WINDOW = FrameRange(start=768, end=828)
AAC_FRAME_SAMPLES = 1024
GAIN_SEGMENTS = ((26, 28), (29, 31))


def _rounded(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _directory_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _clip(project, track_id: str, clip_id: str):
    track = next(track for track in project.sequence("main").tracks if track.id == track_id)
    return next(clip for clip in track.clips if clip.id == clip_id)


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
        "ffprobe": _command_line(["ffprobe", "-version"]),
    }


def _peak_rss_kib() -> int:
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return value // 1024 if sys.platform == "darwin" else value


def _children_peak_rss_kib() -> int:
    value = int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    return value // 1024 if sys.platform == "darwin" else value


def _prepare_root(directory: Path | str) -> Path:
    root = Path(directory).resolve()
    repository = Path(__file__).resolve().parent.parent
    if root == repository or (root / ".git").exists():
        raise ValueError("Choose an output directory outside the repository")
    root.mkdir(parents=True, exist_ok=True)
    for name in (".osc", "exports"):
        path = root / name
        if path.exists():
            shutil.rmtree(path)
    for name in (
        "report.json",
        "report.txt",
        ".benchmark-state.osc.json",
        ".benchmark-state.osc.json.lock",
    ):
        (root / name).unlink(missing_ok=True)
    return root


def _clear_preview_cache(root: Path) -> None:
    cache = root / ".osc" / "frames"
    if cache.exists():
        shutil.rmtree(cache)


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
        "samples_ms": [_rounded(value, 3) for value in samples],
    }


def _preview_first_frame(
    project, root: Path, number: int
) -> tuple[bytes, float, dict[str, int]]:
    stats: dict[str, int] = {}
    window = FrameRange(start=number, end=number + 1)
    stream = frames(project, project.sequence("main"), window, root, preview=True, stats=stats)
    started = time.perf_counter()
    frame = next(stream)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    for _ in stream:
        pass
    if stats.get("hits", 0) + stats.get("misses", 0) != 1:
        raise RuntimeError(f"Unexpected preview statistics for one frame: {stats}")
    return frame, elapsed_ms, {"hits": int(stats["hits"]), "misses": int(stats["misses"])}


def _render_loop(project, root: Path, output: Path) -> tuple[float, dict[str, int]]:
    stats: dict[str, int] = {}
    started = time.perf_counter()
    render(
        project,
        "main",
        output,
        root=root,
        window=LOOP_WINDOW,
        preview=True,
        stats=stats,
        segmented=False,
        overwrite=True,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return elapsed_ms, {"hits": int(stats["hits"]), "misses": int(stats["misses"])}


def _work_profile(project, window: FrameRange, root: Path) -> dict[str, Any]:
    sequence = project.sequence("main")
    step = max(1, round(float(sequence.fps) * 2))
    regions = []
    for start in range(window.start // step * step, window.end, step):
        region = FrameRange(
            start=max(start, window.start),
            end=min(start + step, window.end),
        )
        layers, _, _ = region_spec(project, sequence, region, root, preview=True)
        reads = 0
        for number in range(region.start, region.end):
            for group in layers:
                for clip in group:
                    if clip.enabled and clip.span.start <= number < clip.span.end:
                        if project.asset(clip.asset).kind == "media":
                            reads += 1
        regions.append(
            {
                "span": [region.start, region.end],
                "frames": region.length,
                "media_frame_reads": reads,
            }
        )
    return {
        "window": [window.start, window.end],
        "frames": window.length,
        "region_count": len(regions),
        "regions": regions,
        "media_frame_reads_per_full_recomposite": sum(
            region["media_frame_reads"] for region in regions
        ),
    }


def _work_for_stats(profile: dict[str, Any], stats: dict[str, int]) -> dict[str, int]:
    count = profile["region_count"]
    if stats["misses"] == count and stats["hits"] == 0:
        return {
            "recomposited_frames": profile["frames"],
            "reused_frames": 0,
            "decoded_source_frames": profile["media_frame_reads_per_full_recomposite"],
        }
    if stats["hits"] == count and stats["misses"] == 0:
        return {
            "recomposited_frames": 0,
            "reused_frames": profile["frames"],
            "decoded_source_frames": 0,
        }
    raise RuntimeError(f"Unexpected cache stats {stats} for {count} preview regions")


def _one_run_work(profile: dict[str, Any], stats: dict[str, int]) -> dict[str, int]:
    return {
        "samples": 1,
        "cache_hits": stats["hits"],
        "cache_misses": stats["misses"],
        **_work_for_stats(profile, stats),
    }


def _aggregate_work(profile: dict[str, Any], runs: list[dict[str, int]]) -> dict[str, int]:
    totals = {
        "samples": len(runs),
        "cache_hits": 0,
        "cache_misses": 0,
        "recomposited_frames": 0,
        "reused_frames": 0,
        "decoded_source_frames": 0,
    }
    for stats in runs:
        counts = _work_for_stats(profile, stats)
        totals["cache_hits"] += stats["hits"]
        totals["cache_misses"] += stats["misses"]
        for key in ("recomposited_frames", "reused_frames", "decoded_source_frames"):
            totals[key] += counts[key]
    return totals


def _measure_first_frame(projects: dict[str, Any], root: Path, samples: int) -> dict[str, Any]:
    original = projects["original"]
    repair = projects["repair"]
    window = FrameRange(start=FIRST_FRAME, end=FIRST_FRAME + 1)
    profile = _work_profile(repair, window, root)

    _clear_preview_cache(root)
    original_frame, _, original_stats = _preview_first_frame(original, root, FIRST_FRAME)
    if original_stats != {"hits": 0, "misses": 1}:
        raise RuntimeError(f"Unexpected original preview stats: {original_stats}")
    _clear_preview_cache(root)
    reference, _, reference_stats = _preview_first_frame(repair, root, FIRST_FRAME)
    if reference_stats != {"hits": 0, "misses": 1}:
        raise RuntimeError(f"Unexpected repair reference stats: {reference_stats}")
    if reference == original_frame:
        raise RuntimeError("Repair preview frame did not differ from the original revision")

    _clear_preview_cache(root)
    cold_frame, cold_ms, cold_stats = _preview_first_frame(repair, root, FIRST_FRAME)
    if cold_stats != {"hits": 0, "misses": 1} or cold_frame != reference:
        raise RuntimeError("Cold preview frame failed validation")

    enabled_times: list[float] = []
    enabled_stats: list[dict[str, int]] = []
    for _ in range(samples):
        frame, elapsed_ms, stats = _preview_first_frame(repair, root, FIRST_FRAME)
        if stats != {"hits": 1, "misses": 0} or frame != reference:
            raise RuntimeError(f"Warm reuse-enabled frame failed: {stats}")
        enabled_times.append(elapsed_ms)
        enabled_stats.append(stats)

    disabled_times: list[float] = []
    disabled_stats: list[dict[str, int]] = []
    for _ in range(samples):
        _clear_preview_cache(root)
        frame, elapsed_ms, stats = _preview_first_frame(repair, root, FIRST_FRAME)
        if stats != {"hits": 0, "misses": 1} or frame != reference:
            raise RuntimeError(f"Warm reuse-disabled frame failed: {stats}")
        disabled_times.append(elapsed_ms)
        disabled_stats.append(stats)

    return {
        "description": "Time to first correct preview frame (repair frame 768)",
        "project": "repair",
        "frame": FIRST_FRAME,
        "window": [FIRST_FRAME, FIRST_FRAME + 1],
        "preview": True,
        "proxy_resolution": list(rf.PROXY_SIZE),
        "validation": {
            "matches_fresh_preview_reference": True,
            "differs_from_original_revision_frame": True,
            "reference_stats": reference_stats,
            "original_frame_stats": original_stats,
        },
        "cold": {"ms": _rounded(cold_ms), "stats": cold_stats},
        "warm_reuse_enabled": {
            **_timing(enabled_times),
            "frames_validated": samples,
            "stats_per_run": {"hits": 1, "misses": 0},
        },
        "warm_reuse_disabled": {
            **_timing(disabled_times),
            "frames_validated": samples,
            "stats_per_run": {"hits": 0, "misses": 1},
            "cache_cleared_before_each_run": True,
        },
        "work": {
            "profile": profile,
            "cold": _one_run_work(profile, cold_stats),
            "warm_reuse_enabled_totals": _aggregate_work(profile, enabled_stats),
            "warm_reuse_disabled_totals": _aggregate_work(profile, disabled_stats),
        },
    }


def _probe_output(path: Path, *, expected_frames: int, expected_seconds: float) -> dict[str, Any]:
    executable = shutil.which("ffprobe")
    if not executable:
        raise RuntimeError("ffprobe is required")
    result = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-count_frames",
            "-show_entries",
            (
                "stream=codec_type,codec_name,width,height,avg_frame_rate,"
                "nb_read_frames,sample_rate,channels,duration"
            ),
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"ffprobe failed: {result.stderr.strip()[-1000:]}")
    streams = json.loads(result.stdout).get("streams") or []
    video = next((stream for stream in streams if stream["codec_type"] == "video"), None)
    audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
    if video is None or audio is None:
        raise RuntimeError(f"Missing video or audio stream in {path}")
    summary = {
        "video": {
            "codec": video["codec_name"],
            "width": int(video["width"]),
            "height": int(video["height"]),
            "fps": video["avg_frame_rate"],
            "frames": int(video["nb_read_frames"]),
            "duration": float(video["duration"]),
        },
        "audio": {
            "codec": audio["codec_name"],
            "sample_rate": int(audio["sample_rate"]),
            "channels": int(audio["channels"]),
            "duration": float(audio["duration"]),
        },
    }
    checks = [
        summary["video"]["codec"] == "h264",
        summary["video"]["width"] == rf.WIDTH,
        summary["video"]["height"] == rf.HEIGHT,
        summary["video"]["fps"] == "30/1",
        summary["video"]["frames"] == expected_frames,
        abs(summary["video"]["duration"] - expected_seconds) <= 1e-3,
        summary["audio"]["codec"] == "aac",
        summary["audio"]["sample_rate"] == rf.SAMPLE_RATE,
        summary["audio"]["channels"] == 2,
        abs(summary["audio"]["duration"] - expected_seconds) <= 1e-3,
    ]
    if not all(checks):
        raise RuntimeError(f"Output probe invariant failed for {path}: {summary}")
    return summary


def _decode_pcm(path: Path) -> tuple[np.ndarray, str]:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("FFmpeg is required")
    result = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-f",
            "f32le",
            "-ac",
            "2",
            "-ar",
            str(rf.SAMPLE_RATE),
            "-",
        ],
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"PCM decode failed: {result.stderr.decode(errors='replace')[-1000:]}")
    pcm = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, 2)
    return pcm, hashlib.sha256(result.stdout).hexdigest()


def _rms_db(samples: np.ndarray) -> float:
    mean_square = float(np.mean(np.square(samples, dtype=np.float64)))
    if mean_square <= 0:
        return -120.0
    return 20.0 * math.log10(math.sqrt(mean_square))


def _measure_loop(projects: dict[str, Any], root: Path, samples: int) -> tuple[dict[str, Any], np.ndarray]:
    repair = projects["repair"]
    output = root / "exports" / "loop-repair.mp4"
    profile = _work_profile(repair, LOOP_WINDOW, root)
    expected_loop_samples = LOOP_WINDOW.length * rf.SAMPLE_RATE // rf.FPS
    padded_loop_samples = math.ceil(expected_loop_samples / AAC_FRAME_SAMPLES) * AAC_FRAME_SAMPLES

    _clear_preview_cache(root)
    cold_ms, cold_stats = _render_loop(repair, root, output)
    if cold_stats != {"hits": 0, "misses": 2}:
        raise RuntimeError(f"Unexpected cold loop stats: {cold_stats}")
    validation = _probe_output(
        output,
        expected_frames=LOOP_WINDOW.length,
        expected_seconds=LOOP_WINDOW.length / rf.FPS,
    )
    loop_pcm, loop_pcm_sha256 = _decode_pcm(output)
    if len(loop_pcm) != padded_loop_samples:
        raise RuntimeError(
            f"Loop preview decoded {len(loop_pcm)} PCM samples, expected {padded_loop_samples}"
        )
    validation.update(
        {
            "decoded_samples": int(len(loop_pcm)),
            "expected_window_samples": expected_loop_samples,
            "aac_frame_samples": AAC_FRAME_SAMPLES,
            "decoded_samples_padded_to_frame": padded_loop_samples,
            "decoded_pcm_sha256": loop_pcm_sha256,
            "passed": True,
        }
    )

    enabled_times: list[float] = []
    enabled_stats: list[dict[str, int]] = []
    for _ in range(samples):
        elapsed_ms, stats = _render_loop(repair, root, output)
        if stats != {"hits": 2, "misses": 0}:
            raise RuntimeError(f"Warm reuse-enabled loop stats: {stats}")
        enabled_times.append(elapsed_ms)
        enabled_stats.append(stats)

    disabled_times: list[float] = []
    disabled_stats: list[dict[str, int]] = []
    for _ in range(samples):
        _clear_preview_cache(root)
        elapsed_ms, stats = _render_loop(repair, root, output)
        if stats != {"hits": 0, "misses": 2}:
            raise RuntimeError(f"Warm reuse-disabled loop stats: {stats}")
        disabled_times.append(elapsed_ms)
        disabled_stats.append(stats)

    report = {
        "description": "Two-second changed-loop preview readiness (repair frames 768-828)",
        "project": "repair",
        "window": [LOOP_WINDOW.start, LOOP_WINDOW.end],
        "frames": LOOP_WINDOW.length,
        "seconds": LOOP_WINDOW.length / rf.FPS,
        "preview": True,
        "proxy_resolution": list(rf.PROXY_SIZE),
        "output": "exports/loop-repair.mp4",
        "cold": {"ms": _rounded(cold_ms), "stats": cold_stats},
        "warm_reuse_enabled": {
            **_timing(enabled_times),
            "stats_per_run": {"hits": 2, "misses": 0},
        },
        "warm_reuse_disabled": {
            **_timing(disabled_times),
            "stats_per_run": {"hits": 0, "misses": 2},
            "cache_cleared_before_each_run": True,
        },
        "validation": validation,
        "work": {
            "profile": profile,
            "cold": _one_run_work(profile, cold_stats),
            "warm_reuse_enabled_totals": _aggregate_work(profile, enabled_stats),
            "warm_reuse_disabled_totals": _aggregate_work(profile, disabled_stats),
        },
    }
    return report, loop_pcm


def _run_exports(
    projects: dict[str, Any], root: Path
) -> tuple[dict[str, Any], dict[str, np.ndarray]]:
    results: dict[str, Any] = {}
    pcms: dict[str, np.ndarray] = {}
    for name in rf.REVISION_NAMES:
        path = root / "exports" / f"{name}.mp4"
        started = time.perf_counter()
        render(projects[name], "main", path, root=root, segmented=False, overwrite=True)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        probe = _probe_output(path, expected_frames=rf.FRAMES, expected_seconds=rf.SECONDS)
        pcm, pcm_hash = _decode_pcm(path)
        if len(pcm) != rf.SAMPLES:
            raise RuntimeError(f"Export {name} decoded {len(pcm)} samples, expected {rf.SAMPLES}")
        pcms[name] = pcm
        results[name] = {
            "file": f"exports/{name}.mp4",
            "ms": _rounded(elapsed_ms),
            "bytes": path.stat().st_size,
            "file_sha256": _file_sha256(path),
            "probe": probe,
            "decoded_samples": int(len(pcm)),
            "pcm_sha256": pcm_hash,
        }
    original_hash = results["original"]["file_sha256"]
    for entry in results.values():
        entry["matches_original_export_file"] = entry["file_sha256"] == original_hash
    if not results["noop"]["matches_original_export_file"]:
        raise RuntimeError("No-op export differs from the original export")
    return results, pcms


def _pcm_checks(
    pcms: dict[str, np.ndarray],
    projects: dict[str, Any],
    loop_pcm: np.ndarray,
) -> dict[str, Any]:
    original_pcm = pcms["original"]
    original_hash = hashlib.sha256(original_pcm.tobytes()).hexdigest()
    exports = {}
    for name in rf.REVISION_NAMES:
        pcm = pcms[name]
        digest = hashlib.sha256(pcm.tobytes()).hexdigest()
        matches = bool(np.array_equal(pcm, original_pcm))
        if name in ("original", "repair", "brush-title", "noop") and not matches:
            raise RuntimeError(f"Decoded PCM changed unexpectedly for {name}")
        if name == "audio-only" and matches:
            raise RuntimeError("Audio-only revision decoded to unchanged PCM")
        exports[name] = {
            "decoded_samples": int(len(pcm)),
            "decoded_sample_rate": rf.SAMPLE_RATE,
            "channels": int(pcm.shape[1]),
            "pcm_sha256": digest,
            "matches_original_pcm": matches if name != "original" else True,
            "reference_pcm_sha256": original_hash,
        }

    original_mix = _clip(projects["original"], "Score", "score").mix
    audio_mix = _clip(projects["audio-only"], "Score", "score").mix
    gain_deltas = []
    for start_seconds, end_seconds in GAIN_SEGMENTS:
        start = start_seconds * rf.SAMPLE_RATE
        end = end_seconds * rf.SAMPLE_RATE
        measured = _rms_db(pcms["audio-only"][start:end]) - _rms_db(original_pcm[start:end])
        midpoint = (start + end) // 2
        expected = gain_db_at(
            audio_mix.gain_keys, midpoint, rf.SAMPLE_RATE
        ) - gain_db_at(original_mix.gain_keys, midpoint, rf.SAMPLE_RATE)
        within = abs(measured - expected) <= 0.1
        if not within:
            raise RuntimeError(
                f"Audio-only gain delta mismatch at {start_seconds}-{end_seconds}s: "
                f"measured {measured:.3f} dB, expected {expected:.3f} dB"
            )
        gain_deltas.append(
            {
                "seconds": [start_seconds, end_seconds],
                "measured_gain_delta_db": _rounded(measured, 3),
                "expected_gain_delta_db": _rounded(expected, 3),
                "within_tolerance": within,
            }
        )

    expected_loop_samples = LOOP_WINDOW.length * rf.SAMPLE_RATE // rf.FPS
    window_start = LOOP_WINDOW.start * rf.SAMPLE_RATE // rf.FPS
    reference = pcms["repair"][window_start : window_start + expected_loop_samples]
    head = loop_pcm[:expected_loop_samples]
    correlation = float(np.corrcoef(head[:, 0], reference[:, 0])[0, 1])
    if correlation <= 0.99:
        raise RuntimeError(f"Loop preview PCM alignment correlation too low: {correlation}")
    return {
        "expected_samples": rf.SAMPLES,
        "sample_rate": rf.SAMPLE_RATE,
        "channels": 2,
        "aac_frame_samples": AAC_FRAME_SAMPLES,
        "codec_delay_handling": (
            "Decoded with FFmpeg default MP4 edit-list handling: leading AAC priming is "
            "trimmed by the container; full exports are an exact 1,500 AAC frames at "
            "1,536,000 samples, while a 60-frame preview loop rounds to 94 AAC frames "
            "(96,256 decoded samples for 96,000 nominal samples) and aligns at offset 0."
        ),
        "exports": exports,
        "audio_only_gain_deltas": gain_deltas,
        "preview_loop": {
            "expected_window_samples": expected_loop_samples,
            "decoded_samples": int(len(loop_pcm)),
            "decoded_samples_padded_to_frame": math.ceil(
                expected_loop_samples / AAC_FRAME_SAMPLES
            )
            * AAC_FRAME_SAMPLES,
            "aligns_with_full_export_offset": 0,
            "correlation_with_full_export_window": _rounded(correlation, 5),
            "passed": True,
        },
        "passed": True,
    }


def _compare_preencode(projects: dict[str, Any], root: Path) -> dict[str, Any]:
    names = rf.REVISION_NAMES
    window = FrameRange(start=0, end=rf.FRAMES)
    streams = [
        frames(projects[name], projects[name].sequence("main"), window, root, preview=False)
        for name in names
    ]
    changed: dict[str, list[int]] = {name: [] for name in names if name != "original"}
    original_index = names.index("original")
    compared = 0
    started = time.perf_counter()
    for index, bundle in enumerate(zip(*streams, strict=True)):
        original_frame = bundle[original_index]
        for position, name in enumerate(names):
            if name == "original":
                continue
            if bundle[position] != original_frame:
                changed[name].append(index)
        compared += 1
    elapsed = time.perf_counter() - started
    if compared != rf.FRAMES:
        raise RuntimeError(f"Compared {compared} frames, expected {rf.FRAMES}")

    comparisons: dict[str, Any] = {}
    for name in names:
        if name == "original":
            continue
        windows = [list(span) for span in rf.DEPENDENCY_WINDOWS[name]["video"]]
        frames_changed = changed[name]
        outside = [n for n in frames_changed if not rf.frame_in_windows(n, windows)]
        by_window = [
            {
                "window": span,
                "changed_frames": sum(1 for n in frames_changed if span[0] <= n < span[1]),
            }
            for span in windows
        ]
        if windows:
            passed = (
                not outside
                and bool(frames_changed)
                and all(item["changed_frames"] > 0 for item in by_window)
            )
        else:
            passed = not frames_changed
        if not passed:
            raise RuntimeError(
                f"Pre-encode frame comparison failed for {name}: "
                f"changed={len(frames_changed)}, outside={outside[:10]}, by_window={by_window}"
            )
        comparisons[name] = {
            "declared_windows": windows,
            "changed_frames": len(frames_changed),
            "changed_frames_by_window": by_window,
            "outside_windows_mismatch_frames": outside[:20],
            "outside_windows_equal": not outside,
            "passed": passed,
        }
    return {
        "preview": False,
        "resolution": [rf.WIDTH, rf.HEIGHT],
        "frames_compared": compared,
        "seconds": _rounded(elapsed, 2),
        "comparisons": comparisons,
        "outside_windows_equal": all(
            entry["outside_windows_equal"] for entry in comparisons.values()
        ),
        "passed": True,
    }


def _change_reports(root: Path, projects: dict[str, Any]) -> dict[str, Any]:
    original = projects["original"]
    reports = {}
    for name in rf.REVISION_NAMES:
        report = cost.change_report(original, projects[name], root)
        reports[name] = {
            "changed": report["changed"],
            "video_changed_spans": report["video"]["changed_spans"],
            "video_changed_frames": report["video"]["changed_frames"],
            "video_cache": report["video"]["cache"],
            "captions_changed": report["captions"]["changed"],
            "audio_changed": report["audio"]["changed"],
            "audio_reencode_frames": report["audio"]["reencode_frames"],
            "delivery_requires_encode": report["delivery"]["requires_encode"],
        }
    return reports


def _model_checks(root: Path, projects: dict[str, Any]) -> dict[str, Any]:
    original = projects["original"]
    overridden = edit.apply(original, *rf.manual_override_operations(), root=root)
    if rf.override_mismatches(overridden):
        raise RuntimeError("Manual overrides were not applied")
    mismatches: dict[str, Any] = {}
    for name in rf.REVISION_NAMES:
        revised = edit.apply(
            overridden, *rf.revision_operations(root, name), root=root
        )
        entry = {
            "override_mismatches": rf.override_mismatches(revised),
            "unrelated_track_mismatches": rf.unrelated_track_mismatches(
                overridden, revised, rf.REVISION_CHANGED_TRACKS[name]
            ),
            "source_identity_mismatches": rf.source_identity_mismatches(
                overridden,
                revised,
                allowed_added=rf.REVISION_ADDED_ASSETS[name],
            ),
            "boundary_mismatches": rf.boundary_mismatches(overridden, revised),
        }
        if any(entry.values()):
            raise RuntimeError(f"Preservation check failed for {name}: {entry}")
        mismatches[name] = entry
    return {
        "manual_override_operations": {"Visual": 2},
        "revisions_checked": list(rf.REVISION_NAMES),
        "mismatches": mismatches,
        "passed": True,
    }


def _undo_redo_check(root: Path, projects: dict[str, Any]) -> dict[str, Any]:
    state_path = root / ".benchmark-state.osc.json"
    lock_path = Path(str(state_path) + ".lock")
    state_path.unlink(missing_ok=True)
    lock_path.unlink(missing_ok=True)
    try:
        store = Store(state_path)
        steps: list[dict[str, Any]] = []
        created = store.create(projects["original"])
        if created.revision != 0:
            raise RuntimeError("Fresh store revision is not zero")
        overridden = store.commit(*rf.manual_override_operations())
        if overridden.revision != 1 or rf.override_mismatches(overridden):
            raise RuntimeError("Manual overrides did not commit cleanly")
        steps.append(
            {
                "action": "commit manual overrides",
                "revision": overridden.revision,
                "overrides_preserved": True,
            }
        )
        repaired = store.commit(*rf.revision_operations(root, "repair"))
        if (
            repaired.revision != 2
            or rf.override_mismatches(repaired)
            or not any(
                clip.id == "repair-patch"
                for track in repaired.sequence("main").tracks
                if track.id == "Repair"
                for clip in track.clips
            )
        ):
            raise RuntimeError("Repair commit failed preservation checks")
        steps.append(
            {
                "action": "commit repair",
                "revision": repaired.revision,
                "overrides_preserved": True,
                "repair_patch_present": True,
            }
        )
        brushed = store.commit(*rf.revision_operations(root, "brush-title"))
        if (
            brushed.revision != 3
            or rf.override_mismatches(brushed)
            or _clip(brushed, "Brush", "brush-opening").asset != "title-brush"
        ):
            raise RuntimeError("Brush title commit failed preservation checks")
        steps.append(
            {
                "action": "commit brush-title",
                "revision": brushed.revision,
                "overrides_preserved": True,
                "brush_asset": "title-brush",
            }
        )
        before_noop = store.document()
        same = store.commit()
        after_noop = store.document()
        if (
            same.revision != 3
            or after_noop.current != before_noop.current
            or after_noop.undo != before_noop.undo
            or after_noop.redo != before_noop.redo
        ):
            raise RuntimeError("No-op commit changed the document or history")
        steps.append(
            {
                "action": "noop commit",
                "revision": same.revision,
                "changed": False,
                "history_unchanged": True,
            }
        )
        undo_brush = store.undo()
        if (
            undo_brush.revision != 4
            or _clip(undo_brush, "Brush", "brush-opening").asset != "title-art"
            or not any(
                clip.id == "repair-patch"
                for track in undo_brush.sequence("main").tracks
                if track.id == "Repair"
                for clip in track.clips
            )
            or rf.override_mismatches(undo_brush)
        ):
            raise RuntimeError("First undo failed preservation checks")
        steps.append(
            {
                "action": "undo brush-title",
                "revision": undo_brush.revision,
                "overrides_preserved": True,
                "brush_asset": "title-art",
                "repair_patch_present": True,
            }
        )
        undo_repair = store.undo()
        if (
            undo_repair.revision != 5
            or rf.override_mismatches(undo_repair)
            or next(t for t in undo_repair.sequence("main").tracks if t.id == "Repair").clips
        ):
            raise RuntimeError("Second undo failed preservation checks")
        steps.append(
            {
                "action": "undo repair",
                "revision": undo_repair.revision,
                "overrides_preserved": True,
                "repair_patch_present": False,
            }
        )
        redo_repair = store.redo()
        if (
            redo_repair.revision != 6
            or rf.override_mismatches(redo_repair)
            or not any(
                clip.id == "repair-patch"
                for track in redo_repair.sequence("main").tracks
                if track.id == "Repair"
                for clip in track.clips
            )
        ):
            raise RuntimeError("First redo failed preservation checks")
        steps.append(
            {
                "action": "redo repair",
                "revision": redo_repair.revision,
                "overrides_preserved": True,
                "repair_patch_present": True,
            }
        )
        redo_brush = store.redo()
        if (
            redo_brush.revision != 7
            or rf.override_mismatches(redo_brush)
            or _clip(redo_brush, "Brush", "brush-opening").asset != "title-brush"
        ):
            raise RuntimeError("Second redo failed preservation checks")
        steps.append(
            {
                "action": "redo brush-title",
                "revision": redo_brush.revision,
                "overrides_preserved": True,
                "brush_asset": "title-brush",
            }
        )
        return {
            "passed": True,
            "final_revision": redo_brush.revision,
            "steps": steps,
        }
    finally:
        state_path.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)


def _operations_by_revision(root: Path) -> dict[str, dict[str, int]]:
    result = {}
    for name in rf.REVISION_NAMES:
        counts = Counter(
            type(operation).__name__ for operation in rf.revision_operations(root, name)
        )
        result[name] = dict(sorted(counts.items()))
    return result


def _summary_text(report: dict[str, Any]) -> str:
    fixture = report["fixture"]
    timing = report["timings"]
    first = timing["first_correct_frame"]
    loop = timing["loop_readiness"]
    environment = report["environment"]
    disk = report["disk"]
    memory = report["memory"]
    calls = report["agent_tool_calls"]
    validation = loop["validation"]
    lines = [
        "OpenScissors revision benchmark (SYNTHETIC Waterline twin)",
        "=" * 64,
        (
            f"Fixture: {fixture['id']} — {rf.WIDTH}x{rf.HEIGHT} @ {rf.FPS} fps, "
            f"{rf.FRAMES} frames, {rf.SAMPLE_RATE} Hz stereo, {rf.SAMPLES} samples"
        ),
        (
            "Codecs: source H.264 CRF 20 / PCM WAV; proxy 320x180 H.264 CRF 26; "
            "preview H.264 veryfast + AAC; export H.264 medium + AAC"
        ),
        (
            f"Host: {environment['system']} {environment['release']} "
            f"({environment['machine']}), {environment['cpu_count']} logical CPUs, "
            f"Python {environment['python']}"
        ),
        f"Processor: {environment['processor']}",
        f"FFmpeg: {environment['ffmpeg']}",
        (
            f"Run counts: {report['run_counts']['warm_samples']} warm samples per mode, "
            f"cold runs: 1 per target, reuse modes: enabled + disabled"
        ),
        (
            "NOTE: all measurements below are synthetic-fixture results; the real "
            "Waterline film is an external fingerprint only and was not measured."
        ),
        "",
        "Time to first correct frame (repair frame 768, preview proxy):",
        f"  cold: {first['cold']['ms']:.2f} ms (misses {first['cold']['stats']['misses']})",
        (
            f"  warm reuse enabled: p50 {first['warm_reuse_enabled']['p50_ms']:.2f} ms, "
            f"p95 {first['warm_reuse_enabled']['p95_ms']:.2f} ms "
            f"(hits {first['warm_reuse_enabled']['stats_per_run']['hits']}/run)"
        ),
        (
            f"  warm reuse disabled: p50 {first['warm_reuse_disabled']['p50_ms']:.2f} ms, "
            f"p95 {first['warm_reuse_disabled']['p95_ms']:.2f} ms "
            f"(misses {first['warm_reuse_disabled']['stats_per_run']['misses']}/run)"
        ),
        (
            f"  work: cold recomposited {first['work']['cold']['recomposited_frames']} "
            f"frame / {first['work']['cold']['decoded_source_frames']} source reads; "
            f"warm enabled reused "
            f"{first['work']['warm_reuse_enabled_totals']['reused_frames']} frames; "
            f"disabled recomposited "
            f"{first['work']['warm_reuse_disabled_totals']['recomposited_frames']} frames"
        ),
        "",
        (
            f"Loop readiness (repair [{loop['window'][0]}, {loop['window'][1]}), "
            f"{loop['frames']} frames / {loop['seconds']:.0f} s preview):"
        ),
        f"  cold: {loop['cold']['ms']:.2f} ms (misses {loop['cold']['stats']['misses']})",
        (
            f"  warm reuse enabled: p50 {loop['warm_reuse_enabled']['p50_ms']:.2f} ms, "
            f"p95 {loop['warm_reuse_enabled']['p95_ms']:.2f} ms "
            f"(hits {loop['warm_reuse_enabled']['stats_per_run']['hits']}/run)"
        ),
        (
            f"  warm reuse disabled: p50 {loop['warm_reuse_disabled']['p50_ms']:.2f} ms, "
            f"p95 {loop['warm_reuse_disabled']['p95_ms']:.2f} ms "
            f"(misses {loop['warm_reuse_disabled']['stats_per_run']['misses']}/run)"
        ),
        (
            f"  work: cold recomposited {loop['work']['cold']['recomposited_frames']} "
            f"frames / {loop['work']['cold']['decoded_source_frames']} source reads; "
            f"warm enabled reused "
            f"{loop['work']['warm_reuse_enabled_totals']['reused_frames']} frames; "
            f"disabled recomposited "
            f"{loop['work']['warm_reuse_disabled_totals']['recomposited_frames']} frames"
        ),
        (
            f"  decoded loop: {validation['decoded_samples']} samples "
            f"(nominal {validation['expected_window_samples']}, padded to "
            f"{validation['aac_frame_samples']}-sample AAC frame), "
            f"{validation['video']['frames']} video frames"
        ),
        "",
        "Final exports (full timeline, segmented=False, H.264 medium + AAC):",
    ]
    for name in rf.REVISION_NAMES:
        entry = report["exports"][name]
        lines.append(
            f"  {name}: {entry['ms']:.2f} ms, {entry['bytes']} bytes, "
            f"{entry['decoded_samples']} decoded PCM samples"
        )
    lines.extend(
        [
            "",
            (
                f"Peak RSS: {memory['peak_rss_kib']} KiB "
                f"({memory['peak_rss_mib']:.1f} MiB); children peak: "
                f"{memory['children_peak_rss_kib']} KiB"
            ),
            (
                f"Disk: media {disk['media_bytes']} B, projects "
                f"{disk['project_documents_bytes']} B, preview cache "
                f"{disk['preview_cache_bytes']} B, exports {disk['exports_bytes']} B, "
                f"working total {disk['working_bytes_total']} B"
            ),
            (
                f"Structured agent-equivalent operations: "
                f"{calls['operations_total']} revision edit operations "
                f"({calls['operations_by_revision']}), "
                f"{calls['measurement_requests_total']} measurement requests"
            ),
            (
                "Invariants: PASS — 960 frames; 1,536,000 samples; original timeline "
                "boundaries preserved; pre-encode frames outside dependency windows "
                "identical; decoded PCM aligned; manual overrides, unrelated tracks, "
                "source identities and undo/redo preserved."
            ),
        ]
    )
    return "\n".join(lines)


def benchmark(directory: Path | str, *, samples: int = 20) -> dict[str, Any]:
    """Run the synthetic revision benchmark and return its measured report."""
    if samples < 20:
        raise ValueError("At least 20 warm samples are required for p50 and p95")
    root = _prepare_root(directory)
    fixture_report = rf.save_revisions(root, force=True)
    projects = {name: rf.load_revision(root, name) for name in rf.REVISION_NAMES}
    (root / "exports").mkdir(parents=True, exist_ok=True)

    change_reports = _change_reports(root, projects)
    first_frame = _measure_first_frame(projects, root, samples)
    loop, loop_pcm = _measure_loop(projects, root, samples)
    preview_cache_bytes = _directory_bytes(root / ".osc" / "frames")
    rss_after_previews = _peak_rss_kib()

    exports, pcms = _run_exports(projects, root)
    pcm_checks = _pcm_checks(pcms, projects, loop_pcm)
    rss_after_exports = _peak_rss_kib()

    pre_encode = _compare_preencode(projects, root)
    rss_end = _peak_rss_kib()
    model_checks = _model_checks(root, projects)
    undo_redo = _undo_redo_check(root, projects)

    original = projects["original"]
    boundary_by_revision = {
        name: rf.boundary_mismatches(original, projects[name]) for name in rf.REVISION_NAMES
    }
    if any(boundary_by_revision.values()):
        raise RuntimeError(f"Timeline boundary mismatch: {boundary_by_revision}")
    frames_observed = {
        name: projects[name].sequence("main").duration_frames for name in rf.REVISION_NAMES
    }
    samples_at_end = {
        name: projects[name].sequence("main").sample_at(frames_observed[name])
        for name in rf.REVISION_NAMES
    }
    if any(value != rf.FRAMES for value in frames_observed.values()):
        raise RuntimeError(f"Frame invariant failed: {frames_observed}")
    if any(value != rf.SAMPLES for value in samples_at_end.values()):
        raise RuntimeError(f"Sample invariant failed: {samples_at_end}")

    disk = {
        "media_bytes": _directory_bytes(root / "media"),
        "project_documents_bytes": sum(
            path.stat().st_size for path in sorted(root.glob("*.osc.json"))
        ),
        "preview_cache_bytes": preview_cache_bytes,
        "exports_bytes": _directory_bytes(root / "exports"),
        "exports": {
            path.name: path.stat().st_size
            for path in sorted((root / "exports").iterdir())
            if path.is_file()
        },
        "working_bytes_total": sum(
            path.stat().st_size
            for path in root.rglob("*")
            if path.is_file() and path.name not in ("report.json", "report.txt")
        ),
    }
    operations_by_revision = _operations_by_revision(root)
    operations_total = sum(
        sum(counts.values()) for counts in operations_by_revision.values()
    )
    measurement = {
        "project_loads": len(rf.REVISION_NAMES),
        "change_reports": len(rf.REVISION_NAMES),
        "first_frame_preview_requests": 3 + 2 * samples,
        "loop_preview_renders": 1 + 2 * samples,
        "full_exports": len(rf.REVISION_NAMES),
        "pre_encode_frame_streams": len(rf.REVISION_NAMES),
        "pcm_decodes": len(rf.REVISION_NAMES) + 1,
        "ffprobe_inspections": len(rf.REVISION_NAMES) + 1,
        "undo_steps": 2,
        "redo_steps": 2,
        "noop_commits": 1,
    }
    memory = {
        "unit": "KiB",
        "peak_rss_kib": max(rss_after_previews, rss_after_exports, rss_end),
        "peak_rss_mib": _rounded(max(rss_after_previews, rss_after_exports, rss_end) / 1024, 1),
        "peak_rss_kib_after_previews": rss_after_previews,
        "peak_rss_kib_after_exports": rss_after_exports,
        "children_peak_rss_kib": _children_peak_rss_kib(),
    }
    report = {
        "schema": SCHEMA,
        "label": "synthetic",
        "fixture": {
            "id": rf.FIXTURE_ID,
            "manifest": fixture_report["media"],
            "external_reference": fixture_report["external_reference"],
            "revisions": {
                name: {
                    "revision": fixture_report["revisions"][name]["revision"],
                    "sha256": fixture_report["revisions"][name]["sha256"],
                }
                for name in rf.REVISION_NAMES
            },
            "noop_matches_original": fixture_report["noop_matches_original"],
        },
        "environment": _environment(),
        "codecs": {
            "source": {
                "container": "mp4",
                "video": "h264 (libx264 veryfast, crf 20, yuv420p)",
                "audio": "pcm_s16le WAV 48000 Hz stereo",
            },
            "proxy": {
                "size": list(rf.PROXY_SIZE),
                "video": "h264 (libx264 veryfast, crf 26, yuv420p)",
            },
            "title_art": "PNG RGBA 320x96",
            "preview": {
                "video": "h264 (libx264 veryfast, yuv420p)",
                "audio": "aac 48000 Hz stereo",
            },
            "export": {
                "video": "h264 (libx264 medium, yuv420p)",
                "audio": "aac 48000 Hz stereo",
            },
        },
        "methodology": {
            "fixture": (
                "Synthetic Waterline twin generated locally: FFmpeg testsrc2 texture, "
                "Pillow label/title art, numpy stereo score; no third-party media."
            ),
            "real_media": (
                "The real Waterline film remains external; only source URL and SHA-256 "
                "are recorded in fixture.external_reference."
            ),
            "warm_samples": {
                "count": samples,
                "percentile_method": "nearest-rank",
                "reuse_enabled": "Preview frame cache (.osc/frames) retained across samples.",
                "reuse_disabled": (
                    "Preview frame cache cleared before every sample; same checkout, "
                    "machine, fixture and render path."
                ),
            },
            "cold": "Measured once after clearing the preview frame cache.",
            "time_to_first_correct_frame": (
                "Elapsed time until the first preview frame is yielded; validated "
                "byte-identical to a fresh recomposite reference and different from the "
                "original revision frame."
            ),
            "loop_readiness": (
                "Wall time to render a 2-second (60-frame) changed-loop preview MP4."
            ),
            "export": (
                "Full 960-frame render with segmented=False, H.264 medium + AAC; one "
                "measured run per revision."
            ),
            "decoded_frames_definition": (
                "decoded_source_frames counts media source frames sampled by the "
                "compositor for recomposited output frames; cache hits sample no "
                "source frames."
            ),
            "pre_encode_comparison": (
                "Post-composite RGB frames before caption burn-in/H.264, streamed for "
                "all 960 frames and compared outside declared dependency windows; no "
                "additional handles or temporal effects are declared."
            ),
            "codec_delay": pcm_checks["codec_delay_handling"],
            "labels": (
                "All timing and resource numbers are synthetic-fixture results. "
                "Real-media results are separate and not collected here."
            ),
        },
        "run_counts": {
            "warm_samples": samples,
            "cold_samples": 1,
            "reuse_modes": ["enabled", "disabled"],
            "full_exports": len(rf.REVISION_NAMES),
            "pre_encode_frame_comparisons": len(rf.REVISION_NAMES) - 1,
            "pcm_exports_decoded": len(rf.REVISION_NAMES),
        },
        "timings": {
            "first_correct_frame": first_frame,
            "loop_readiness": loop,
        },
        "change_reports": change_reports,
        "exports": exports,
        "invariants": {
            "frames": {
                "expected": rf.FRAMES,
                "observed": frames_observed,
                "passed": True,
            },
            "samples": {
                "expected": rf.SAMPLES,
                "sample_rate": rf.SAMPLE_RATE,
                "absolute_clock_end": samples_at_end,
                "passed": True,
            },
            "timeline_boundaries": {
                "expected_frames": rf.FRAMES,
                "mismatches": boundary_by_revision,
                "passed": True,
            },
            "model_preservation": model_checks,
            "undo_redo": undo_redo,
            "pre_encode_frames": pre_encode,
            "decoded_pcm": pcm_checks,
            "all_passed": True,
        },
        "memory": memory,
        "disk": disk,
        "agent_tool_calls": {
            "kind": "structured-api-operation-counts",
            "note": (
                "Typed operations and requests exercised by the revision exercise. "
                "The Python API, JSON CLI and MCP server share the same records; "
                "these are not language-model turns."
            ),
            "operations_by_revision": operations_by_revision,
            "operations_total": operations_total,
            "manual_override_operations": {"Visual": 2},
            "mcp_tool_equivalent": {
                "query": {
                    "project_loads": len(rf.REVISION_NAMES),
                    "change_reports": len(rf.REVISION_NAMES),
                },
                "edit": {"apply_batches": 6, "operations": operations_total + 2},
                "render": {"full_exports": len(rf.REVISION_NAMES)},
                "jobs": {"store_commits": 4, "undo": 2, "redo": 2},
            },
            "measurement_requests": measurement,
            "measurement_requests_total": sum(measurement.values()),
        },
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Output directory outside the repository")
    parser.add_argument(
        "--samples",
        type=int,
        default=20,
        help="Warm samples per timing mode (at least 20, default: 20)",
    )
    parser.add_argument("--json", type=Path, help="JSON report path (default: <dir>/report.json)")
    parser.add_argument(
        "--summary",
        type=Path,
        help="Readable summary path (default: <dir>/report.txt)",
    )
    args = parser.parse_args(argv)
    if args.samples < 20:
        parser.error("--samples must be at least 20")
    root = Path(args.directory).resolve()
    report = benchmark(root, samples=args.samples)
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
