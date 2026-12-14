"""PTS-aware video sampling and bounded, independently reusable preview regions."""

import hashlib
import json
import os
import tempfile
import zipfile
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path

import av
import cv2
import numpy as np

from .composite import layer, transition
from .model import Clip, Project, Sequence
from .timing import FrameRange


class Reader:
    def __init__(self, stack: ExitStack, path: Path):
        self.file = stack.enter_context(av.open(str(path)))
        self.stream = self.file.streams.video[0]
        self.origin = self.stream.start_time or 0
        self.frames = None
        self.left = self.right = None

    def _next(self):
        return next((f for f in self.frames if f.pts is not None), None)

    def sample(self, seconds: Fraction, mode: str = "nearest"):
        pts = self.origin + seconds / self.stream.time_base
        # Decode forward from the preceding keyframe. Never assume a CFR frame number.
        if (
            self.left is None
            or pts < self.left.pts
            or (pts - self.left.pts) * self.stream.time_base > 2
        ):
            self.file.seek(max(self.origin, int(pts)), stream=self.stream, backward=True)
            self.frames = self.file.decode(self.stream)
            self.left = self._next()
            if self.left is None:
                raise ValueError(f"No decodable picture at {seconds}s")
            self.right = self._next()
        while self.right is not None and self.right.pts <= pts:
            self.left, self.right = self.right, self._next()
        a, b = self.left, self.right
        if b is None or pts <= a.pts:
            return a.to_ndarray(format="rgb24")
        weight = float((pts - a.pts) / (b.pts - a.pts))
        if mode == "nearest":
            return (a if weight <= 0.5 else b).to_ndarray(format="rgb24")
        x, y = (f.to_ndarray(format="rgb24") for f in (a, b))
        if mode == "flow":
            x, y = _warp_pair(x, y, weight)
        return cv2.addWeighted(x, 1 - weight, y, weight, 0)


def _warp_pair(x, y, w):
    a, b = (cv2.cvtColor(im, cv2.COLOR_RGB2GRAY) for im in (x, y))
    grid = np.dstack(np.meshgrid(np.arange(a.shape[1]), np.arange(a.shape[0]))).astype(
        np.float32
    )

    def warp(image, start, end, t):
        flow = cv2.calcOpticalFlowFarneback(start, end, None, 0.5, 3, 15, 3, 5, 1.2, 0)
        return cv2.remap(
            image, grid - t * flow, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
        )

    return warp(x, a, b, w), warp(y, b, a, 1 - w)


def source_frame(reader: Reader, c: Clip, seq: Sequence, n: int):
    # A reverse interval starts at its exclusive source out-point.
    left, right = c.map_time(n, seq.fps), c.map_time(n + 1, seq.fps)
    return reader.sample(min(left, right), c.interpolation)


def region_clips(track, region):
    selected = {c.id for c in track.clips if c.enabled and c.span.intersect(region)}
    for a, b in zip(track.clips, track.clips[1:], strict=False):
        if a.enabled and b.enabled and b.transition:
            start = b.span.start - b.transition.frames // 2
            if start < region.end and start + b.transition.frames > region.start:
                selected.update([a.id, b.id])
    return [c for c in track.clips if c.id in selected]


def compose(seq, n, layers, read, root):
    canvas = np.zeros((seq.height, seq.width, 3), np.uint8)

    def paint(c):
        return layer(canvas, read(c, n), c.picture, n - c.span.start, root)

    for clips in layers:
        for a, b in zip(clips, clips[1:], strict=False):
            if b.transition and a.span.end == b.span.start:
                length = b.transition.frames
                j = n - b.span.start + length // 2
                if 0 <= j < length:
                    canvas = transition(
                        paint(a), paint(b), b.transition.kind, (j + 1) / (length + 1)
                    )
                    break
        else:
            for c in clips:
                if c.span.start <= n < c.span.end:
                    canvas = paint(c)
                    break
    return canvas


def frames(
    project: Project,
    seq: Sequence,
    window: FrameRange,
    root: Path,
    preview: bool = False,
    stats: dict | None = None,
):
    """Cache RGB before encoding. Preview audio always uses the continuous mix."""
    stats = stats if stats is not None else {}
    stats.update(hits=0, misses=0)
    cache = root / ".osc" / "frames"
    if preview:
        cache.mkdir(parents=True, exist_ok=True)
    step = max(1, round(seq.fps * 2))
    with ExitStack() as stack:
        readers = {}
        paths = {}

        def read(c, n):
            path = paths[c.id]
            if c.id not in readers:
                readers[c.id] = Reader(stack, path)
            image = source_frame(readers[c.id], c, seq, n)
            info = project.asset(c.asset).info
            if info.rotation and path == root / project.asset(c.asset).path:
                image = np.rot90(image, info.rotation // 90).copy()
            return image

        for start in range(window.start // step * step, window.end, step):
            region = FrameRange(
                start=max(start, window.start), end=min(start + step, window.end)
            )
            layers = [
                region_clips(t, region) for t in seq.tracks if t.kind == "video" and not t.muted
            ]
            key = ["rgb-v2", seq.width, seq.height, str(seq.fps), region.start, region.end]
            for group in layers:
                key.append("layer")
                for c in group:
                    asset = project.asset(c.asset)
                    path = root / asset.path
                    if preview and asset.proxy and (root / asset.proxy).is_file():
                        path = root / asset.proxy
                    paths[c.id] = path
                    if lut := c.picture.grade.lut:
                        key.append((root / lut).stat().st_mtime_ns)
                    stat = path.stat()
                    key.extend(
                        (
                            c.model_dump_json(),
                            str(path.resolve()),
                            stat.st_size,
                            stat.st_mtime_ns,
                            asset.info.rotation,
                        )
                    )
            digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            target = cache / f"{digest}.zip"
            numbers = range(region.start, region.end)
            if preview and target.exists():
                stats["hits"] += 1
                with zipfile.ZipFile(target) as archive:
                    for n in numbers:
                        yield archive.read(str(n))
            elif preview:
                stats["misses"] += 1
                with tempfile.TemporaryDirectory(dir=cache) as tmp:
                    path = Path(tmp) / "frames.zip"
                    with zipfile.ZipFile(
                        path, "w", zipfile.ZIP_DEFLATED, compresslevel=1
                    ) as archive:
                        for n in numbers:
                            data = compose(seq, n, layers, read, root).tobytes()
                            archive.writestr(str(n), data)
                            yield data
                    os.replace(path, target)
            else:
                for n in numbers:
                    yield compose(seq, n, layers, read, root).tobytes()
