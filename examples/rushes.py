"""Generate and log a deterministic synthetic unsorted rushes shoot.

The fixture represents a two-location interview shoot with alternate takes,
B-roll, room tone, a music bed, unusable technical takes (blurred,
overexposed, silent, clipped audio) and rushes whose measured visual cue
contradicts the shoot log. Every media byte is synthesized with FFmpeg lavfi
using deterministic encoder flags, so regeneration produces identical SHA-256
fingerprints. Generated media is never committed to Git; pass any output folder.

    python examples/rushes.py demo/rushes --seconds 4

The logger decodes video frames with PyAV/OpenCV and PCM audio with FFmpeg,
records per-rush fingerprints and technical metrics, classifies reject and
repair issues, and writes ``rushes.json`` next to the media.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

FPS = 24
WIDTH = 192
HEIGHT = 108
SAMPLE_RATE = 48000
SPEC_FORMAT = "openscissors.rushes.spec/1"
LOG_FORMAT = "openscissors.rushes/1"

# The cue expectations belong to the shoot's declared scene palette. Measured
# dominant hue is compared with the declared scene cue to catch mismatched files.
CUE_HUES = {"blue": 107.0, "green": 70.0, "red": 3.0}

THRESHOLDS = {
    "min_sharpness": 20.0,
    "max_luma": 0.80,
    "min_rms": 0.003,
    "max_clip_ratio": 0.01,
    "hue_tolerance": 25.0,
}

ARTIFACT_HUE_RANGE = (135.0, 170.0)
ARTIFACT_MIN_SATURATION = 120.0
ARTIFACT_MIN_VALUE = 100.0
ARTIFACT_MIN_PIXELS = 20

RUSH_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "harbor_host_a_take1",
        "file": "harbor_host_a_take1.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "A",
        "take": 1,
        "declared_cue": "blue",
        "color": 0x1E64C8,
        "tone": 330,
        "video": "normal",
        "audio": "normal",
        "artifact": True,
    },
    {
        "id": "harbor_host_a_take2",
        "file": "harbor_host_a_take2.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "A",
        "take": 2,
        "declared_cue": "blue",
        "color": 0x1E64C8,
        "tone": 340,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "harbor_host_b_take1",
        "file": "harbor_host_b_take1.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "B",
        "take": 1,
        "declared_cue": "blue",
        "color": 0x1E64C8,
        "tone": 350,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "harbor_host_a_blur",
        "file": "harbor_host_a_blur.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "A",
        "take": 3,
        "declared_cue": "blue",
        "color": 0x1E64C8,
        "tone": 360,
        "video": "blur",
        "audio": "normal",
    },
    {
        "id": "harbor_host_a_overexposed",
        "file": "harbor_host_a_overexposed.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "A",
        "take": 4,
        "declared_cue": "blue",
        "color": 0x1E64C8,
        "tone": 370,
        "video": "overexposed",
        "audio": "normal",
    },
    {
        "id": "harbor_cue_conflict",
        "file": "harbor_cue_conflict.mkv",
        "kind": "take",
        "scene": "harbor",
        "speaker": "host",
        "camera": "C",
        "take": 1,
        "declared_cue": "blue",
        "color": 0xC81E1E,
        "tone": 380,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "harbor_broll_pan",
        "file": "harbor_broll_pan.mkv",
        "kind": "broll",
        "scene": "harbor",
        "speaker": None,
        "camera": "B",
        "take": 1,
        "declared_cue": "blue",
        "color": 0x2E78D8,
        "tone": 390,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "harbor_room_tone",
        "file": "harbor_room_tone.wav",
        "kind": "room_tone",
        "scene": "harbor",
        "speaker": None,
        "camera": None,
        "take": None,
        "declared_cue": None,
        "color": None,
        "tone": None,
        "video": "none",
        "audio": "room_tone",
    },
    {
        "id": "studio_guest_a_take1",
        "file": "studio_guest_a_take1.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "A",
        "take": 1,
        "declared_cue": "green",
        "color": 0x1E8C46,
        "tone": 440,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "studio_guest_a_take2",
        "file": "studio_guest_a_take2.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "A",
        "take": 2,
        "declared_cue": "green",
        "color": 0x1E8C46,
        "tone": 450,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "studio_guest_b_take1",
        "file": "studio_guest_b_take1.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "B",
        "take": 1,
        "declared_cue": "green",
        "color": 0x1E8C46,
        "tone": 460,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "studio_guest_a_silent",
        "file": "studio_guest_a_silent.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "A",
        "take": 3,
        "declared_cue": "green",
        "color": 0x1E8C46,
        "tone": 470,
        "video": "normal",
        "audio": "silent",
    },
    {
        "id": "studio_guest_a_clipped",
        "file": "studio_guest_a_clipped.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "A",
        "take": 4,
        "declared_cue": "green",
        "color": 0x1E8C46,
        "tone": 480,
        "video": "normal",
        "audio": "clipped",
    },
    {
        "id": "studio_cue_conflict",
        "file": "studio_cue_conflict.mkv",
        "kind": "take",
        "scene": "studio",
        "speaker": "guest",
        "camera": "C",
        "take": 1,
        "declared_cue": "green",
        "color": 0xC81E1E,
        "tone": 490,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "studio_broll_detail",
        "file": "studio_broll_detail.mkv",
        "kind": "broll",
        "scene": "studio",
        "speaker": None,
        "camera": "B",
        "take": 1,
        "declared_cue": "green",
        "color": 0x2E9C58,
        "tone": 500,
        "video": "normal",
        "audio": "normal",
    },
    {
        "id": "studio_room_tone",
        "file": "studio_room_tone.wav",
        "kind": "room_tone",
        "scene": "studio",
        "speaker": None,
        "camera": None,
        "take": None,
        "declared_cue": None,
        "color": None,
        "tone": None,
        "video": "none",
        "audio": "room_tone",
    },
    {
        "id": "music_bed",
        "file": "music_bed.wav",
        "kind": "music",
        "scene": "studio",
        "speaker": None,
        "camera": None,
        "take": None,
        "declared_cue": None,
        "color": None,
        "tone": 220,
        "video": "none",
        "audio": "music",
    },
)

RUSH_BY_ID = {spec["id"]: spec for spec in RUSH_SPECS}


def _ffmpeg(*args: Any) -> bytes:
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-n", *map(str, args)]
    )


def _color_hex(value: int) -> str:
    return f"0x{value:06X}"


def _video_command(spec: dict[str, Any], seconds: float) -> list[str]:
    color = _color_hex(spec["color"])
    video = (
        f"color=c={color}:s={WIDTH}x{HEIGHT}:r={FPS}:d={seconds},"
        "drawbox=x='mod(t*120,192-32)':y=36:w=32:h=36:color=white@0.9:t=fill"
    )
    if spec.get("artifact"):
        video += ",drawbox=x=10:y=8:w=44:h=14:color=0xFF00FF@1.0:t=fill"
    if spec["video"] == "blur":
        video += ",boxblur=12:2"
    elif spec["video"] == "overexposed":
        video += ",eq=brightness=0.6"
    if spec["audio"] == "normal":
        audio = f"sine=frequency={spec['tone']}:sample_rate={SAMPLE_RATE}:duration={seconds}"
        audio_input = ["-f", "lavfi", "-i", audio]
    elif spec["audio"] == "silent":
        audio_input = [
            "-f",
            "lavfi",
            "-t",
            str(seconds),
            "-i",
            f"anullsrc=r={SAMPLE_RATE}:cl=stereo",
        ]
    elif spec["audio"] == "clipped":
        audio = (
            f"sine=frequency={spec['tone']}:sample_rate={SAMPLE_RATE}:duration={seconds}"
            ",volume=20dB"
        )
        audio_input = ["-f", "lavfi", "-i", audio]
    else:
        raise ValueError(f"Unknown audio mode: {spec['audio']}")
    return [
        "-f",
        "lavfi",
        "-i",
        video,
        *audio_input,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-c:a",
        "pcm_s16le",
        str(spec["_path"]),
    ]


def _audio_command(spec: dict[str, Any], seconds: float) -> list[str]:
    if spec["audio"] == "room_tone":
        seed = 7 if spec["scene"] == "harbor" else 11
        source = (
            f"anoisesrc=color=pink:amplitude=0.02:sample_rate={SAMPLE_RATE}"
            f":duration={seconds}:seed={seed}"
        )
    elif spec["audio"] == "music":
        source = (
            f"sine=frequency={spec['tone']}:sample_rate={SAMPLE_RATE}"
            f":duration={seconds},volume=0.15"
        )
    else:
        raise ValueError(f"Unknown audio-only mode: {spec['audio']}")
    return [
        "-f",
        "lavfi",
        "-i",
        source,
        "-ac",
        "2",
        "-fflags",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-c:a",
        "pcm_s16le",
        str(spec["_path"]),
    ]


def generate(folder: Path | str, *, seconds: float = 4.0, overwrite: bool = False) -> dict:
    """Synthesize the rushes shoot and write ``rushes.spec.json`` and ``rushes.json``."""
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        raise RuntimeError("FFmpeg tools are required to generate rushes")
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    targets = [root / spec["file"] for spec in RUSH_SPECS]
    existing = [path for path in targets if path.exists()]
    if existing and not overwrite:
        raise FileExistsError(f"Rushes folder already contains media: {root}")
    if overwrite:
        for path in [*targets, root / "rushes.spec.json", root / "rushes.json"]:
            if path.exists():
                path.unlink()
    payload_specs = []
    for base in RUSH_SPECS:
        spec = {key: value for key, value in base.items() if key != "color"}
        spec["synthetic_color_hex"] = _color_hex(base["color"]) if base["color"] is not None else None
        payload_specs.append(spec)
    (root / "rushes.spec.json").write_text(
        json.dumps(
            {
                "format": SPEC_FORMAT,
                "label": "synthetic",
                "fps": FPS,
                "width": WIDTH,
                "height": HEIGHT,
                "sample_rate": SAMPLE_RATE,
                "seconds": seconds,
                "specs": payload_specs,
            },
            indent=2,
        )
        + "\n",
        encoding="utf8",
    )
    import concurrent.futures

    def build(base: dict[str, Any]) -> None:
        spec = {**base, "_path": root / base["file"]}
        if base["video"] == "none":
            _ffmpeg(*_audio_command(spec, seconds))
        else:
            _ffmpeg(*_video_command(spec, seconds))

    workers = min(len(RUSH_SPECS), max(1, (os.cpu_count() or 4)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(build, RUSH_SPECS))
    return log_rushes(root)


def _read_spec(folder: Path) -> dict:
    path = folder / "rushes.spec.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing rushes.spec.json in {folder}; run examples/rushes.py first"
        )
    data = json.loads(path.read_text(encoding="utf8"))
    if data.get("format") != SPEC_FORMAT:
        raise ValueError(f"Unsupported rushes specification format in {path}")
    return data


def _video_metrics(path: Path) -> dict[str, Any] | None:
    import av
    import cv2
    import numpy as np

    with av.open(str(path)) as container:
        if not container.streams.video:
            return None
        stream = container.streams.video[0]
        frames = []
        for index, frame in enumerate(container.decode(stream)):
            if index % 4 == 0:
                frames.append(frame.to_ndarray(format="rgb24"))
        if not frames:
            return None
    lumas = []
    sharpness = []
    hues = []
    sats = []
    artifact_boxes = []
    for image in frames:
        rgb = image.astype(np.float32)
        luma = (rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)) / 255.0
        lumas.append(float(luma.mean()))
        gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
        sharpness.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
        hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)
        hue = hsv[..., 0].astype(np.float32)
        sat = hsv[..., 1].astype(np.float32)
        val = hsv[..., 2].astype(np.float32)
        mask = sat > 40
        if mask.any():
            hues.append(float(hue[mask].mean()))
        sats.append(float(sat[mask].mean() / 255.0) if mask.any() else 0.0)
        artifact_mask = (
            (hue >= ARTIFACT_HUE_RANGE[0])
            & (hue <= ARTIFACT_HUE_RANGE[1])
            & (sat >= ARTIFACT_MIN_SATURATION)
            & (val >= ARTIFACT_MIN_VALUE)
        )
        if int(artifact_mask.sum()) >= ARTIFACT_MIN_PIXELS:
            ys, xs = np.nonzero(artifact_mask)
            artifact_boxes.append(
                [int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)]
            )
    return {
        "luma": round(float(np.mean(lumas)), 4),
        "sharpness": round(float(np.mean(sharpness)), 3),
        "hue": round(float(np.mean(hues)), 3) if hues else None,
        "saturation": round(float(np.mean(sats)), 4),
        "samples": len(frames),
        "artifact_bbox": artifact_boxes[0] if artifact_boxes else None,
    }


def _audio_metrics(path: Path) -> dict[str, Any] | None:
    import av
    import numpy as np

    chunks = []
    with av.open(str(path)) as container:
        if not container.streams.audio:
            return None
        stream = container.streams.audio[0]
        for frame in container.decode(stream):
            data = frame.to_ndarray()
            if data.dtype == np.int16:
                data = data.astype(np.float32) / 32768.0
            elif data.dtype == np.int32:
                data = data.astype(np.float32) / 2147483648.0
            else:
                data = data.astype(np.float32, copy=False)
            chunks.append(data.reshape(-1))
    if not chunks:
        return None
    samples = np.concatenate(chunks)
    if samples.size == 0:
        return None
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    peak = float(np.max(np.abs(samples)))
    clipped = float(np.mean(np.abs(samples) >= 0.999))
    return {
        "rms": round(rms, 6),
        "rms_db": round(20.0 * math.log10(rms), 3) if rms > 0 else None,
        "peak": round(peak, 6),
        "clip_ratio": round(clipped, 6),
        "sample_count": int(samples.size),
    }


def _probe_streams(path: Path) -> tuple[list[str], float]:
    import av

    with av.open(str(path)) as container:
        streams = sorted({stream.type for stream in container.streams})
        duration = 0.0
        if container.duration is not None:
            duration = container.duration / av.time_base
        if duration <= 0:
            for stream in container.streams:
                if stream.duration is not None and stream.time_base is not None:
                    duration = max(duration, float(stream.duration * stream.time_base))
    return streams, round(duration, 3)


def _hue_distance(a: float, b: float) -> float:
    diff = abs(a - b)
    return min(diff, 180.0 - diff)


def _issues(spec: dict[str, Any], video: dict[str, Any] | None, audio: dict[str, Any] | None) -> list[dict]:
    issues: list[dict] = []
    if video is not None and spec.get("kind") in ("take", "broll"):
        if video["luma"] > THRESHOLDS["max_luma"]:
            issues.append(
                {
                    "code": "overexposed",
                    "severity": "reject",
                    "message": (
                        f"Mean luma {video['luma']:.3f} exceeds {THRESHOLDS['max_luma']:.2f}; "
                        "details are lost in clipped highlights."
                    ),
                    "measured": video["luma"],
                    "threshold": THRESHOLDS["max_luma"],
                }
            )
        elif video["sharpness"] < THRESHOLDS["min_sharpness"]:
            issues.append(
                {
                    "code": "out_of_focus",
                    "severity": "reject",
                    "message": (
                        f"Laplacian sharpness {video['sharpness']:.2f} is below "
                        f"{THRESHOLDS['min_sharpness']:.1f}."
                    ),
                    "measured": video["sharpness"],
                    "threshold": THRESHOLDS["min_sharpness"],
                }
            )
        cue = spec.get("declared_cue")
        if cue and video.get("hue") is not None:
            expected = CUE_HUES[cue]
            distance = _hue_distance(video["hue"], expected)
            if distance > THRESHOLDS["hue_tolerance"]:
                issues.append(
                    {
                        "code": "visual_cue_conflict",
                        "severity": "reject",
                        "message": (
                            f"Declared scene cue '{cue}' expects hue near {expected:.0f}, "
                            f"but the dominant measured hue is {video['hue']:.1f} "
                            f"(distance {distance:.1f})."
                        ),
                        "measured": video["hue"],
                        "expected": expected,
                        "distance": round(distance, 3),
                        "threshold": THRESHOLDS["hue_tolerance"],
                    }
                )
        if video.get("artifact_bbox"):
            issues.append(
                {
                    "code": "burned_in_label",
                    "severity": "repair",
                    "message": (
                        "Static high-saturation label detected in the frame; cover it "
                        "with a feathered patch layer from adjacent picture."
                    ),
                    "bbox": video["artifact_bbox"],
                    "repair": "feathered_patch",
                }
            )
    if audio is not None and spec.get("kind") in ("take", "broll"):
        if audio["rms"] < THRESHOLDS["min_rms"]:
            issues.append(
                {
                    "code": "silent_audio",
                    "severity": "reject",
                    "message": (
                        f"Audio RMS {audio['rms']:.6f} is below {THRESHOLDS['min_rms']}; "
                        "the take has no usable sound."
                    ),
                    "measured": audio["rms"],
                    "threshold": THRESHOLDS["min_rms"],
                }
            )
        if audio["clip_ratio"] > THRESHOLDS["max_clip_ratio"]:
            issues.append(
                {
                    "code": "clipped_audio",
                    "severity": "reject",
                    "message": (
                        f"{audio['clip_ratio'] * 100:.1f}% of samples are clipped "
                        f"(threshold {THRESHOLDS['max_clip_ratio'] * 100:.1f}%)."
                    ),
                    "measured": audio["clip_ratio"],
                    "threshold": THRESHOLDS["max_clip_ratio"],
                }
            )
    return issues


def log_rushes(folder: Path | str) -> dict:
    """Fingerprint and technically log every rush declared in ``rushes.spec.json``."""
    root = Path(folder)
    spec = _read_spec(root)
    fps = spec["fps"]
    rushes = []
    for entry in spec["specs"]:
        path = root / entry["file"]
        if not path.is_file():
            raise FileNotFoundError(f"Missing rush media: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        streams, duration = _probe_streams(path)
        video = _video_metrics(path) if "video" in streams else None
        audio = _audio_metrics(path) if "audio" in streams else None
        issues = _issues(entry, video, audio)
        rejects = [issue for issue in issues if issue["severity"] == "reject"]
        repairs = [issue for issue in issues if issue["severity"] == "repair"]
        usable = not rejects
        quality = round(max(0.0, 1.0 - 0.3 * len(rejects) - 0.1 * len(repairs)), 4)
        rushes.append(
            {
                "id": entry["id"],
                "file": entry["file"],
                "kind": entry["kind"],
                "scene": entry["scene"],
                "speaker": entry["speaker"],
                "camera": entry["camera"],
                "take": entry["take"],
                "declared_cue": entry["declared_cue"],
                "fingerprint": digest,
                "bytes": path.stat().st_size,
                "streams": streams,
                "duration_seconds": duration,
                "duration_frames": round(duration * fps),
                "metrics": {"video": video, "audio": audio},
                "issues": issues,
                "usable": usable,
                "needs_repair": usable and bool(repairs),
                "quality_score": quality,
            }
        )
    by_kind: dict[str, int] = {}
    by_scene: dict[str, int] = {}
    by_issue: dict[str, int] = {}
    for rush in rushes:
        by_kind[rush["kind"]] = by_kind.get(rush["kind"], 0) + 1
        by_scene[rush["scene"]] = by_scene.get(rush["scene"], 0) + 1
        for issue in rush["issues"]:
            by_issue[issue["code"]] = by_issue.get(issue["code"], 0) + 1
    usable_count = sum(1 for rush in rushes if rush["usable"])
    log = {
        "format": LOG_FORMAT,
        "label": "synthetic",
        "fps": fps,
        "width": spec["width"],
        "height": spec["height"],
        "sample_rate": spec["sample_rate"],
        "seconds": spec["seconds"],
        "thresholds": THRESHOLDS,
        "cue_hues": CUE_HUES,
        "rushes": rushes,
        "summary": {
            "total": len(rushes),
            "usable": usable_count,
            "unusable": len(rushes) - usable_count,
            "needs_repair": sum(1 for rush in rushes if rush["needs_repair"]),
            "by_kind": dict(sorted(by_kind.items())),
            "by_scene": dict(sorted(by_scene.items())),
            "by_issue": dict(sorted(by_issue.items())),
        },
    }
    (root / "rushes.json").write_text(
        json.dumps(log, indent=2, ensure_ascii=False) + "\n",
        encoding="utf8",
    )
    return log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="Output folder for generated media and logs")
    parser.add_argument("--seconds", type=float, default=4.0, help="Duration of each rush")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing generated media")
    parser.add_argument("--log-only", action="store_true", help="Log existing media without regenerating")
    args = parser.parse_args(argv)
    if args.log_only:
        log = log_rushes(args.folder)
    else:
        log = generate(args.folder, seconds=args.seconds, overwrite=args.overwrite)
    print(json.dumps(log["summary"], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
