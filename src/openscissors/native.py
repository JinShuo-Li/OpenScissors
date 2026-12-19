"""Keep ordinary frame-aligned cuts inside one libavfilter graph."""

from functools import lru_cache
from pathlib import Path

import av

from .effects import Picture
from .model import Sequence
from .plan import Plan


@lru_cache(maxsize=64)
def _regular(path, stamp, size, fps):
    # Equal average and nominal rates alone do not prove CFR. Check presentation
    # timestamps without decoding pixels, allowing container tick rounding.
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        tick = stream.time_base
        pts = sorted(p.pts for p in container.demux(stream) if p.pts is not None)
        if not pts or tick * fps >= 1.5:
            return False
        step = float(1 / (tick * fps))
        return all(
            abs((p - pts[0]) - i * step) < min(1.01, step * 0.49) for i, p in enumerate(pts)
        )


def _rectangle(picture: Picture, p: Plan):
    """Keep exact, chroma-aligned, axis-aligned insets on the native path."""
    if picture != Picture(x=picture.x, y=picture.y, scale=picture.scale) or picture.scale > 1:
        return None
    width, height = p.width * picture.scale, p.height * picture.scale
    x, y = p.width * picture.x - width / 2, p.height * picture.y - height / 2
    rect = (x, y, width, height)
    if x < 0 or y < 0 or x + width > p.width or y + height > p.height or min(width, height) < 2:
        return None
    if any(abs(v - round(v)) > 1e-8 or round(v) % 2 for v in rect):
        return None
    return tuple(map(round, rect))


def eligible(project, seq: Sequence, p: Plan, root: Path) -> bool:
    if any(
        max(gt.start, p.window.start) < min(gt.end, p.window.end)
        for gt in getattr(seq, "transitions", ())
    ):
        return False
    if (
        seq.background != "#000000"
        or seq.cues
        or p.window.length < 2
        or not p.video
        or len(p.video) > 128
        or len(p.layers) > 128
    ):
        return False
    clips = {c.id: c for t in seq.tracks for c in t.clips}
    for item in p.layers:
        c = clips[item.clip_id]
        if (
            item.nested
            or _rectangle(c.picture, p) is None
            or c.transition
            or c.rate != 1
            or c.end_rate is not None
        ):
            return False
        if (item.source_in * seq.fps).denominator != 1:
            return False
    for name in {c.asset for c in p.layers}:
        asset = project.asset(name)
        info = asset.info
        if asset.kind != "media" or info.alpha:
            return False
        if (info.width, info.height, info.fps, info.rotation) != (p.width, p.height, p.fps, 0):
            return False
        path = (root / asset.path).resolve(strict=True)
        stat = path.stat()
        if not _regular(path, stat.st_mtime_ns, stat.st_size, p.fps):
            return False
    return True


def _composite(p, inputs, clips):
    fps = f"{p.fps.numerator}/{p.fps.denominator}"
    graph = [
        f"color=black:s={p.width}x{p.height}:r={fps},trim=end_frame={p.window.length},setsar=1[base0]"
    ]
    for i, item in enumerate(p.layers):
        x, y, w, h = _rectangle(clips[item.clip_id].picture, p)
        first = int(item.source_in * p.fps)
        last = first + item.span.length
        scale = "" if (w, h) == (p.width, p.height) else f"scale={w}:{h}:flags=bilinear,"
        start = item.span.start
        target = "v" if i == len(p.layers) - 1 else f"base{i + 1}"
        graph.append(
            f"[{inputs[item.asset]}:v:0]trim=start_frame={first}:end_frame={last},"
            f"{scale}setsar=1,settb=expr=1/({fps}),setpts=N+{start}[fg{i}]"
        )
        graph.append(
            f"[base{i}][fg{i}]overlay=x={x}:y={y}:eof_action=pass:repeatlast=0:"
            f"enable='between(n,{start},{item.span.end - 1})'[{target}]"
        )
    return ";".join(graph)


def cuts(p: Plan, inputs: dict[str, int], seq: Sequence) -> str:
    clips = {c.id: c for track in seq.tracks for c in track.clips}
    if any(clips[item.clip_id].picture != Picture() for item in p.layers):
        return _composite(p, inputs, clips)
    filters = []
    labels = []
    fps = f"{p.fps.numerator}/{p.fps.denominator}"

    def append(source):
        label = f"[cut{len(labels)}]"
        filters.append(f"{source},format=yuv420p,setsar=1,setpts=PTS-STARTPTS{label}")
        labels.append(label)

    def gap(n):
        if n:
            append(f"color=black:s={p.width}x{p.height}:r={fps},trim=end_frame={n}")

    pos = 0
    for item in p.video:
        gap(item.span.start - pos)
        first = int(item.source_in * p.fps)
        end = first + item.span.length
        append(f"[{inputs[item.asset]}:v:0]trim=start_frame={first}:end_frame={end}")
        pos = item.span.end
    gap(p.window.length - pos)
    filters.append(
        f"{''.join(labels)}concat=n={len(labels)}:v=1:a=0,settb=expr=1/({fps}),setpts=N[v]"
    )
    return ";".join(filters)
