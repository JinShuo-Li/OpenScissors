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


def eligible(project, seq: Sequence, p: Plan, root: Path) -> bool:
    if (
        seq.background != "#000000"
        or seq.cues
        or p.window.length < 2
        or not p.video
        or len(p.video) > 128
    ):
        return False
    clips = {c.id: c for t in seq.tracks for c in t.clips}
    for item in p.layers:
        c = clips[item.clip_id]
        if (
            item.nested
            or c.picture != Picture()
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
        if info.alpha:
            return False
        if (info.width, info.height, info.fps, info.rotation) != (p.width, p.height, p.fps, 0):
            return False
        path = (root / asset.path).resolve(strict=True)
        stat = path.stat()
        if not _regular(path, stat.st_mtime_ns, stat.st_size, p.fps):
            return False
    return True


def cuts(p: Plan, inputs: dict[str, int]) -> str:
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
