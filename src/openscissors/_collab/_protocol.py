"""Canonical digests, resource diffs, and operation-effect helpers."""


import json

from ..model import Project
from ..timing import FrameRange
from ._models import InvalidRequestError


def _canonical_json(data) -> str:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _copy(data):
    return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))


def _project_digest(project: Project) -> str:
    import hashlib

    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def _snapshot_index(project: Project):
    tracks = {}
    clips = {}
    sequences = {}
    for seq in project.sequences:
        sequences[seq.id] = seq.model_dump(mode="json", exclude={"tracks"})
        for track in seq.tracks:
            tracks[(seq.id, track.id)] = track.model_dump(
                mode="json", exclude={"clips"}
            )
            for clip in track.clips:
                clips[(seq.id, track.id, clip.id)] = clip.model_dump(mode="json")
    return sequences, tracks, clips


def project_diff_resources(
    before: Project | None, after: Project
) -> tuple[list[str], list[str], list[str]]:
    """Return changed track IDs, clip IDs and resource keys between snapshots."""
    track_ids: set[str] = set()
    clip_ids: set[str] = set()
    resources: set[str] = set()
    after_seq, after_tracks, after_clips = _snapshot_index(after)
    if before is None:
        for seq_id in after_seq:
            resources.add(f"sequence:{seq_id}")
        for (_seq_id, track_id), _ in after_tracks.items():
            track_ids.add(track_id)
            resources.add(f"track:{track_id}")
        for (_seq_id, track_id, clip_id), _ in after_clips.items():
            track_ids.add(track_id)
            clip_ids.add(clip_id)
            resources.add(f"clip:{clip_id}")
        for asset in after.assets:
            resources.add(f"asset:{asset.id}")
        if after.observations:
            resources.add("observations")
        if after.components:
            resources.add("components")
        if after.sequences:
            resources.add("project")
        return sorted(track_ids), sorted(clip_ids), sorted(resources)
    before_seq, before_tracks, before_clips = _snapshot_index(before)
    for key in set(before_tracks) | set(after_tracks):
        seq_id, track_id = key
        if before_tracks.get(key) != after_tracks.get(key):
            track_ids.add(track_id)
            resources.add(f"track:{track_id}")
    for key in set(before_clips) | set(after_clips):
        seq_id, track_id, clip_id = key
        if before_clips.get(key) != after_clips.get(key):
            track_ids.add(track_id)
            clip_ids.add(clip_id)
            resources.add(f"track:{track_id}")
            resources.add(f"clip:{clip_id}")
    for key in set(before_seq) | set(after_seq):
        seq_id = key
        if before_seq.get(key) != after_seq.get(key):
            resources.add(f"sequence:{seq_id}")
    before_assets = {a.id: a.model_dump(mode="json") for a in before.assets}
    after_assets = {a.id: a.model_dump(mode="json") for a in after.assets}
    for key in set(before_assets) | set(after_assets):
        if before_assets.get(key) != after_assets.get(key):
            resources.add(f"asset:{key}")
    if [o.model_dump(mode="json") for o in before.observations] != [
        o.model_dump(mode="json") for o in after.observations
    ]:
        resources.add("observations")
    if [c.model_dump(mode="json") for c in before.components] != [
        c.model_dump(mode="json") for c in after.components
    ]:
        resources.add("components")
    return sorted(track_ids), sorted(clip_ids), sorted(resources)


def _find_clip(project: Project | None, sequence: str, track_id: str, clip_id: str):
    if project is None:
        return None
    try:
        seq = project.sequence(sequence)
    except ValueError:
        return None
    for track in seq.tracks:
        if track.id != track_id:
            continue
        for clip in track.clips:
            if clip.id == clip_id:
                return clip
    return None


_CLIP_OPS = {
    "move",
    "trim",
    "split",
    "join",
    "replace",
    "remove",
    "bind",
    "picture",
    "transition",
    "enable",
    "slip",
    "roll",
    "slide",
    "retime",
    "retime_segments",
}


def operation_effects(project: Project, operations) -> dict:
    """Conservatively describe tracks, spans, clips and resources an edit touches."""
    tracks: set[str] = set()
    clips: set[str] = set()
    spans: list[tuple[str, str, FrameRange | None]] = []
    resources: set[str] = set()

    def add_span(sequence: str, track: str, span: FrameRange | None) -> None:
        tracks.add(track)
        resources.add(f"track:{track}")
        spans.append((sequence, track, span))

    for op in operations:
        kind = getattr(op, "op", "")
        if kind in _CLIP_OPS:
            sequence = getattr(op, "sequence", "main")
            track_id = getattr(op, "track", "")
            clip_id = getattr(op, "clip_id", "")
            tracks.add(track_id)
            clips.add(clip_id)
            resources.add(f"track:{track_id}")
            resources.add(f"clip:{clip_id}")
            clip = _find_clip(project, sequence, track_id, clip_id)
            span = clip.span if clip is not None else None
            spans.append((sequence, track_id, span))
            if kind == "move" and clip is not None:
                at = getattr(op, "at", clip.span.start)
                spans.append(
                    (
                        sequence,
                        track_id,
                        FrameRange(start=at, end=at + clip.span.length),
                    )
                )
            elif kind == "trim":
                spans.append((sequence, track_id, op.span))
            elif kind == "retime":
                if clip is not None and getattr(op, "duration", None):
                    start = clip.span.start
                    spans.append(
                        (
                            sequence,
                            track_id,
                            FrameRange(start=start, end=start + op.duration),
                        )
                    )
                if getattr(op, "ripple", False):
                    spans.append((sequence, track_id, None))
            elif kind == "remove" and getattr(op, "ripple", False):
                spans.append((sequence, track_id, None))
            elif kind in ("roll", "slide"):
                spans.append((sequence, track_id, None))
            elif kind == "retime_segments":
                for other_id in getattr(op, "replace", ()):
                    clips.add(other_id)
                    resources.add(f"clip:{other_id}")
                    other = _find_clip(project, sequence, track_id, other_id)
                    if other is not None:
                        spans.append((sequence, track_id, other.span))
                for segment in getattr(op, "segments", ()):
                    clips.add(segment.id)
                    resources.add(f"clip:{segment.id}")
                    spans.append((sequence, track_id, segment.span))
            elif kind == "split":
                clip_obj = getattr(op, "clip_id", None)
                if clip_obj is not None:
                    clips.add(getattr(op, "right_id", clip_obj))
                    resources.add(f"clip:{getattr(op, 'right_id', clip_obj)}")
        elif kind in ("insert", "overwrite", "lift", "extract"):
            sequence = getattr(op, "sequence", "main")
            track_id = getattr(op, "track", "")
            span = (
                op.clip.span if kind in ("insert", "overwrite") else op.span
            )
            if kind in ("insert", "overwrite"):
                clips.add(op.clip.id)
                resources.add(f"clip:{op.clip.id}")
            add_span(sequence, track_id, span)
        elif kind == "place":
            sequence = getattr(op, "sequence", "main")
            add_span(sequence, op.track, op.clip.span)
            clips.add(op.clip.id)
            resources.add(f"clip:{op.clip.id}")
        elif kind in ("track", "lock"):
            sequence = getattr(op, "sequence", "main")
            add_span(sequence, op.track, None)
        elif kind == "range":
            sequence = getattr(op, "sequence", "main")
            selected = list(op.tracks)
            if not selected:
                try:
                    selected = [t.id for t in project.sequence(sequence).tracks]
                except ValueError:
                    selected = []
            for track_id in selected:
                for span in op.spans:
                    add_span(sequence, track_id, span)
        elif kind == "component":
            selection = op.selection
            sequence = selection.sequence
            try:
                seq = project.sequence(sequence)
            except ValueError:
                seq = None
            target_tracks = list(selection.tracks)
            if not target_tracks and seq is not None:
                by_clip = {
                    clip.id: track.id for track in seq.tracks for clip in track.clips
                }
                for clip_id in selection.clips:
                    if clip_id in by_clip and by_clip[clip_id] not in target_tracks:
                        target_tracks.append(by_clip[clip_id])
            if not target_tracks and seq is not None:
                target_tracks = [track.id for track in seq.tracks]
            for track_id in target_tracks:
                add_span(sequence, track_id, selection.range)
            for clip_id in selection.clips:
                clips.add(clip_id)
                resources.add(f"clip:{clip_id}")
            for asset_id in selection.assets:
                resources.add(f"asset:{asset_id}")
            for observation in selection.observations:
                resources.add(f"observation:{observation}")
            resources.add("components")
        elif kind in ("register", "update_asset"):
            resources.add(f"asset:{op.asset.id}")
        elif kind == "observation":
            resources.add(f"observation:{op.observation.id}")
            resources.add("observations")
        elif kind == "analysis":
            resources.add(f"asset:{op.asset}")
            resources.add("observations")
        elif kind == "mix":
            sequence = getattr(op, "sequence", "main")
            if op.track:
                tracks.add(op.track)
                resources.add(f"track:{op.track}")
                if op.clip_id:
                    clips.add(op.clip_id)
                    resources.add(f"clip:{op.clip_id}")
                    clip = _find_clip(project, sequence, op.track, op.clip_id)
                    spans.append(
                        (sequence, op.track, clip.span if clip else None)
                    )
                else:
                    spans.append((sequence, op.track, None))
            else:
                resources.add("master")
        elif kind in (
            "captions",
            "background",
            "mark",
            "select",
            "protect",
            "group_transition",
        ):
            sequence = getattr(op, "sequence", "main")
            resources.add(f"sequence:{sequence}")
            if kind == "protect":
                resources.add(f"protected:{op.protection.id}")
        elif kind == "sequence":
            resources.add(f"sequence:{op.value.id}")
        else:
            resources.add("project")
    for track_id in tracks:
        resources.add(f"track:{track_id}")
    for clip_id in clips:
        resources.add(f"clip:{clip_id}")
    return {
        "tracks": sorted(tracks),
        "clips": sorted(clips),
        "spans": spans,
        "resources": sorted(resources),
    }


def _spans_for(effect: dict, sequence: str, track_id: str):
    selected = [
        span
        for seq, track, span in effect["spans"]
        if seq == sequence and track == track_id
    ]
    if not selected:
        selected = [None]
    return selected


def _spans_intersect(
    left: FrameRange | None, right: FrameRange | None
) -> bool:
    if left is None or right is None:
        return True
    return left.intersect(right) is not None


def _validate_frame_range(value) -> FrameRange | None:
    if value is None:
        return None
    if isinstance(value, FrameRange):
        return value
    return FrameRange.model_validate(value)


def _protected_ids_for(project: Project, sequence: str, track: str, span):
    try:
        seq = project.sequence(sequence)
    except ValueError:
        return []
    return sorted(
        protection.id
        for protection in seq.protected
        if (not protection.tracks or track in protection.tracks)
        and (span is None or protection.span.intersect(span) is not None)
    )


def _validate_request(request: dict, allowed: set[str], required: set[str]):
    unknown = set(request) - {"action"} - allowed
    if unknown:
        raise InvalidRequestError(
            "Unknown request field(s): " + ", ".join(sorted(unknown))
        )
    missing = [name for name in sorted(required) if name not in request]
    if missing:
        raise InvalidRequestError(
            "Missing request field(s): " + ", ".join(missing)
        )

