"""Track a source region using sparse optical flow and forward/backward rejection."""

from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np

from .edit import Visual, _change
from .effects import Key, Mask
from .model import Project
from .video import Reader, source_frame


def track_region(
    project: Project,
    root: Path,
    sequence: str,
    track: str,
    clip_id: str,
    box: tuple[float, float, float, float],
    start: int | None = None,
    end: int | None = None,
    step: int = 3,
):
    seq = project.sequence(sequence)
    clip = next(
        (
            c
            for t in seq.tracks
            if t.id == track and t.kind == "video"
            for c in t.clips
            if c.id == clip_id
        ),
        None,
    )
    if clip is None:
        raise ValueError("Expected a video clip")
    x, y, w, h = box
    start = clip.span.start if start is None else start
    end = clip.span.end if end is None else end
    if not (
        0 <= x < x + w <= 1
        and 0 <= y < y + h <= 1
        and clip.span.start <= start < end <= clip.span.end
        and step > 0
    ):
        raise ValueError("Invalid tracking range or normalized x,y,width,height")
    asset = project.asset(clip.asset)
    if asset.kind != "media":
        raise ValueError("Tracking requires a recorded media clip")
    keys = []
    lost = None
    with ExitStack() as stack:
        reader = Reader(stack, root / asset.path)

        def frame(n):
            im = source_frame(reader, clip, seq, n)
            return cv2.cvtColor(np.rot90(im, asset.info.rotation // 90), cv2.COLOR_RGB2GRAY)

        prev = frame(start)
        height, width = prev.shape
        center = np.array([(x + w / 2) * width, (y + h / 2) * height])
        for n in range(start, end):
            if n > start:
                current = frame(n)
                mask = np.zeros_like(prev)
                a, b = center.astype(int)
                dx, dy = round(width * w / 2), round(height * h / 2)
                cv2.rectangle(mask, (a - dx, b - dy), (a + dx, b + dy), 255, -1)
                pts = cv2.goodFeaturesToTrack(prev, 100, 0.01, 3, mask=mask)
                if pts is None or len(pts) < 3:
                    lost = n
                    break
                dest, ok, _ = cv2.calcOpticalFlowPyrLK(prev, current, pts, None)
                back, ok2, _ = cv2.calcOpticalFlowPyrLK(current, prev, dest, None)
                good = (ok & ok2).ravel().astype(bool) & (
                    np.linalg.norm(back - pts, axis=2).ravel() < 1.5
                )
                if good.sum() < max(3, len(pts) * 0.35):
                    lost = n
                    break
                center += np.median((dest - pts)[good, 0], axis=0)
                prev = current
            if (n - start) % step == 0 or n == end - 1:
                for channel, val in zip(
                    ("mask_x", "mask_y"), center / [width, height], strict=True
                ):
                    keys.append(
                        Key(
                            channel=channel,
                            frame=n - clip.span.start,
                            value=float(np.clip(val, 0, 1)),
                        )
                    )
    m = clip.picture.mask or Mask(action="blur")
    keep = [
        k
        for k in clip.picture.keys
        if not k.channel.startswith("mask_")
        or not start <= k.frame + clip.span.start < (lost or end)
    ]
    picture = _change(clip.picture, mask=_change(m, width=w, height=h), keys=(*keep, *keys))
    op = Visual(sequence=sequence, track=track, clip_id=clip_id, settings=picture)
    return {"lost_at": lost, "operations": [op.model_dump(mode="json", exclude_unset=False)]}
