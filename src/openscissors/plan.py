"""Resolve a timeline window into source reads, independently of any media backend."""

from .model import Clip, Id, Sequence
from .timing import Clock, Count, Frame, FrameRange, Rational, Record


class Read(Record):
    clip_id: Id
    asset: Id
    source_in: Rational
    # Offsets are relative to the requested window.
    span: FrameRange


class Plan(Clock):
    width: Count
    height: Count
    window: FrameRange
    video: tuple[Read, ...]
    audio: tuple[Read, ...]
    samples: Frame

    def sample_offset(self, frame: int) -> int:
        return self.sample_at(self.window.start + frame) - self.sample_at(self.window.start)

    def source_sample(self, item: Read) -> int:
        """Preserve sample phase when cutting a read or starting a preview mid-clip."""
        frame = self.window.start + item.span.start
        # Quantize the fixed offset of the two clocks only once. Rounding each
        # source start separately can skip or repeat a sample at 30000/1001.
        offset = round((item.source_in - frame / self.fps) * self.sample_rate)
        return max(0, self.sample_at(frame) + offset)


def plan(seq: Sequence, window: FrameRange | None = None) -> Plan:
    """Resolve opaque video from the highest track and retain all audio layers.

    Missing video or audio denotes black or silence. A preview uses the same
    source clock as the corresponding section of a full export.
    """
    if not seq.duration_frames:
        raise ValueError("Cannot plan an empty sequence")
    window = window or FrameRange(start=0, end=seq.duration_frames)
    if window.end > seq.duration_frames:
        raise ValueError("Window exceeds sequence duration")

    def read(clip: Clip, start: int, end: int) -> Read:
        return Read(
            clip_id=clip.id,
            asset=clip.asset,
            source_in=clip.source_time(start, seq.fps),
            span=FrameRange(start=start - window.start, end=end - window.start),
        )

    # At a shared cut boundary, expire the outgoing clip before activating the next.
    events: dict[int, list[tuple[int, Clip | None]]] = {}
    audio = []
    for layer, track in enumerate(seq.tracks):
        if track.muted:
            continue
        for clip in track.clips:
            if not clip.enabled:
                continue
            span = window.intersect(clip.span)
            if span is None:
                continue
            if track.kind == "audio":
                audio.append(read(clip, span.start, span.end))
            else:
                events.setdefault(span.start, []).append((layer, clip))
                events.setdefault(span.end, []).append((layer, None))

    video = []
    active: dict[int, Clip] = {}
    previous = None
    start = window.start
    for boundary in sorted(events):
        for layer, clip in events[boundary]:
            if clip is None:
                del active[layer]
            else:
                active[layer] = clip
        visible = active[max(active)] if active else None
        if visible is not previous:
            if previous is not None:
                video.append(read(previous, start, boundary))
            previous, start = visible, boundary

    return Plan(
        fps=seq.fps,
        sample_rate=seq.sample_rate,
        width=seq.width,
        height=seq.height,
        window=window,
        video=video,
        audio=audio,
        samples=seq.sample_at(window.end) - seq.sample_at(window.start),
    )
