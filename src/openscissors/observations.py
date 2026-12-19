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


def resolve_observations(
    project: Project,
    *,
    sequence: str = "main",
    kinds: tuple[str, ...] | list[str] | None = None,
    assets: tuple[str, ...] | list[str] | None = None,
    track_ids: tuple[str, ...] | list[str] | None = None,
    clip_ids: tuple[str, ...] | list[str] | None = None,
    observation_ids: tuple[str, ...] | list[str] | None = None,
    occurrence_map: dict[str, int] | None = None,
    occurrence: int | None = None,
    allow_stale: bool = False,
) -> dict:
    """Resolve selected source observations into unambiguous timeline rows.

    A repeated source occurrence is rejected unless the caller narrows the
    selected clips/tracks or names an occurrence index explicitly.
    """
    seq = project.sequence(sequence)
    by_id = {item.id: item for item in project.observations}
    if observation_ids is not None:
        requested = list(dict.fromkeys(observation_ids))
        for name in requested:
            if name not in by_id:
                raise ValueError(f"Unknown observation: {name}")
        candidates = [by_id[name] for name in requested]
    else:
        candidates = list(project.observations)
        if kinds is not None:
            wanted = set(kinds)
            candidates = [item for item in candidates if item.kind in wanted]
        if assets is not None:
            wanted_assets = set(assets)
            candidates = [item for item in candidates if item.asset in wanted_assets]

    wanted_tracks = set(track_ids) if track_ids is not None else None
    wanted_clips = set(clip_ids) if clip_ids is not None else None
    rows = []
    stale = []
    skipped = []
    for observation in candidates:
        if is_stale(project, observation):
            if not allow_stale:
                stale.append(observation.id)
                if observation_ids is not None:
                    raise ValueError(
                        f"Observation {observation.id} is stale; its source changed"
                    )
                continue
        mapped = occurrences(project, observation, sequence=sequence, allow_stale=allow_stale)
        if wanted_tracks is not None:
            mapped = [row for row in mapped if row["track"] in wanted_tracks]
        if wanted_clips is not None:
            mapped = [row for row in mapped if row["clip"] in wanted_clips]
        if not mapped:
            skipped.append(observation.id)
            continue
        chosen = None
        if occurrence_map and observation.id in occurrence_map:
            index = occurrence_map[observation.id]
        elif occurrence is not None:
            index = occurrence
        else:
            index = None
        if index is not None:
            if not 0 <= index < len(mapped):
                raise ValueError(
                    f"Occurrence {index} out of range for observation {observation.id}"
                )
            chosen = mapped[index]
        elif len(mapped) > 1:
            where = ", ".join(
                f"{item['clip']}@[{item['start']},{item['end']})" for item in mapped
            )
            raise ValueError(
                f"Observation {observation.id} maps to {len(mapped)} occurrences ({where}); "
                "specify clip_id or occurrence"
            )
        else:
            chosen = mapped[0]
        rows.append(
            {
                **chosen,
                "text": observation.text,
                "speaker": observation.speaker,
                "confidence": observation.confidence,
                "manual": observation.manual,
                "provider": observation.provider,
                "version": observation.version,
                "settings": observation.settings,
                "source_start": observation.start,
                "source_end": observation.end,
                "source": observation.reference(),
                "reference": observation.reference(),
            }
        )
    rows.sort(key=lambda row: (row["start"], row["end"] is None, row["end"] or 0, row["observation"]))
    return {
        "occurrences": rows,
        "stale": stale,
        "skipped": skipped,
        "sequence": seq.id,
    }
