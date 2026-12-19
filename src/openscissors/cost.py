"""Report which spans changed between two snapshots and what a preview costs."""

import hashlib
import json
from pathlib import Path

from .model import Project
from .timing import FrameRange
from .video import region_spec


def _merge(spans: list[dict]) -> list[dict]:
    merged = []
    for span in sorted(spans, key=lambda item: (item["start"], item["end"])):
        if merged and span["start"] <= merged[-1]["end"]:
            merged[-1]["end"] = max(merged[-1]["end"], span["end"])
        else:
            merged.append({"start": span["start"], "end": span["end"]})
    for span in merged:
        span["frames"] = span["end"] - span["start"]
    return merged


def _clip(span: FrameRange, window: FrameRange) -> FrameRange | None:
    return span.intersect(window)


def _cue_changes(before_seq, after_seq, window: FrameRange) -> dict:
    styles_changed = [s.model_dump(mode="json") for s in before_seq.styles] != [
        s.model_dump(mode="json") for s in after_seq.styles
    ]
    before = [(cue.model_dump_json(), cue) for cue in before_seq.cues]
    after = [(cue.model_dump_json(), cue) for cue in after_seq.cues]
    before_keys = {key for key, _ in before}
    after_keys = {key for key, _ in after}
    entries = []
    spans = []
    for key, cue in before:
        if key not in after_keys:
            span = _clip(cue.span, window)
            if span is not None:
                entries.append(
                    {"change": "removed", "span": span.model_dump(), "text": cue.text}
                )
                spans.append({"start": span.start, "end": span.end})
    for key, cue in after:
        if key not in before_keys:
            span = _clip(cue.span, window)
            if span is not None:
                entries.append(
                    {"change": "added", "span": span.model_dump(), "text": cue.text}
                )
                spans.append({"start": span.start, "end": span.end})
    if styles_changed:
        seen = set()
        for cue in (*before_seq.cues, *after_seq.cues):
            span = _clip(cue.span, window)
            if span is None:
                continue
            marker = (span.start, span.end)
            if marker in seen:
                continue
            seen.add(marker)
            entries.append(
                {"change": "style", "span": span.model_dump(), "text": cue.text}
            )
            spans.append({"start": span.start, "end": span.end})
    merged = _merge(spans)
    frames = sum(span["frames"] for span in merged)
    return {
        "changed": bool(entries),
        "styles_changed": styles_changed,
        "added": sum(entry["change"] == "added" for entry in entries),
        "removed": sum(entry["change"] == "removed" for entry in entries),
        "entries": entries,
        "changed_spans": merged,
        "changed_frames": frames,
    }


def _audio_key(project: Project, seq, root: Path) -> str:
    parts = [
        str(seq.fps),
        str(seq.sample_rate),
        str(seq.lufs),
        seq.master.model_dump_json(),
        str(seq.duration_frames),
    ]
    for track in seq.tracks:
        if track.kind != "audio":
            continue
        parts.append(track.model_dump_json())
        for clip in track.clips:
            asset = project.asset(clip.asset)
            path = root / asset.path
            if path.is_file():
                stat = path.stat()
                parts.append(
                    f"{asset.id}:{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"
                )
            else:
                parts.append(f"{asset.id}:{asset.path}")
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def change_report(
    before: Project,
    after: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
) -> dict:
    """Compare video region digests, caption spans and audio inputs."""
    root = Path(root)
    before_seq = before.sequence(sequence)
    after_seq = after.sequence(sequence)
    if not after_seq.duration_frames:
        raise ValueError("Cannot plan an empty sequence")
    resolved = (
        FrameRange.model_validate(window)
        if window is not None
        else FrameRange(start=0, end=after_seq.duration_frames)
    )
    if resolved.end > after_seq.duration_frames:
        raise ValueError("Window exceeds sequence duration")
    if resolved.start < 0:
        raise ValueError("Window must start at or after frame zero")
    step = max(1, round(after_seq.fps * 2))
    cache = root / ".osc" / "frames"
    regions = []
    changed = []
    hit_regions = hit_frames = miss_regions = miss_frames = 0
    hit_bytes = 0
    for start in range(resolved.start // step * step, resolved.end, step):
        region = FrameRange(
            start=max(start, resolved.start), end=min(start + step, resolved.end)
        )
        _, _, before_digest = region_spec(
            before, before_seq, region, root, preview=True
        )
        _, _, after_digest = region_spec(after, after_seq, region, root, preview=True)
        differs = before_digest != after_digest
        target = cache / f"{after_digest}.zip"
        cached = target.is_file()
        size = target.stat().st_size if cached else 0
        if cached:
            hit_regions += 1
            hit_frames += region.length
            hit_bytes += size
        else:
            miss_regions += 1
            miss_frames += region.length
        if differs:
            changed.append({"start": region.start, "end": region.end})
        regions.append(
            {
                "start": region.start,
                "end": region.end,
                "length": region.length,
                "changed": differs,
                "digest_before": before_digest,
                "digest_after": after_digest,
                "cached": cached,
            }
        )
    changed_spans = _merge(changed)
    changed_frames = sum(span["frames"] for span in changed_spans)
    captions = _cue_changes(before_seq, after_seq, resolved)
    before_audio = _audio_key(before, before_seq, root)
    after_audio = _audio_key(after, after_seq, root)
    audio_changed = before_audio != after_audio
    audio_frames = resolved.length if audio_changed else 0
    audio_samples = (
        after_seq.sample_at(resolved.end) - after_seq.sample_at(resolved.start)
        if audio_changed
        else 0
    )
    visual = _merge(
        [
            *changed_spans,
            *[
                {"start": span["start"], "end": span["end"]}
                for span in captions["changed_spans"]
            ],
        ]
    )
    visual_frames = sum(span["frames"] for span in visual)
    total = resolved.length
    return {
        "sequence": sequence,
        "window": {
            "start": resolved.start,
            "end": resolved.end,
            "frames": total,
            "seconds": float(total / after_seq.fps),
        },
        "fps": str(after_seq.fps),
        "step": step,
        "regions": regions,
        "video": {
            "changed_spans": changed_spans,
            "changed_frames": changed_frames,
            "cache": {
                "hit_regions": hit_regions,
                "miss_regions": miss_regions,
                "hit_frames": hit_frames,
                "miss_frames": miss_frames,
                "hit_bytes": hit_bytes,
            },
        },
        "captions": captions,
        "audio": {
            "changed": audio_changed,
            "reencode_frames": audio_frames,
            "reencode_samples": audio_samples,
        },
        "delivery": {
            "frames": total,
            "visual_changed_spans": visual,
            "visual_changed_frames": visual_frames,
            "visual_unchanged_frames": total - visual_frames,
            "requires_encode": bool(
                changed_frames or captions["changed"] or audio_changed
            ),
        },
        "changed": bool(changed_frames or captions["changed"] or audio_changed),
    }
