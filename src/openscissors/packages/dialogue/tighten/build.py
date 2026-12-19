"""Compress eligible dialogue gaps as one atomic linked range extraction."""

import re
from fractions import Fraction

from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import RangeEdit
from openscissors.timing import FrameRange

_LAUGH = re.compile(r"(?:\[|\()?\s*(?:laughs?|laughter|giggles?|chuckles?|haha+|hehe+|哈哈)", re.I)
_BREATH = re.compile(r"(?:\[|\()?\s*(?:breath\w*|inhales?|exhales?|sighs?|\*breath)", re.I)


def _marker_kind(text):
    lowered = text.lower()
    if any(word in lowered for word in ("pause", "hold", "silence")):
        return "pause"
    if any(word in lowered for word in ("laugh", "giggle", "chuckle", "haha")):
        return "laughter"
    if any(word in lowered for word in ("breath", "inhale", "exhale", "sigh")):
        return "breath"
    return ""


def _regions_from_rows(rows, fps):
    runs = []
    for row in rows:
        if row["end"] is None:
            continue
        start, end = int(row["start"]), int(row["end"])
        if end <= start:
            continue
        if runs and start <= runs[-1]["end"]:
            runs[-1]["end"] = max(runs[-1]["end"], end)
            runs[-1]["last"] = row
        else:
            runs.append(
                {
                    "start": start,
                    "end": end,
                    "first": row,
                    "last": row,
                    "speaker": row.get("speaker", ""),
                    "text": row.get("text", ""),
                }
            )
    return runs


def _gap_blocker(ctx, seq, tracks, run, next_run, params):
    gap_start, gap_end = run["end"], next_run["start"]
    prev_text = (run["last"].get("text") or "") + " " + (run.get("text") or "")
    next_text = (next_run["first"].get("text") or "") + " " + (next_run.get("text") or "")
    prev_speaker = (run["last"].get("speaker") or "").strip()
    next_speaker = (next_run["first"].get("speaker") or "").strip()
    if (
        params.keep_speaker_handoffs
        and prev_speaker
        and next_speaker
        and prev_speaker != next_speaker
    ):
        return "speaker_handoff"
    if params.keep_laughter and (_LAUGH.search(prev_text) or _LAUGH.search(next_text)):
        return "laughter"
    if params.keep_breaths and (_BREATH.search(prev_text) or _BREATH.search(next_text)):
        return "breath"
    selected_ids = {track.id for track in tracks}
    for protection in seq.protected:
        if protection.tracks and not selected_ids.intersection(protection.tracks):
            continue
        if protection.span.end > gap_start and protection.span.start < gap_end:
            kind = _marker_kind(f"{protection.id} {protection.label}")
            if kind:
                return f"marked_{kind}" if params.keep_marked_pauses else "protected"
            return "protected"
    for marker in seq.markers:
        if not gap_start <= marker.at < gap_end:
            continue
        kind = _marker_kind(f"{marker.id} {marker.text}")
        if kind == "pause" and params.keep_marked_pauses:
            return "marked_pause"
        if kind == "laughter" and params.keep_laughter:
            return "marked_laughter"
        if kind == "breath" and params.keep_breaths:
            return "marked_breath"
    return ""


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    tracks = ctx.tracks()
    if not tracks:
        raise ValueError("dialogue.tighten requires at least one timeline track")
    track_ids = [track.id for track in tracks]
    report = ctx.observations(("speech", "word"), track_ids=track_ids)
    rows = report["occurrences"]
    words = [row for row in rows if row["kind"] == "word"]
    speech = [row for row in rows if row["kind"] == "speech"]
    chosen = words if words else speech
    runs = _regions_from_rows(chosen, fps)
    fallback = not bool(runs)
    if fallback:
        sources = []
        for track in tracks:
            for clip in track.clips:
                if not clip.enabled:
                    continue
                lo = max(clip.span.start, ctx.window.start if ctx.window else clip.span.start)
                hi = min(clip.span.end, ctx.window.end if ctx.window else clip.span.end)
                if lo < hi:
                    runs.append(
                        {
                            "start": lo,
                            "end": hi,
                            "first": {"speaker": "", "text": ""},
                            "last": {"speaker": "", "text": ""},
                        }
                    )
        runs.sort(key=lambda item: item["start"])
    else:
        sources = [row["source"] for row in chosen]

    max_gap_frames = Fraction(params.max_gap_ms, 1000) * fps
    target_frames = round(Fraction(params.target_gap_ms, 1000) * fps)
    max_handle = round(Fraction(params.handle_ms, 1000) * fps)
    edits = []
    kept: dict[str, int] = {}
    for left, right in zip(runs, runs[1:], strict=False):
        gap_frames = right["start"] - left["end"]
        if gap_frames <= max_gap_frames or gap_frames <= 0:
            continue
        if ctx.window is not None and not (
            left["end"] >= ctx.window.start and right["start"] <= ctx.window.end
        ):
            continue
        blocker = _gap_blocker(ctx, seq, tracks, left, right, params)
        if blocker:
            kept[blocker] = kept.get(blocker, 0) + 1
            continue
        target = min(gap_frames, target_frames)
        excess = gap_frames - target
        if excess <= 0:
            continue
        left_keep = min(max_handle, target // 2)
        right_keep = target - left_keep
        cut_start = left["end"] + left_keep
        cut_end = right["start"] - right_keep
        if cut_end <= cut_start:
            continue
        removal = FrameRange(start=cut_start, end=cut_end)
        # Protected ranges pin timeline frames: an extract ripples everything after
        # the cut, so any cut before a protection end would move its coverage.
        blocked = False
        for protection in seq.protected:
            if protection.tracks and not set(protection.tracks).intersection(track_ids):
                continue
            if protection.span.end > removal.start:
                blocked = True
                break
        if blocked:
            kept["protected"] = kept.get("protected", 0) + 1
            continue
        edits.append(
            {
                "gap": (left["end"], right["start"]),
                "removal": removal,
                "gap_frames": gap_frames,
                "removed_frames": removal.length,
                "left_handle": left_keep,
                "right_handle": right_keep,
                "target_frames": target,
            }
        )

    operations = ()
    affected = ()
    hints = []
    tasks = []
    if edits:
        spans = tuple(item["removal"] for item in edits)
        operations = (
            RangeEdit(
                sequence=seq.id,
                spans=spans,
                tracks=tuple(track_ids),
                mode="extract",
            ),
        )
        affected = spans
        if params.room_tone:
            hints.append(
                InspectionHint(
                    kind="room_tone",
                    reason=(
                        "Grouped extraction leaves clean cut edges; review room-tone bridges and "
                        "suggested fades around the retained handles."
                    ),
                    commands=("inspect listen --solo " + track_ids[0], "inspect plan"),
                    range=FrameRange(
                        start=spans[0].start,
                        end=min(seq.duration_frames, spans[-1].end),
                    )
                    if seq.duration_frames
                    else None,
                    details={
                        "handles_ms": params.handle_ms,
                        "fade_ms": params.fade_ms,
                        "edits": len(edits),
                    },
                )
            )
        hints.append(
            InspectionHint(
                kind="inspect",
                reason="Review retained handles and removed spans before rendering.",
                commands=("inspect plan", "inspect listen"),
                details={"removed_frames": sum(span.length for span in spans)},
            )
        )
    if fallback:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason="No speech observations were available; audio/word analysis would allow gap detection.",
                commands=("observe query --timeline --kind speech",),
                fallback=True,
                details={"tracks": track_ids},
            )
        )
        assets = sorted(
            {
                clip.asset
                for track in tracks
                for clip in track.clips
                if clip.enabled and track.kind == "audio"
            }
        )
        for asset in assets:
            tasks.append(
                TaskRequest(
                    kind="analysis",
                    asset=asset,
                    stream="audio",
                    provider="vad",
                    description="Detect speech regions for dialogue tightening.",
                )
            )
    if kept:
        hints.append(
            InspectionHint(
                kind="review",
                reason="Some eligible gaps were intentionally kept.",
                details={"counts": {key: value for key, value in sorted(kept.items())}},
            )
        )

    metadata = {
        "edits": [
            {
                "gap_start": item["gap"][0],
                "gap_end": item["gap"][1],
                "cut_start": item["removal"].start,
                "cut_end": item["removal"].end,
                "gap_frames": item["gap_frames"],
                "removed_frames": item["removed_frames"],
                "target_frames": item["target_frames"],
                "handles": {
                    "before_frames": item["left_handle"],
                    "after_frames": item["right_handle"],
                    "fade_frames": round(Fraction(params.fade_ms, 1000) * fps),
                },
                "room_tone": params.room_tone,
            }
            for item in edits
        ],
        "kept": {key: value for key, value in sorted(kept.items())},
        "kept_speaker_handoffs": kept.get("speaker_handoff", 0),
        "kept_marked_pauses": kept.get("marked_pause", 0),
        "removed_frames": sum(item["removed_frames"] for item in edits),
        "tracks": track_ids,
        "sources": sources[:64],
        "stale": report["stale"],
        "fallback": fallback,
    }
    return Proposal(
        operations=operations,
        tasks=tuple(tasks),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
