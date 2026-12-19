"""Pure edit operations shared by scripts and command-line clients."""

from fractions import Fraction
from typing import Annotated, Literal, Self, TypeVar

from pydantic import Field, JsonValue, StrictBool, StrictInt, TypeAdapter, model_validator

from .captions import Cue, Style
from .colors import Opaque
from .effects import Picture, Transition
from .model import (
    Anchor,
    Asset,
    Clip,
    ComponentSelection,
    GroupTransition,
    Id,
    Kind,
    Marker,
    Observation,
    Project,
    ProtectedRange,
    SavedSelection,
    Sequence,
    Track,
)
from .sound import Mix
from .timing import Count, Frame, FrameRange, Rational, Record


class Register(Record):
    op: Literal["register"] = "register"
    asset: Asset


class UpdateAsset(Record):
    """Relink or organize an asset while preserving all clip references."""

    op: Literal["update_asset"] = "update_asset"
    asset: Asset


class CreateSequence(Record):
    op: Literal["sequence"] = "sequence"
    value: Sequence


class OnTrack(Record):
    sequence: Id = "main"
    track: Id


class AddTrack(OnTrack):
    op: Literal["track"] = "track"
    kind: Kind


class Lock(OnTrack):
    op: Literal["lock"] = "lock"
    locked: StrictBool


class Place(OnTrack):
    op: Literal["place"] = "place"
    clip: Clip


class OnClip(OnTrack):
    clip_id: Id


class Move(OnClip):
    op: Literal["move"] = "move"
    at: Frame


class Trim(OnClip):
    """Change timeline boundaries while keeping surviving source frames fixed."""

    op: Literal["trim"] = "trim"
    span: FrameRange


class Split(OnClip):
    op: Literal["split"] = "split"
    at: Frame
    right_id: Id


class Join(OnClip):
    """Rejoin matching adjacent pieces of one continuous source."""

    op: Literal["join"] = "join"


class Replace(OnClip):
    """Keep the timeline slot. Supply a new source offset in seconds."""

    op: Literal["replace"] = "replace"
    asset: Id
    source_in: Rational = Field(ge=0)


class Remove(OnClip):
    op: Literal["remove"] = "remove"
    ripple: StrictBool = False


class Background(Record):
    op: Literal["background"] = "background"
    sequence: Id = "main"
    color: Opaque


class Mark(Record):
    op: Literal["mark"] = "mark"
    sequence: Id = "main"
    marker: Marker
    remove: bool = False


class Bind(OnClip):
    op: Literal["bind"] = "bind"
    anchor: Anchor | None


class Visual(OnClip):
    op: Literal["picture"] = "picture"
    settings: Picture


class Crossfade(OnClip):
    op: Literal["transition"] = "transition"
    value: Transition | None


class Enable(OnClip):
    op: Literal["enable"] = "enable"
    enabled: StrictBool


class Splice(OnTrack):
    op: Literal["insert", "overwrite"]
    clip: Clip


class Clear(OnTrack):
    op: Literal["lift", "extract"]
    span: FrameRange


class Slip(OnClip):
    op: Literal["slip"] = "slip"
    seconds: Rational


class Adjust(OnClip):
    op: Literal["roll", "slide"]
    frames: StrictInt


class Retime(OnClip):
    """Omit rate to fit the existing source interval to a new duration."""

    op: Literal["retime"] = "retime"
    duration: Count | None = None
    rate: Rational | None = None
    end_rate: Rational | None = None
    source_in: Rational | None = None
    ripple: bool = False
    interpolation: Literal["nearest", "blend", "flow"] = "nearest"


class Captions(Record):
    op: Literal["captions"] = "captions"
    sequence: Id = "main"
    cues: tuple[Cue, ...]
    styles: tuple[Style, ...] | None = None
    append: bool = False


class Select(Record):
    op: Literal["select"] = "select"
    sequence: Id = "main"
    selection: SavedSelection
    remove: bool = False


class GroupTransitionEdit(Record):
    op: Literal["group_transition"] = "group_transition"
    sequence: Id = "main"
    transition: GroupTransition
    remove: bool = False


class Protect(Record):
    """Create, update or remove a protected timeline range."""

    op: Literal["protect"] = "protect"
    sequence: Id = "main"
    protection: ProtectedRange
    remove: bool = False


class RangeEdit(Record):
    """Remove spans across tracks atomically, rippling in extract mode."""

    op: Literal["range"] = "range"
    sequence: Id = "main"
    spans: tuple[FrameRange, ...] = Field(min_length=1)
    tracks: tuple[Id, ...] = ()
    mode: Literal["extract", "lift"] = "extract"

    @model_validator(mode="after")
    def check_spans(self) -> Self:
        if len(set(self.tracks)) != len(self.tracks):
            raise ValueError("Range edit tracks must be unique")
        ordered = sorted(self.spans, key=lambda span: span.start)
        for left, right in zip(ordered, ordered[1:], strict=False):
            if left.end > right.start:
                raise ValueError("Range edit spans must be sorted and disjoint")
        if tuple(ordered) != self.spans:
            raise ValueError("Range edit spans must be sorted and disjoint")
        return self


class ComponentEdit(Record):
    """Build, update, reset, detach or delete a versioned component instance."""

    op: Literal["component"] = "component"
    component: str | None = Field(default=None, pattern=r"^[a-z0-9_][a-z0-9_.-]*$")
    preset: str | None = None
    instance: Id | None = None
    selection: ComponentSelection = ComponentSelection()
    params: dict[str, JsonValue] = {}
    tokens: dict[str, JsonValue] = {}
    inputs: dict[str, JsonValue] = {}
    speech_seconds: tuple[tuple[Rational, Rational], ...] = ()
    action: Literal["apply", "update", "reapply", "reset", "detach", "delete"] = "apply"
    reset: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_request(self) -> Self:
        for first, last in self.speech_seconds:
            if last <= first:
                raise ValueError("speech_seconds regions require end after start")
        if self.action in ("detach", "delete", "update", "reapply", "reset"):
            if self.instance is None:
                raise ValueError(f"Component action {self.action} requires an instance")
        if self.action == "apply" and self.component is None and self.instance is None:
            raise ValueError("Component apply requires a component or instance")
        return self


class RetimeSegment(Record):
    """One editable constant-or-linear speed piece replacing a clip range."""

    id: Id
    span: FrameRange
    source_in: Rational = Field(ge=0)
    rate: Rational
    end_rate: Rational | None = None
    picture: Picture | None = None

    @model_validator(mode="after")
    def check_rate(self) -> Self:
        if self.rate == 0:
            raise ValueError("Retime segment rate cannot be zero")
        if self.end_rate is not None and self.rate * self.end_rate <= 0:
            raise ValueError("Retime segment rates must share direction")
        return self


class RetimeSegments(OnClip):
    """Replace one clip (optionally with owned sibling segments) by retime pieces."""

    op: Literal["retime_segments"] = "retime_segments"
    segments: tuple[RetimeSegment, ...] = Field(min_length=1)
    replace: tuple[Id, ...] = ()
    ripple: StrictBool = False

    @model_validator(mode="after")
    def check_segments(self) -> Self:
        ids = [segment.id for segment in self.segments]
        if len(set(ids)) != len(ids):
            raise ValueError("Retime segment IDs must be unique")
        if len(set(self.replace)) != len(self.replace):
            raise ValueError("Retime replacement IDs must be unique")
        if self.clip_id in self.replace:
            raise ValueError("Retime replacement IDs exclude the target clip_id")
        ordered = sorted(self.segments, key=lambda segment: segment.span.start)
        if tuple(ordered) != self.segments:
            raise ValueError("Retime segments must be ordered")
        for left, right in zip(self.segments, self.segments[1:], strict=False):
            if left.span.end > right.span.start:
                raise ValueError("Retime segments cannot overlap")
        return self


class ObservationEdit(Record):
    """Add, replace or remove one source observation by ID."""

    op: Literal["observation"] = "observation"
    observation: Observation
    remove: bool = False


class AnalysisEdit(Record):
    """Publish provider results while preserving manually owned observations."""

    op: Literal["analysis"] = "analysis"
    asset: Id
    stream: Literal["audio", "video"]
    provider: str = Field(min_length=1)
    version: str = Field(default="1", min_length=1)
    settings: str = ""
    observations: tuple[Observation, ...] = ()
    replace: bool = True

    @model_validator(mode="after")
    def check_observations(self) -> Self:
        seen = set()
        for observation in self.observations:
            if observation.id in seen:
                raise ValueError(f"Duplicate observation ID: {observation.id}")
            seen.add(observation.id)
            if (
                observation.asset,
                observation.stream,
                observation.provider,
                observation.version,
                observation.settings,
            ) != (self.asset, self.stream, self.provider, self.version, self.settings):
                raise ValueError(
                    "Analysis observations must match the analysis asset, stream, provider, version and settings"
                )
        return self


class Mixdown(Record):
    op: Literal["mix"] = "mix"
    sequence: Id = "main"
    track: Id | None = None
    clip_id: Id | None = None
    settings: Mix = Mix()
    muted: bool = False
    duck_by: Id | None = None
    lufs: float | None = None


def _mix(seq: Sequence, op: Mixdown) -> Sequence:
    if not op.track:
        if op.clip_id:
            raise ValueError("Clip mix requires a track")
        return _change(seq, master=op.settings, lufs=op.lufs)
    tracks = list(seq.tracks)
    for i, t in enumerate(tracks):
        if t.id == op.track and t.kind == "audio":
            if t.locked:
                raise ValueError(f"Track {t.id} is locked")
            if op.clip_id:
                if not any(c.id == op.clip_id for c in t.clips):
                    raise ValueError(f"Unknown clip: {op.clip_id}")
                tracks[i] = _change(
                    t,
                    clips=[
                        _change(c, mix=op.settings) if c.id == op.clip_id else c
                        for c in t.clips
                    ],
                )
            else:
                tracks[i] = _change(t, mix=op.settings, muted=op.muted, duck_by=op.duck_by)
            return _change(seq, tracks=tracks)
    raise ValueError(f"Unknown audio track: {op.track}")


Operation = Annotated[
    Register
    | UpdateAsset
    | CreateSequence
    | AddTrack
    | Lock
    | Place
    | Move
    | Trim
    | Split
    | Join
    | Replace
    | Captions
    | Mixdown
    | Background
    | Mark
    | Select
    | GroupTransitionEdit
    | Protect
    | RangeEdit
    | ObservationEdit
    | AnalysisEdit
    | ComponentEdit
    | RetimeSegments
    | Bind
    | Visual
    | Crossfade
    | Enable
    | Splice
    | Clear
    | Slip
    | Adjust
    | Retime
    | Remove,
    Field(discriminator="op"),
]
Batch = TypeAdapter(Annotated[tuple[Operation, ...], Field(min_length=1)])
T = TypeVar("T", bound=Record)


def _change(record: T, **fields: object) -> T:
    # model_copy(update=...) skips the validators that protect the timeline.
    values = {name: getattr(record, name) for name in type(record).model_fields}
    return type(record).model_validate({**values, **fields})


def _move(clip: Clip, start: int) -> Clip:
    return _change(clip, span=FrameRange(start=start, end=start + clip.span.length))


def _slice(c: Clip, start: int, end: int, fps: Fraction, **fields) -> Clip:
    anchor = c.anchor
    if anchor:
        anchor = _change(anchor, offset=anchor.offset + start - c.span.start)
    return _change(
        c,
        span=FrameRange(start=start, end=end),
        source_in=c.map_time(start, fps),
        rate=c.velocity(start),
        end_rate=c.velocity(end) if c.end_rate is not None else None,
        anchor=anchor,
        picture=_change(
            c.picture,
            keys=[_change(k, frame=k.frame + c.span.start - start) for k in c.picture.keys],
        ),
        transition=c.transition if start == c.span.start else None,
        **fields,
    )


def _splice(seq: Sequence, clips: list[Clip], op: Splice | Clear) -> list[Clip]:
    span = op.clip.span if isinstance(op, Splice) else op.span
    left = span.start
    right = left if op.op == "insert" else span.end
    shift = {"insert": span.length, "extract": -span.length}.get(op.op, 0)
    result = [op.clip] if isinstance(op, Splice) else []
    for c in clips:
        a, b = c.span.start, c.span.end
        if b <= left:
            result.append(c)
        elif a >= right:
            result.append(_move(c, a + shift))
        else:
            if a < left:
                result.append(_slice(c, a, left, seq.fps))
            if b > right:
                name = f"{c.id}.at{right}" if a < left else c.id
                tail = _slice(c, right, b, seq.fps, id=name)
                result.append(_move(tail, right + shift))
    return result


def _adjust(clips: list[Clip], i: int, c: Clip, op: Adjust, fps: Fraction):
    a, b = c.span.start, c.span.end
    if i >= len(clips) or clips[i].span.start != b:
        raise ValueError("Expected adjacent right clip")
    right = clips[i]
    clips[i] = _slice(right, b + op.frames, right.span.end, fps)
    if op.op == "roll":
        clips.append(_slice(c, a, b + op.frames, fps))
    else:
        if not i or clips[i - 1].span.end != a:
            raise ValueError("Expected adjacent left clip")
        left = clips[i - 1]
        clips[i - 1] = _slice(left, left.span.start, a + op.frames, fps)
        clips.append(_move(c, a + op.frames))


def _protections_for(seq: Sequence, track_id: str) -> list[ProtectedRange]:
    return [p for p in seq.protected if not p.tracks or track_id in p.tracks]


def _guard_protected_overlap(seq: Sequence, track_id: str, span: FrameRange, action: str):
    for protection in _protections_for(seq, track_id):
        if protection.span.intersect(span) is not None:
            raise ValueError(
                f"Protected range {protection.id} overlaps {action} on track {track_id}"
            )


def _coverage(track: Track, span: FrameRange, fps: Fraction) -> tuple[str, ...]:
    pieces = []
    for clip in track.clips:
        lo = max(clip.span.start, span.start)
        hi = min(clip.span.end, span.end)
        if lo < hi:
            pieces.append(_slice(clip, lo, hi, fps).model_dump_json())
    return tuple(pieces)


def _protected_snapshot(seq: Sequence) -> dict[tuple[str, str], tuple[str, ...]]:
    return {
        (track.id, protection.id): _coverage(track, protection.span, seq.fps)
        for track in seq.tracks
        for protection in _protections_for(seq, track.id)
    }


def _verify_protected(before_seq: Sequence, updated: Sequence):
    before = _protected_snapshot(before_seq)
    after = _protected_snapshot(updated)
    for key, value in before.items():
        track_id, protection_id = key
        if key not in after or after[key] != value:
            raise ValueError(
                f"Protected range {protection_id} prevents editing protected frames on track {track_id}"
            )
    for track_id, protection_id in after.keys() - before.keys():
        raise ValueError(
            f"Protected range {protection_id} prevents changing protected tracks for {track_id}"
        )


def _piece_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}.{suffix}"
        suffix += 1
    return candidate


def _removed_before(spans: tuple[FrameRange, ...], position: int) -> int:
    return sum(span.length for span in spans if span.end <= position)


def _range_track(seq: Sequence, track: Track, op: RangeEdit) -> Track:
    spans = op.spans
    used = {clip.id for item in seq.tracks for clip in item.clips}
    result = []
    for clip in track.clips:
        pieces = []
        cursor = clip.span.start
        for span in spans:
            if span.end <= clip.span.start:
                continue
            if span.start >= clip.span.end:
                break
            if span.start > cursor:
                pieces.append((cursor, min(span.start, clip.span.end)))
            cursor = max(cursor, span.end)
            if cursor >= clip.span.end:
                break
        if cursor < clip.span.end:
            pieces.append((cursor, clip.span.end))
        if not pieces:
            continue
        intersects = any(span.intersect(clip.span) is not None for span in spans)
        if not intersects:
            if op.mode == "lift":
                result.append(clip)
            else:
                shift = _removed_before(spans, clip.span.start)
                result.append(_move(clip, clip.span.start - shift) if shift else clip)
            continue
        first = True
        for a, b in pieces:
            if first:
                name = clip.id
                first = False
            else:
                name = _piece_id(f"{clip.id}.at{a}", used)
                used.add(name)
            piece = _slice(clip, a, b, seq.fps, id=name)
            if op.mode == "extract":
                shift = _removed_before(spans, a)
                if shift:
                    piece = _move(piece, a - shift)
            result.append(piece)
    return _change(track, clips=sorted(result, key=lambda clip: clip.span.start))


def _edit_track(
    seq: Sequence,
    track: Track,
    op: Lock | Place | Splice | Clear | OnClip | RetimeSegments,
) -> Track:
    if isinstance(op, Lock):
        return _change(track, locked=op.locked)
    if track.locked:
        raise ValueError(f"Track {track.id} is locked")

    clips = list(track.clips)
    if isinstance(op, (Splice, Clear)):
        span = op.clip.span if isinstance(op, Splice) else op.span
        _guard_protected_overlap(seq, track.id, span, op.op)
        clips = _splice(seq, clips, op)
    elif isinstance(op, Place):
        clips.append(op.clip)
    else:
        index = next((i for i, c in enumerate(clips) if c.id == op.clip_id), None)
        if index is None:
            raise ValueError(f"Unknown clip {op.clip_id} on {track.id}")
        clip = clips.pop(index)
        match op:
            case Move():
                clips.append(_change(_move(clip, op.at), anchor=None))
            case Visual() | Crossfade():
                if track.kind != "video":
                    raise ValueError("Expected a video track")
                clips.append(
                    _change(clip, picture=op.settings)
                    if isinstance(op, Visual)
                    else _change(clip, transition=op.value)
                )
            case Enable():
                clips.append(_change(clip, enabled=op.enabled))
            case Bind():
                clips.append(_change(clip, anchor=op.anchor))
            case Slip():
                clips.append(_change(clip, source_in=clip.source_in + op.seconds))
            case Adjust():
                _adjust(clips, index, clip, op, seq.fps)
            case Retime():
                n = op.duration or clip.span.length
                start = clip.span.start
                source = clip.source_in if op.source_in is None else op.source_in
                rate = op.rate
                old_end = clip.map_time(clip.span.end, seq.fps)
                if rate is None:
                    mean = (old_end - source) * seq.fps / n
                    rate = mean if op.end_rate is None else 2 * mean - op.end_rate
                elif (
                    op.source_in is None and (rate or op.end_rate or 0) * (old_end - source) < 0
                ):
                    source = old_end
                clips.append(
                    _change(
                        clip,
                        span=FrameRange(start=start, end=start + n),
                        source_in=source,
                        rate=rate,
                        end_rate=op.end_rate,
                        interpolation=op.interpolation,
                    )
                )
                if op.ripple:
                    for i in range(index, len(clips) - 1):
                        clips[i] = _move(clips[i], clips[i].span.start + n - clip.span.length)
            case Trim():
                clips.append(_slice(clip, op.span.start, op.span.end, seq.fps))
            case Split():
                if not clip.span.start < op.at < clip.span.end:
                    raise ValueError("Split must be inside the clip")
                clips.append(_slice(clip, clip.span.start, op.at, seq.fps))
                clips.append(_slice(clip, op.at, clip.span.end, seq.fps, id=op.right_id))
            case Join():
                if index >= len(clips):
                    raise ValueError("Missing right piece")
                right = clips.pop(index)
                expected = _slice(clip, clip.span.end, right.span.end, seq.fps, id=right.id)
                if expected != right:
                    raise ValueError(
                        "Join requires adjacent pieces with continuous source and settings"
                    )
                clips.append(_slice(clip, clip.span.start, right.span.end, seq.fps))
            case Replace():
                clips.append(_change(clip, asset=op.asset, source_in=op.source_in))
            case RetimeSegments():
                removed = {clip.id, *op.replace}
                present = {c.id for c in [clip, *clips]}
                missing = sorted(removed - present)
                if missing:
                    raise ValueError(f"Unknown retime segment to replace: {missing[0]}")
                old_clips = [c for c in [clip, *clips] if c.id in removed]
                old_ids = {c.id for c in old_clips}
                bases = {c.id: c for c in old_clips}
                old_end = max(c.span.end for c in old_clips)
                fresh = []
                for index, segment in enumerate(op.segments):
                    base = bases.get(segment.id, clip)
                    anchor = base.anchor if index == 0 or segment.id in bases else None
                    transition = base.transition if (segment.id in bases or index == 0) else None
                    fresh.append(
                        _change(
                            base,
                            id=segment.id,
                            span=segment.span,
                            source_in=segment.source_in,
                            rate=segment.rate,
                            end_rate=segment.end_rate,
                            anchor=anchor,
                            transition=transition,
                            picture=segment.picture or base.picture,
                        )
                    )
                clips = [c for c in clips if c.id not in old_ids]
                if op.ripple:
                    delta = max(s.span.end for s in fresh) - old_end
                    if delta:
                        shifted = []
                        for other in clips:
                            if other.span.start >= old_end:
                                moved = _move(other, other.span.start + delta)
                                if moved.span.start < 0:
                                    raise ValueError("Ripple would move a clip before frame zero")
                                shifted.append(moved)
                            else:
                                shifted.append(other)
                        clips = shifted
                clips.extend(fresh)
            case Remove():
                if op.ripple:
                    for i in range(index, len(clips)):
                        clips[i] = _move(clips[i], clips[i].span.start - clip.span.length)
            case _:
                raise ValueError("Unsupported edit")
    return _change(track, clips=sorted(clips, key=lambda c: c.span.start))


def _apply(project: Project, op: Operation, *, root=None) -> Project:
    if isinstance(op, Register):
        return _change(project, assets=(*project.assets, op.asset))
    if isinstance(op, UpdateAsset):
        if not any(a.id == op.asset.id for a in project.assets):
            raise ValueError(f"Unknown asset: {op.asset.id}")
        return _change(
            project, assets=[op.asset if a.id == op.asset.id else a for a in project.assets]
        )
    if isinstance(op, CreateSequence):
        return _change(project, sequences=(*project.sequences, op.value))
    if isinstance(op, ComponentEdit):
        from .components import plan_component

        return plan_component(project, root or ".", op).project
    if isinstance(op, ObservationEdit):
        observations = list(project.observations)
        index = next(
            (i for i, item in enumerate(observations) if item.id == op.observation.id),
            None,
        )
        if op.remove:
            observations = [item for item in observations if item.id != op.observation.id]
        elif index is not None:
            observations[index] = op.observation
        else:
            observations.append(op.observation)
        return _change(project, observations=tuple(observations))
    if isinstance(op, AnalysisEdit):
        key = (op.asset, op.stream, op.provider, op.settings)
        kept = [
            item
            for item in project.observations
            if not (
                op.replace
                and (item.asset, item.stream, item.provider, item.settings) == key
                and not item.manual
            )
        ]
        by_id = {item.id: item for item in kept}
        added = []
        for observation in op.observations:
            existing = by_id.get(observation.id)
            if existing is not None:
                if existing.manual:
                    continue
                raise ValueError(f"Observation ID already exists: {observation.id}")
            by_id[observation.id] = observation
            added.append(observation)
        return _change(project, observations=(*kept, *added))
    seq = project.sequence(op.sequence)
    tracks = list(seq.tracks)
    protected_op = not isinstance(
        op,
        (
            Background,
            Captions,
            Mixdown,
            Mark,
            Select,
            GroupTransitionEdit,
            Protect,
            AddTrack,
            Lock,
        ),
    )
    if isinstance(op, Background):
        seq = _change(seq, background=op.color)
    elif isinstance(op, Captions):
        seq = _change(
            seq,
            cues=(*seq.cues, *op.cues) if op.append else op.cues,
            styles=seq.styles if op.styles is None else op.styles,
        )
    elif isinstance(op, Mixdown):
        seq = _mix(seq, op)
        tracks = list(seq.tracks)
    elif isinstance(op, Mark):
        markers = [m for m in seq.markers if m.id != op.marker.id]
        if not op.remove:
            markers.append(op.marker)
        seq = _change(seq, markers=markers)
    elif isinstance(op, Select):
        selections = [s for s in seq.selections if s.id != op.selection.id]
        if not op.remove:
            selections.append(op.selection)
        seq = _change(seq, selections=selections)
    elif isinstance(op, GroupTransitionEdit):
        transitions = [g for g in seq.transitions if g.id != op.transition.id]
        if not op.remove:
            transitions.append(op.transition)
        seq = _change(seq, transitions=transitions)
    elif isinstance(op, Protect):
        protections = [p for p in seq.protected if p.id != op.protection.id]
        if not op.remove:
            protections.append(op.protection)
        seq = _change(seq, protected=protections)
    elif isinstance(op, RangeEdit):
        known = {t.id for t in seq.tracks}
        selected = list(op.tracks) if op.tracks else [t.id for t in seq.tracks]
        for name in selected:
            if name not in known:
                raise ValueError(f"Unknown track: {name}")
        for name in selected:
            track = next(t for t in tracks if t.id == name)
            if track.locked:
                raise ValueError(f"Track {track.id} is locked")
        for name in selected:
            for span in op.spans:
                _guard_protected_overlap(seq, name, span, "range edit")
        for name in selected:
            index = next(i for i, t in enumerate(tracks) if t.id == name)
            tracks[index] = _range_track(seq, tracks[index], op)
    elif isinstance(op, AddTrack):
        tracks.append(Track(id=op.track, kind=op.kind))
    else:
        for i, track in enumerate(tracks):
            if track.id == op.track:
                tracks[i] = _edit_track(seq, track, op)
                break
        else:
            raise ValueError(f"Unknown track: {op.track}")
    updated = _change(seq, tracks=tracks)
    positions = updated.positions()
    for i, t in enumerate(tracks):
        if any(positions[c.id] != c.span.start for c in t.clips):
            if t.locked:
                raise ValueError(f"Linked track {t.id} is locked")
            tracks[i] = _change(
                t,
                clips=sorted(
                    (_move(c, positions[c.id]) for c in t.clips), key=lambda c: c.span.start
                ),
            )
    updated = _change(updated, tracks=tracks)
    if protected_op:
        _verify_protected(seq, updated)
    return _change(
        project, sequences=[updated if s.id == seq.id else s for s in project.sequences]
    )


def _apply_batch(project: Project, operations, *, root=None) -> Project:
    if not operations:
        return project
    result = project
    for index, op in enumerate(Batch.validate_python(operations)):
        try:
            result = _apply(result, op, root=root)
        except ValueError as exc:
            raise ValueError(f"Operation {index} ({op.op}): {exc}") from exc
    return result


def apply(project: Project, *operations: Operation, root=None) -> Project:
    """Apply ordered edits as a single revision or raise without modifying the input."""
    result = _apply_batch(project, operations, root=root)
    return _change(result, revision=project.revision + 1) if result != project else project
