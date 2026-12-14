"""Small local FFmpeg adapter for hard cuts, letterboxing and stereo mixing."""

import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path

from .model import Asset, MediaInfo, Project
from .plan import Plan, plan
from .timing import FrameRange


def _run(args: list[str]) -> str:
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"{args[0]} failed: {result.stderr.strip()[-2000:]}")
    return result.stdout


def probe(asset_id: str, path: Path | str) -> Asset:
    """Index the first video and audio streams over their common playable duration."""
    path = Path(path).resolve(strict=True)
    info = json.loads(
        _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    durations = {}
    selected = {}
    for stream in info["streams"]:
        kind = stream["codec_type"]
        if kind not in {"video", "audio"} or kind in durations:
            continue
        if stream.get("duration_ts") is not None and stream.get("time_base"):
            duration = int(stream["duration_ts"]) * Fraction(stream["time_base"])
        else:
            raw = stream.get("duration") or info.get("format", {}).get("duration")
            if not raw:
                raise ValueError(f"No finite {kind} duration for {path}")
            duration = Fraction(raw)
        durations[kind] = duration
        selected[kind] = stream
    if not durations:
        raise ValueError(f"No playable streams in {path}")
    video = selected.get("video", {})
    audio = selected.get("audio", {})
    fps = video.get("avg_frame_rate")
    tags = {
        k.lower(): v
        for stream in (info.get("format", {}), video)
        for k, v in stream.get("tags", {}).items()
    }
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return Asset(
        info=MediaInfo(
            fps=fps if fps and fps not in ("0/0", "0/1") else None,
            width=video.get("width"),
            height=video.get("height"),
            rotation=next(
                (s["rotation"] for s in video.get("side_data_list", []) if "rotation" in s),
                int(tags.get("rotate", 0)),
            ),
            aspect=video.get("sample_aspect_ratio"),
            color=video.get("color_space"),
            transfer=video.get("color_transfer"),
            layout=audio.get("channel_layout"),
            timecode=tags.get("timecode"),
            fingerprint=digest,
        ),
        id=asset_id,
        path=str(path),
        duration=min(durations.values()),
        streams=tuple(durations),
    )


def _filters(p: Plan, inputs: dict[str, int]) -> str:
    fps = f"{p.fps.numerator}/{p.fps.denominator}"
    size = f"{p.width}x{p.height}"
    rate = p.sample_rate
    graph = []
    video = []

    def black(frames: int) -> None:
        if frames:
            label = f"[v{len(video)}]"
            graph.append(
                f"color=c=black:s={size}:r={fps},trim=end_frame={frames},setsar=1{label}"
            )
            video.append(label)

    end = 0
    for item in p.video:
        black(item.span.start - end)
        label = f"[v{len(video)}]"
        offset = f"({item.source_in.numerator}/{item.source_in.denominator})"
        graph.append(
            f"[{inputs[item.asset]}:v:0]setpts=PTS-STARTPTS-{offset}/TB,"
            f"fps={fps}:start_time=0:round=near,trim=end_frame={item.span.length},"
            f"scale={p.width}:{p.height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={p.width}:{p.height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p{label}"
        )
        video.append(label)
        end = item.span.end
    black(p.window.length - end)
    graph.append(
        f"{''.join(video)}concat=n={len(video)}:v=1:a=0,settb=expr=1/({fps}),setpts=N[v]"
    )

    # A finite silent bed covers gaps, including sequences without an audio track.
    graph.append(f"anullsrc=r={rate}:cl=stereo,atrim=end_sample={p.samples}[bed]")
    audio = ["[bed]"]
    for i, item in enumerate(p.audio):
        offset = p.sample_offset(item.span.start)
        length = p.sample_offset(item.span.end) - offset
        sample = p.source_sample(item)
        label = f"[a{i}]"
        graph.append(
            f"[{inputs[item.asset]}:a:0]aresample={rate},aformat=channel_layouts=stereo,"
            f"atrim=start_sample={sample}:end_sample={sample + length},asetpts=PTS-STARTPTS,"
            f"adelay={offset}S:all=1{label}"
        )
        audio.append(label)
    graph.append(f"{''.join(audio)}amix=inputs={len(audio)}:duration=first:normalize=0[a]")
    return ";".join(graph)


def render(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    window: FrameRange | None = None,
) -> Plan:
    """Render a snapshot to a new MP4. Resolve relative media paths against root."""
    p = plan(project.sequence(sequence), window)
    if p.width % 2 or p.height % 2:
        raise ValueError("H.264 4:2:0 output needs even dimensions")
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    paths = {a.id: Path(root) / a.path for a in project.assets}
    inputs = {}
    args = ["ffmpeg", "-nostdin", "-n", "-v", "error", "-filter_complex_threads", "1"]
    for item in (*p.video, *p.audio):
        if item.asset not in inputs:
            inputs[item.asset] = len(inputs)
            args.extend(["-i", str(paths[item.asset].resolve(strict=True))])
    _run(
        [
            *args,
            "-filter_complex",
            _filters(p, inputs),
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(p.fps),
            "-c:a",
            "aac",
            "-ar",
            str(p.sample_rate),
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(output),
        ]
    )
    return p
