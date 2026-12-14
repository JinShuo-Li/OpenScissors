"""Pure edit operations shared by scripts and command-line clients."""

from typing import Annotated, Literal, TypeVar

from pydantic import Field, StrictBool, TypeAdapter

from .model import Asset, Clip, Id, Kind, Project, Sequence, Track
from .timing import Frame, FrameRange, Rational, Record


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


class Replace(OnClip):
    """Keep the timeline slot. Supply a new source offset in seconds."""

    op: Literal["replace"] = "replace"
    asset: Id
    source_in: Rational = Field(ge=0)


class Remove(OnClip):
    op: Literal["remove"] = "remove"
    ripple: StrictBool = False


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
    | Replace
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


def _edit_track(seq: Sequence, track: Track, op: Lock | Place | OnClip) -> Track:
    if isinstance(op, Lock):
        return _change(track, locked=op.locked)
    if track.locked:
        raise ValueError(f"Track {track.id} is locked")

    clips = list(track.clips)
    if isinstance(op, Place):
        clips.append(op.clip)
    else:
        index = next((i for i, c in enumerate(clips) if c.id == op.clip_id), None)
        if index is None:
            raise ValueError(f"Unknown clip {op.clip_id} on {track.id}")
        clip = clips.pop(index)
        match op:
            case Move():
                clips.append(_move(clip, op.at))
            case Trim():
                start = clip.source_in + (op.span.start - clip.span.start) / seq.fps
                clips.append(_change(clip, span=op.span, source_in=start))
            case Split():
                if not clip.span.start < op.at < clip.span.end:
                    raise ValueError("Split must be inside the clip")
                clips.append(_change(clip, span=FrameRange(start=clip.span.start, end=op.at)))
                clips.append(
                    _change(
                        clip,
                        id=op.right_id,
                        span=FrameRange(start=op.at, end=clip.span.end),
                        source_in=clip.source_time(op.at, seq.fps),
                    )
                )
            case Replace():
                clips.append(_change(clip, asset=op.asset, source_in=op.source_in))
            case Remove():
                if op.ripple:
                    for i in range(index, len(clips)):
                        clips[i] = _move(clips[i], clips[i].span.start - clip.span.length)
            case _:
                raise ValueError("Unsupported edit")
    return _change(track, clips=sorted(clips, key=lambda c: c.span.start))


def _apply(project: Project, op: Operation) -> Project:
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
    seq = project.sequence(op.sequence)
    tracks = list(seq.tracks)
    if isinstance(op, AddTrack):
        tracks.append(Track(id=op.track, kind=op.kind))
    else:
        for i, track in enumerate(tracks):
            if track.id == op.track:
                tracks[i] = _edit_track(seq, track, op)
                break
        else:
            raise ValueError(f"Unknown track: {op.track}")
    updated = _change(seq, tracks=tracks)
    return _change(
        project, sequences=[updated if s.id == seq.id else s for s in project.sequences]
    )


def apply(project: Project, *operations: Operation) -> Project:
    """Apply ordered edits as a single revision or raise without modifying the input."""
    result = project
    for index, op in enumerate(Batch.validate_python(operations)):
        try:
            result = _apply(result, op)
        except ValueError as exc:
            raise ValueError(f"Operation {index} ({op.op}): {exc}") from exc
    return _change(result, revision=project.revision + 1) if result != project else project
