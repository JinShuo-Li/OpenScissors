"""Compare the per-segment hybrid renderer with the full frame compositor.

Synthetic fixtures are generated locally and labelled as such. Run:

    python examples/benchmark_segmented.py --width 320 --height 180
"""

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path
from statistics import median

import numpy as np

from openscissors import Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe, render


def _ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


def _sources(root: Path, width: int, height: int):
    root.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, hz in [("red", 440), ("blue", 880)]:
        path = root / f"{name}.mkv"
        if not path.is_file():
            _ffmpeg(
                "-f",
                "lavfi",
                "-i",
                f"color={name}:s={width}x{height}:r=24:d=2",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={hz}:sample_rate=48000:duration=2",
                "-c:v",
                "ffv1",
                "-c:a",
                "pcm_s16le",
                path,
            )
        paths[name] = path
    return paths


def _build(paths, width: int, height: int):
    project = Project(
        assets=[probe(name, path) for name, path in paths.items()],
        sequences=[Sequence(id="main", width=width, height=height, fps=24)],
    )
    project = apply(
        project,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(track="V1", clip={"id": "a", "asset": "red", "span": {"start": 0, "end": 24}}),
        Place(
            track="V1",
            clip={
                "id": "b",
                "asset": "blue",
                "span": {"start": 24, "end": 48},
                "picture": {"grade": {"exposure": 0.5}},
            },
        ),
        Place(track="V1", clip={"id": "c", "asset": "red", "span": {"start": 48, "end": 72}}),
        Place(track="V1", clip={"id": "d", "asset": "blue", "span": {"start": 72, "end": 96}}),
    )
    audio = []
    for index, (start, asset) in enumerate(
        [(0, "red"), (24, "blue"), (48, "red"), (72, "blue")]
    ):
        audio.append(
            Place(
                track="A1",
                clip={
                    "id": f"voice-{index}",
                    "asset": asset,
                    "span": {"start": start, "end": start + 24},
                },
            )
        )
    return apply(project, *audio)


def _raw(path: Path):
    data = _ffmpeg("-i", path, "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    return np.frombuffer(data, dtype=np.uint8).astype(np.int16)


def _pcm(path: Path):
    data = _ffmpeg("-i", path, "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
    return np.frombuffer(data, dtype=np.int16).astype(np.float64)


def _lag(a: np.ndarray, b: np.ndarray, limit: int = 512) -> int:
    size = 1 << (2 * min(len(a), len(b)) - 1).bit_length()
    left = np.fft.rfft(a, size)
    right = np.fft.rfft(b, size)
    corr = np.fft.irfft(left * np.conj(right))
    lags = np.concatenate([np.arange(0, limit + 1), np.arange(-limit, 0)])
    values = np.concatenate([corr[: limit + 1], corr[-limit:]])
    return int(lags[int(np.argmax(values))])


def benchmark(
    root: Path | str | None = None,
    *,
    width: int = 320,
    height: int = 180,
    repeat: int = 1,
) -> dict:
    if width % 2 or height % 2:
        raise ValueError("H.264 4:2:0 output needs even dimensions")
    temporary = None
    if root is None:
        temporary = tempfile.TemporaryDirectory()
        root = temporary.name
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        project = _build(_sources(root / "media", width, height), width, height)
        full_path = root / "full.mp4"
        hybrid_path = root / "hybrid.mp4"
        full_times = []
        hybrid_times = []
        stats = {}
        for index in range(max(1, repeat)):
            started = time.perf_counter()
            render(
                project,
                "main",
                full_path,
                root=root,
                segmented=False,
                overwrite=index > 0,
            )
            full_times.append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            render(
                project,
                "main",
                hybrid_path,
                root=root,
                stats=stats,
                overwrite=index > 0,
            )
            hybrid_times.append((time.perf_counter() - started) * 1000)
        if stats.get("mode") != "segmented":
            raise ValueError("Expected the auto renderer to choose mixed segments")
        frames = 96
        full_ms = median(full_times)
        hybrid_ms = median(hybrid_times)
        raw_full = _raw(full_path)
        raw_hybrid = _raw(hybrid_path)
        frame_pixels = width * height * 3
        pcm_full = _pcm(full_path)
        pcm_hybrid = _pcm(hybrid_path)
        common = min(len(pcm_full), len(pcm_hybrid))
        segments = stats["segments"]
        native_frames = sum(
            segment["span"]["end"] - segment["span"]["start"]
            for segment in segments
            if segment["native"]
        )
        return {
            "kind": "synthetic",
            "size": [width, height],
            "fps": 24,
            "frames": frames,
            "repeat": max(1, repeat),
            "segments": segments,
            "full_compositor": {
                "ms": round(full_ms, 3),
                "fps": round(frames / (full_ms / 1000), 3),
            },
            "segmented": {
                "ms": round(hybrid_ms, 3),
                "fps": round(frames / (hybrid_ms / 1000), 3),
                "native_frames": native_frames,
                "software_frames": frames - native_frames,
            },
            "speedup": round(full_ms / hybrid_ms, 3),
            "comparison": {
                "frame_count": {
                    "full": len(raw_full) // frame_pixels,
                    "segmented": len(raw_hybrid) // frame_pixels,
                    "match": len(raw_full) == len(raw_hybrid),
                },
                "image_mean_abs_diff": round(
                    float(np.mean(np.abs(raw_full - raw_hybrid))), 4
                )
                if raw_full.shape == raw_hybrid.shape
                else None,
                "image_max_abs_diff": int(np.max(np.abs(raw_full - raw_hybrid)))
                if raw_full.shape == raw_hybrid.shape
                else None,
                "audio_lag_samples": _lag(pcm_hybrid[:common], pcm_full[:common]),
                "audio_mean_abs_diff": round(
                    float(np.mean(np.abs(pcm_hybrid[:common] - pcm_full[:common]))), 4
                ),
                "audio_samples": {"full": len(pcm_full), "segmented": len(pcm_hybrid)},
            },
        }
    finally:
        if temporary is not None:
            temporary.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path)
    parser.add_argument("--width", type=int, default=320)
    parser.add_argument("--height", type=int, default=180)
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args(argv)
    print(
        json.dumps(
            benchmark(
                args.root,
                width=args.width,
                height=args.height,
                repeat=args.repeat,
            ),
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
