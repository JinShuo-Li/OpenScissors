"""Compress qualifying silence gaps as one atomic linked range extraction."""

from fractions import Fraction

from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import RangeEdit
from openscissors.timing import FrameRange


def _runs(rows):
    ordered = sorted(
        rows,
        key=lambda row: (
            int(row["start"]),
            int(row["end"]) if row.get("end") is not None else int(row["start"]),
            str(row.get("observation", "")),
        ),
    )
    runs = []
    for row in ordered:
        if row["end"] is None:
            continue
        start, end = int(row["start"]), int(row["end"])
        if end <= start:
            continue
        if runs and start <= runs[-1]["end"]:
            runs[-1]["end"] = max(runs[-1]["end"], end)
            runs[-1]["last"] = row
            runs[-1]["speakers"].add(str(row.get("speaker") or "").strip())
        else:
            runs.append(
                {
                    "start": start,
                    "end": end,
                    "first": row,
                    "last": row,
                    "speakers": {str(row.get("speaker") or "").strip()},
                }
            )
    return runs


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    tracks = ctx.tracks()
    if not tracks:
        raise ValueError("dialogue.pause_compress requires at least one selected track")
    track_ids = [track.id for track in tracks]
    selected = set(track_ids)
    report = ctx.observations(("speech", "word"), track_ids=track_ids)
    rows = report["occurrences"]
    words = [row for row in rows if row["kind"] == "word" and str(row.get("text") or "").strip()]
    speech = [row for row in rows if row["kind"] == "speech"]
    chosen = words if words else speech
    fallback = not bool(chosen)
    if fallback:
        assets = sorted(
            {
                clip.asset
                for track in tracks
                if track.kind == "audio"
                for clip in track.clips
                if clip.enabled and ctx.project.asset(clip.asset).kind == "media"
            }
        )
        tasks = tuple(
            TaskRequest(
                kind="analysis",
                asset=asset,
                stream="audio",
                provider="vad",
                description="Detect speech regions to compress pauses.",
            )
            for asset in assets
        )
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "No speech or word observations were available; no pauses were compressed. "
                    "Import a transcript or run local speech analysis and apply again."
                ),
                commands=("observe query --timeline --kind speech", "analyze"),
                fallback=True,
                details={"assets": assets},
            ),
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=tasks,
            affected=(),
            hints=hints,
            metadata={
                "pauses_found": 0,
                "compressed": 0,
                "skipped": 0,
                "removed_frames": 0,
                "removed_spans": [],
                "fallback": True,
                "missing_observations": True,
                "observation_kind": None,
            },
        )

    runs = _runs(chosen)
    min_pause = Fraction(params.min_pause_ms, 1000) * fps
    target_frames = round(Fraction(params.target_pause_ms, 1000) * fps)
    handle_frames = round(Fraction(params.handle_ms, 1000) * fps)
    edits = []
    skipped = {}
    found = 0
    for left, right in zip(runs, runs[1:], strict=False):
        gap_start, gap_end = left["end"], right["start"]
        gap_frames = gap_end - gap_start
        if gap_frames <= 0 or gap_frames < min_pause:
            continue
        if ctx.window is not None and not (
            gap_end > ctx.window.start and gap_start < ctx.window.end
        ):
            continue
        found += 1
        if target_frames >= gap_frames:
            skipped["already_short"] = skipped.get("already_short", 0) + 1
            continue
        if not params.compress_speaker_handoffs:
            left_speakers = {item for item in left["speakers"] if item}
            right_speakers = {item for item in right["speakers"] if item}
            if left_speakers and right_speakers and left_speakers.isdisjoint(right_speakers):
                skipped["speaker_handoff"] = skipped.get("speaker_handoff", 0) + 1
                continue
        if params.respect_markers and any(
            gap_start <= marker.at < gap_end for marker in seq.markers
        ):
            skipped["marker"] = skipped.get("marker", 0) + 1
            continue
        left_keep = min(handle_frames, target_frames // 2)
        right_keep = target_frames - left_keep
        cut_start = gap_start + left_keep
        cut_end = gap_end - right_keep
        if cut_end <= cut_start:
            skipped["no_room"] = skipped.get("no_room", 0) + 1
            continue
        removal = FrameRange(start=cut_start, end=cut_end)
        blocked = False
        overlapping = False
        for protection in seq.protected:
            if protection.tracks and not selected.intersection(protection.tracks):
                continue
            if protection.span.intersect(FrameRange(start=gap_start, end=gap_end)):
                overlapping = True
                break
            if protection.span.end > removal.start:
                blocked = True
                break
        if overlapping or blocked:
            skipped["protected"] = skipped.get("protected", 0) + 1
            continue
        edits.append(
            {
                "gap": (gap_start, gap_end),
                "removal": removal,
                "gap_frames": gap_frames,
                "removed_frames": removal.length,
                "left_handle": left_keep,
                "right_handle": right_keep,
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
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Review new cut edges for clipped consonants, breathing or abrupt jumps. "
                    "The extraction ripples all selected tracks together to preserve sync."
                ),
                commands=("inspect listen", "inspect plan"),
                range=FrameRange(start=spans[0].start, end=spans[-1].end),
            )
        )
    elif found:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Qualifying pauses were protected, marked or already shorter than the target; "
                    "no timeline ranges were removed."
                ),
                commands=("inspect plan", "query timeline"),
                details={"skipped": skipped},
            )
        )
    else:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "No silence gaps exceeded min_pause_ms inside the selection; relax "
                    "min_pause_ms or widen the selected range."
                ),
                commands=("observe query --timeline --kind speech",),
                details={"min_pause_ms": params.min_pause_ms},
            )
        )
    metadata = {
        "pauses_found": found,
        "compressed": len(edits),
        "skipped": sum(skipped.values()),
        "skipped_by_reason": skipped,
        "removed_frames": sum(item["removed_frames"] for item in edits),
        "removed_spans": [
            {"start": item["removal"].start, "end": item["removal"].end}
            for item in edits
        ],
        "pauses": [
            {
                "gap_start": item["gap"][0],
                "gap_end": item["gap"][1],
                "removed": [item["removal"].start, item["removal"].end],
                "left_handle": item["left_handle"],
                "right_handle": item["right_handle"],
            }
            for item in edits
        ],
        "target_pause_ms": params.target_pause_ms,
        "observation_kind": "word" if words else "speech",
        "fallback": False,
        "missing_observations": False,
    }
    return Proposal(
        operations=operations,
        generated=(),
        tasks=tuple(tasks),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
