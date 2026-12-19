"""Query source observations and project them through exact clip time maps."""

from .model import Observation, Project
from .timing import FrameRange


def is_stale(project: Project, observation: Observation) -> bool:
    """True when the asset fingerprint changed after the observation was made."""
    asset = project.asset(observation.asset)
    current = asset.info.fingerprint
    return bool(current and observation.fingerprint and current != observation.fingerprint)


def query_observations(
    project: Project,
    *,
    asset: str | None = None,
    kind: str | None = None,
    include_stale: bool = False,
) -> dict:
    rows = []
    stale = 0
    for observation in project.observations:
        if asset is not None and observation.asset != asset:
            continue
        if kind is not None and observation.kind != kind:
            continue
        outdated = is_stale(project, observation)
        if outdated:
            stale += 1
            if not include_stale:
                continue
        rows.append(
            {
                **observation.model_dump(mode="json"),
                "source": observation.reference(),
                "valid": not outdated,
            }
        )
    return {
        "revision": project.revision,
        "observations": rows,
        "stale": stale,
    }


def _source_bounds(clip, fps):
    first = clip.map_time(clip.span.start, fps)
    last = clip.map_time(clip.span.end, fps)
    low, high = sorted((first, last))
    return low, high, end_reversed(last, first)


def end_reversed(last, first) -> bool:
    return last < first


def occurrences(
    project: Project,
    observation: Observation,
    *,
    sequence: str = "main",
    clip_id: str | None = None,
    track: str | None = None,
    allow_stale: bool = False,
) -> list[dict]:
    if not allow_stale and is_stale(project, observation):
        raise ValueError(f"Observation {observation.id} is stale; its source changed")
    seq = project.sequence(sequence)
    found = []
    for lane in seq.tracks:
        if track is not None and lane.id != track:
            continue
        if lane.kind != observation.stream:
            continue
        for clip in lane.clips:
            if not clip.enabled or clip.asset != observation.asset:
                continue
            if clip_id is not None and clip.id != clip_id:
                continue
            low, high, reversed_clip = _source_bounds(clip, seq.fps)
            if low >= high:
                continue
            base = {
                "observation": observation.id,
                "kind": observation.kind,
                "asset": observation.asset,
                "sequence": seq.id,
                "track": lane.id,
                "clip": clip.id,
                "reversed": reversed_clip,
                "source": observation.reference(),
            }
            if observation.end is None:
                moment = observation.start
                if not low <= moment < high:
                    continue
                frame = clip.timeline_frame(moment, seq.fps)
                frame = max(clip.span.start, min(clip.span.end - 1, frame))
                found.append({**base, "start": frame, "end": None})
                continue
            source_start = max(observation.start, low)
            source_end = min(observation.end, high)
            if source_start >= source_end:
                continue
            first = clip.timeline_frame(source_start, seq.fps)
            last = clip.timeline_frame(source_end, seq.fps)
            start, end = sorted((first, last))
            start = max(clip.span.start, min(clip.span.end, start))
            end = max(clip.span.start, min(clip.span.end, end))
            if end <= start:
                middle = (source_start + source_end) / 2
                probe = clip.timeline_frame(middle, seq.fps)
                probe = max(clip.span.start, min(clip.span.end - 1, probe))
                start, end = probe, min(clip.span.end, probe + 1)
            found.append({**base, "start": start, "end": end})
    return found


def locate_observation(
    project: Project,
    observation_id: str,
    *,
    sequence: str = "main",
    clip_id: str | None = None,
    occurrence: int | None = None,
    allow_stale: bool = False,
) -> dict:
    """Resolve one timeline occurrence, requiring disambiguation when repeated."""
    observation = next((o for o in project.observations if o.id == observation_id), None)
    if observation is None:
        raise ValueError(f"Unknown observation: {observation_id}")
    found = occurrences(
        project,
        observation,
        sequence=sequence,
        clip_id=clip_id,
        allow_stale=allow_stale,
    )
    if not found:
        detail = f" on clip {clip_id}" if clip_id else ""
        raise ValueError(f"Observation {observation_id} has no occurrence{detail}")
    if occurrence is not None:
        if not 0 <= occurrence < len(found):
            raise ValueError(
                f"Occurrence {occurrence} out of range for observation {observation_id}"
            )
        return found[occurrence]
    if len(found) > 1:
        where = ", ".join(f"{item['clip']}@[{item['start']},{item['end']})" for item in found)
        raise ValueError(
            f"Observation {observation_id} maps to {len(found)} occurrences ({where}); "
            "specify clip_id or occurrence"
        )
    return found[0]


def timeline_observations(
    project: Project,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
    asset: str | None = None,
    kind: str | None = None,
    clip_id: str | None = None,
    include_stale: bool = False,
) -> dict:
    seq = project.sequence(sequence)
    rows = []
    for observation in project.observations:
        if asset is not None and observation.asset != asset:
            continue
        if kind is not None and observation.kind != kind:
            continue
        if not include_stale and is_stale(project, observation):
            continue
        for item in occurrences(project, observation, sequence=sequence, clip_id=clip_id):
            if window is not None:
                if item["end"] is None:
                    if not window.start <= item["start"] < window.end:
                        continue
                elif max(window.start, item["start"]) >= min(window.end, item["end"]):
                    continue
            rows.append(
                {
                    **item,
                    "text": observation.text,
                    "speaker": observation.speaker,
                    "confidence": observation.confidence,
                    "manual": observation.manual,
                }
            )
    return {
        "revision": project.revision,
        "sequence": seq.id,
        "window": window.model_dump(mode="json") if window else None,
        "occurrences": rows,
    }
