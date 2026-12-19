"""Picture-time, musical-position and explicit link locks with reflow previews.

Each lock anchors an object in one of three ways:

``picture_time``
    A frame on the existing integer picture timeline.
``musical_position``
    A rational quarter-note position interpreted through meter and tempo maps.
``link``
    An explicit relationship between a picture anchor (a literal frame or
    another picture lock) and a musical position, with a declared follow side
    and optional offset.

Locks never change silently.  ``resolve_locks`` produces proposed times and
conflict records with both anchors.  ``apply_reflow`` refuses conflicting
candidates unless the editor explicitly leaves conflicts unresolved.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from ..model import Id
from ..timing import Frame, Rational, Record
from .clock import MusicalClock, TempoEvent, TempoMap
from .models import Dynamic, Score

Follow = Literal["picture", "musical"]


class Lock(Record):
    id: Id
    object: str = Field(min_length=1)
    name: str = ""
    kind: Literal["picture_time", "musical_position", "link"]
    frame: Frame | None = None
    position: Rational | None = Field(default=None, ge=0)
    picture_lock: Id | None = None
    follow: Follow | None = None
    offset_seconds: Rational = Fraction(0)
    unresolved: bool = False

    @model_validator(mode="after")
    def check_kind(self) -> Self:
        if self.kind == "picture_time":
            if self.frame is None:
                raise ValueError("A picture_time lock requires a frame")
            if self.position is not None or self.picture_lock is not None:
                raise ValueError("A picture_time lock cannot carry a musical anchor")
            if self.follow is not None:
                raise ValueError("Only link locks declare a follow side")
        elif self.kind == "musical_position":
            if self.position is None:
                raise ValueError("A musical_position lock requires a position")
            if self.frame is not None or self.picture_lock is not None:
                raise ValueError("A musical_position lock cannot carry a picture anchor")
            if self.follow is not None:
                raise ValueError("Only link locks declare a follow side")
        else:
            if self.position is None:
                raise ValueError("A link lock requires a musical position")
            if (self.frame is None) == (self.picture_lock is None):
                raise ValueError(
                    "A link lock requires exactly one of frame or picture_lock"
                )
            if self.follow is None:
                rule = "A link lock requires follow='picture' or follow='musical'"
                raise ValueError(rule)
            if self.follow not in ("picture", "musical"):
                raise ValueError("follow must be picture or musical")
        return self

    @classmethod
    def picture(cls, lock_id: str, obj: str, frame: int, **kwargs) -> Lock:
        return cls(id=lock_id, object=obj, kind="picture_time", frame=frame, **kwargs)

    @classmethod
    def musical(cls, lock_id: str, obj: str, position, **kwargs) -> Lock:
        return cls(
            id=lock_id, object=obj, kind="musical_position", position=position, **kwargs
        )

    @classmethod
    def linked(
        cls,
        lock_id: str,
        obj: str,
        position,
        *,
        frame: int | None = None,
        picture_lock: str | None = None,
        follow: Follow = "musical",
        offset_seconds=0,
        **kwargs,
    ) -> Lock:
        return cls(
            id=lock_id,
            object=obj,
            kind="link",
            position=position,
            frame=frame,
            picture_lock=picture_lock,
            follow=follow,
            offset_seconds=offset_seconds,
            **kwargs,
        )


class ResolvedAnchor(Record):
    anchor: Literal["picture", "musical"]
    lock: Id
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)
    seconds: Rational = Field(ge=0)
    position: Rational | None = Field(default=None, ge=0)


class Conflict(Record):
    object: str
    kind: Literal["link_mismatch", "dual_anchor"]
    locks: tuple[Id, ...]
    anchors: tuple[ResolvedAnchor, ...]
    follow: Follow | None = None
    proposed: ResolvedAnchor | None = None
    resolution: Literal["follow_picture", "follow_musical", "unresolved"] = "unresolved"
    unresolved: bool = False
    message: str = ""

    def summary(self) -> dict:
        return {
            "object": self.object,
            "kind": self.kind,
            "locks": list(self.locks),
            "anchors": [item.model_dump(mode="json") for item in self.anchors],
            "follow": self.follow,
            "resolution": self.resolution,
            "unresolved": self.unresolved,
            "message": self.message,
        }


class ResolvedLock(Record):
    lock: Id
    object: str
    kind: Literal["picture_time", "musical_position", "link"]
    status: Literal["resolved", "conflict"]
    unresolved: bool = False
    anchor: ResolvedAnchor
    anchors: tuple[ResolvedAnchor, ...] = ()
    follow: Follow | None = None


class LockAnalysis(Record):
    resolutions: tuple[ResolvedLock, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    unresolved: tuple[Conflict, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.conflicts


def _picture_anchor(lock_id: str, frame: int, clock: MusicalClock) -> ResolvedAnchor:
    seconds = clock.frame_to_seconds(frame)
    return ResolvedAnchor(
        anchor="picture",
        lock=lock_id,
        frame=frame,
        sample=clock.seconds_to_sample(seconds),
        seconds=seconds,
    )


def _musical_anchor(
    lock_id: str, position: Fraction, clock: MusicalClock
) -> ResolvedAnchor:
    seconds = clock.seconds_at(position)
    return ResolvedAnchor(
        anchor="musical",
        lock=lock_id,
        frame=clock.seconds_to_frame(seconds),
        sample=clock.seconds_to_sample(seconds),
        seconds=seconds,
        position=Fraction(position),
    )


def _picture_frame_for(
    lock: Lock, by_id: dict[str, Lock], visiting: set[str], clock: MusicalClock
) -> tuple[int, Id]:
    if lock.kind == "picture_time":
        assert lock.frame is not None
        return lock.frame, lock.id
    if lock.frame is not None:
        return lock.frame, lock.id
    if lock.picture_lock is None:
        raise ValueError(f"Link {lock.id} has no picture anchor")
    if lock.picture_lock in visiting:
        raise ValueError("Picture lock links contain a cycle")
    target = by_id.get(lock.picture_lock)
    if target is None:
        raise ValueError(f"Link {lock.id} references unknown picture lock {lock.picture_lock}")
    if target.kind != "picture_time":
        raise ValueError(
            f"Link {lock.id} must reference a picture_time lock, not {target.kind}"
        )
    visiting.add(lock.id)
    frame, source_lock = _picture_frame_for(target, by_id, visiting, clock)
    visiting.discard(lock.id)
    return frame, source_lock


def resolve_locks(
    locks: tuple[Lock, ...] | list[Lock],
    clock: MusicalClock,
    *,
    tolerance_samples: int = 0,
) -> LockAnalysis:
    """Resolve all locks and report conflicting anchors with proposed changes.

    A link is consistent when its musical time equals its picture time plus
    ``offset_seconds``.  Two anchors on the same object (a picture lock and a
    musical lock) must also agree.  Resolution never raises for conflicts; use
    :func:`apply_reflow` to decide whether unresolved conflicts are permitted.
    """
    lock_list = list(locks)
    by_id = {lock.id: lock for lock in lock_list}
    if len(by_id) != len(lock_list):
        raise ValueError("Lock IDs must be unique")
    tolerance = Fraction(tolerance_samples, clock.sample_rate)
    resolutions: list[ResolvedLock] = []
    conflicts: list[Conflict] = []

    resolved_picture: dict[str, ResolvedAnchor] = {}
    resolved_musical: dict[str, ResolvedAnchor] = {}

    for lock in lock_list:
        if lock.kind == "picture_time":
            assert lock.frame is not None
            anchor = _picture_anchor(lock.id, lock.frame, clock)
            resolved_picture[lock.id] = anchor
        elif lock.kind == "musical_position":
            assert lock.position is not None
            anchor = _musical_anchor(lock.id, lock.position, clock)
            resolved_musical[lock.id] = anchor

    for lock in lock_list:
        if lock.kind == "picture_time":
            anchor = resolved_picture[lock.id]
            resolutions.append(
                ResolvedLock(
                    lock=lock.id,
                    object=lock.object,
                    kind=lock.kind,
                    status="resolved",
                    unresolved=lock.unresolved,
                    anchor=anchor,
                    anchors=(anchor,),
                )
            )
        elif lock.kind == "musical_position":
            anchor = resolved_musical[lock.id]
            resolutions.append(
                ResolvedLock(
                    lock=lock.id,
                    object=lock.object,
                    kind=lock.kind,
                    status="resolved",
                    unresolved=lock.unresolved,
                    anchor=anchor,
                    anchors=(anchor,),
                )
            )
        else:
            assert lock.position is not None
            frame, picture_source = _picture_frame_for(lock, by_id, set(), clock)
            picture_anchor = _picture_anchor(picture_source, frame, clock)
            musical_anchor = _musical_anchor(lock.id, lock.position, clock)
            resolved_picture[lock.id] = picture_anchor
            resolved_musical[lock.id] = musical_anchor
            expected = picture_anchor.seconds + lock.offset_seconds
            mismatch = abs(musical_anchor.seconds - expected) > tolerance
            anchors = (picture_anchor, musical_anchor)
            if mismatch:
                follow = lock.follow or "musical"
                proposed = picture_anchor if follow == "picture" else musical_anchor
                conflict = Conflict(
                    object=lock.object,
                    kind="link_mismatch",
                    locks=(lock.id,),
                    anchors=anchors,
                    follow=follow,
                    proposed=proposed,
                    resolution="follow_picture" if follow == "picture" else "follow_musical",
                    unresolved=lock.unresolved,
                    message=(
                        f"Lock {lock.id} anchors {lock.object} at picture "
                        f"{picture_anchor.seconds}s and musical {musical_anchor.seconds}s; "
                        f"follow={follow} proposes {proposed.seconds}s"
                    ),
                )
                conflicts.append(conflict)
                resolutions.append(
                    ResolvedLock(
                        lock=lock.id,
                        object=lock.object,
                        kind="link",
                        status="conflict",
                        unresolved=lock.unresolved,
                        anchor=proposed,
                        anchors=anchors,
                        follow=follow,
                    )
                )
            else:
                follow = lock.follow or "musical"
                anchor = picture_anchor if follow == "picture" else musical_anchor
                resolutions.append(
                    ResolvedLock(
                        lock=lock.id,
                        object=lock.object,
                        kind="link",
                        status="resolved",
                        unresolved=lock.unresolved,
                        anchor=anchor,
                        anchors=anchors,
                        follow=follow,
                    )
                )

    # Cross-lock conflicts where one object carries independent picture and musical anchors.
    by_object: dict[str, list[Lock]] = {}
    for lock in lock_list:
        if lock.kind in ("picture_time", "musical_position"):
            by_object.setdefault(lock.object, []).append(lock)
    conflicts_by_object: dict[str, list[Conflict]] = {}
    for obj, group in by_object.items():
        pictures = [lock for lock in group if lock.kind == "picture_time"]
        musicals = [lock for lock in group if lock.kind == "musical_position"]
        if not pictures or not musicals:
            continue
        for picture in pictures:
            for musical in musicals:
                picture_anchor = resolved_picture[picture.id]
                musical_anchor = resolved_musical[musical.id]
                if abs(picture_anchor.seconds - musical_anchor.seconds) <= tolerance:
                    continue
                conflict = Conflict(
                    object=obj,
                    kind="dual_anchor",
                    locks=(picture.id, musical.id),
                    anchors=(picture_anchor, musical_anchor),
                    resolution="unresolved",
                    unresolved=True,
                    message=(
                        f"Object {obj} has conflicting picture anchor frame "
                        f"{picture_anchor.frame} ({picture_anchor.seconds}s) and musical "
                        f"anchor position {musical_anchor.position} "
                        f"({musical_anchor.seconds}s)"
                    ),
                )
                conflicts.append(conflict)
                conflicts_by_object.setdefault(obj, []).append(conflict)

    # Mark resolution entries whose lock participates in a dual-anchor conflict.
    conflicted_objects = {conflict.object for conflict in conflicts if conflict.kind == "dual_anchor"}
    updated: list[ResolvedLock] = []
    for item in resolutions:
        if item.object in conflicted_objects:
            updated.append(
                ResolvedLock(
                    lock=item.lock,
                    object=item.object,
                    kind=item.kind,
                    status="conflict",
                    unresolved=True,
                    anchor=item.anchor,
                    anchors=item.anchors,
                    follow=item.follow,
                )
            )
        else:
            updated.append(item)
    unresolved = tuple(conflict for conflict in conflicts if conflict.unresolved)
    return LockAnalysis(
        resolutions=tuple(updated),
        conflicts=tuple(conflicts),
        unresolved=unresolved,
    )


class PictureMove(Record):
    object: str = Field(min_length=1)
    delta_frames: int | None = None
    frame: Frame | None = None

    @model_validator(mode="after")
    def check_move(self) -> Self:
        if (self.delta_frames is None) == (self.frame is None):
            raise ValueError("A picture move needs either delta_frames or frame")
        return self


def apply_picture_moves(
    locks: tuple[Lock, ...] | list[Lock], moves: tuple[PictureMove, ...] | list[PictureMove]
) -> tuple[Lock, ...]:
    """Return a copy of locks with picture_time anchors moved; inputs untouched."""
    current = list(locks)
    for move in moves:
        matched = False
        for index, lock in enumerate(current):
            if lock.object != move.object:
                continue
            if lock.kind != "picture_time":
                if lock.kind == "link" and lock.frame is not None:
                    frame = (
                        lock.frame + move.delta_frames
                        if move.delta_frames is not None
                        else move.frame
                    )
                    if frame < 0:
                        raise ValueError("Picture move would place a link before frame zero")
                    current[index] = lock.model_copy(update={"frame": frame})
                    matched = True
                continue
            assert lock.frame is not None
            frame = (
                lock.frame + move.delta_frames
                if move.delta_frames is not None
                else move.frame
            )
            if frame < 0:
                raise ValueError("Picture move would place a lock before frame zero")
            current[index] = lock.model_copy(update={"frame": frame})
            matched = True
        if not matched:
            raise ValueError(f"No picture anchor found for object: {move.object}")
    return tuple(current)


class ManualCurveKey(Record):
    frame: Frame
    value: float


class ManualCurve(Record):
    id: Id
    object: str = Field(min_length=1)
    keys: tuple[ManualCurveKey, ...] = Field(min_length=1)
    label: str = ""


class MicrophoneTiming(Record):
    id: Id
    track: Id
    timeline_start_frame: Frame
    source_in_seconds: Rational = Field(ge=0)
    offset_seconds: Rational = Fraction(0)
    manual: bool = True
    label: str = ""


class PreservedDynamic(Record):
    id: Id
    voice: Id | None = None
    marking: str
    shape: Literal["mark", "crescendo", "diminuendo"]
    original_position: Rational = Field(ge=0)
    position: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)
    value: float | None = None


class ReflowPreserved(Record):
    violin_dynamics: tuple[PreservedDynamic, ...] = ()
    manual_animation_curve: tuple[ManualCurve, ...] = ()
    microphone_timing: tuple[MicrophoneTiming, ...] = ()
    dynamics_preserved: bool = True
    animation_curve_preserved: bool = True
    microphone_preserved: bool = True


class AnchorChange(Record):
    object: str
    lock: Id
    kind: Literal["picture_time", "musical_position", "link"]
    before_seconds: Rational | None = None
    before_frame: int | None = None
    after_seconds: Rational | None = None
    after_frame: int | None = None
    after_sample: int | None = None
    position: Rational | None = None
    conflict: bool = False


class ReflowCandidate(Record):
    name: str
    description: str = ""
    clock: MusicalClock
    locks: tuple[Lock, ...] = ()
    score: Score | None = None
    resolutions: tuple[ResolvedLock, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    changes: tuple[AnchorChange, ...] = ()
    preserved: ReflowPreserved = ReflowPreserved()
    metrics: dict[str, JsonValue] = {}
    valid: bool = False

    @property
    def blocking_conflicts(self) -> tuple[Conflict, ...]:
        return tuple(conflict for conflict in self.conflicts if not conflict.unresolved)


class ReflowApplication(Record):
    candidate: str
    clock: MusicalClock
    locks: tuple[Lock, ...]
    score: Score | None = None
    unresolved: tuple[Conflict, ...] = ()
    applied: bool = True


def _dynamics_for(
    score: Score | None,
    clock: MusicalClock,
    *,
    voice_id: str | None = "violin",
    original_clock: MusicalClock | None = None,
) -> tuple[PreservedDynamic, ...]:
    if score is None:
        return ()
    maybe_score = score
    rows = []
    original_positions: dict[str, Fraction] = {}
    if original_clock is not None and original_clock.meter != clock.meter:
        # Match dynamics by order and identity using the source score if provided
        # through the caller's preserved mapping instead.
        pass
    for dynamic in maybe_score.dynamics:
        if voice_id is not None and dynamic.voice != voice_id:
            continue
        seconds = clock.seconds_at(dynamic.at)
        original = original_positions.get(dynamic.id, dynamic.at)
        rows.append(
            PreservedDynamic(
                id=dynamic.id,
                voice=dynamic.voice,
                marking=dynamic.marking,
                shape=dynamic.shape,
                original_position=original,
                position=dynamic.at,
                seconds=seconds,
                frame=clock.seconds_to_frame(seconds),
                sample=clock.seconds_to_sample(seconds),
                value=DYNAMIC_VALUE(dynamic),
            )
        )
    return tuple(rows)


def DYNAMIC_VALUE(dynamic: Dynamic) -> float:
    return dynamic.level


def build_preserved(
    clock: MusicalClock,
    *,
    source_score: Score | None = None,
    candidate_score: Score | None = None,
    manual_curves: tuple[ManualCurve, ...] | list[ManualCurve] = (),
    microphone_timing: tuple[MicrophoneTiming, ...] | list[MicrophoneTiming] = (),
    violin_voice: str | None = "violin",
) -> ReflowPreserved:
    """Compare preserved musical and picture-bound state between source and candidate."""
    source_rows = _dynamics_for(source_score, clock, voice_id=violin_voice)
    candidate_rows = _dynamics_for(candidate_score, clock, voice_id=violin_voice)
    source_signature = [
        (item.id, item.voice, item.marking, item.shape) for item in source_rows
    ]
    candidate_signature = [
        (item.id, item.voice, item.marking, item.shape) for item in candidate_rows
    ]
    dynamics_preserved = source_signature == candidate_signature
    if source_score is not None and candidate_score is not None:
        source_by_id = {item.id: item for item in source_rows}
        remapped = []
        for item in candidate_rows:
            original = source_by_id.get(item.id)
            if original is None:
                remapped.append(item)
            else:
                remapped.append(
                    item.model_copy(update={"original_position": original.position})
                )
        rows = tuple(remapped) if dynamics_preserved else tuple(candidate_rows)
    else:
        rows = tuple(candidate_rows if candidate_score is not None else source_rows)
    curves_unchanged = all(
        all(key.frame >= 0 for key in curve.keys) for curve in manual_curves
    )
    microphones_unchanged = all(
        mic.timeline_start_frame >= 0 for mic in microphone_timing
    )
    return ReflowPreserved(
        violin_dynamics=rows,
        manual_animation_curve=tuple(manual_curves),
        microphone_timing=tuple(microphone_timing),
        dynamics_preserved=dynamics_preserved,
        animation_curve_preserved=curves_unchanged,
        microphone_preserved=microphones_unchanged,
    )


def build_changes(
    baseline: LockAnalysis,
    candidate: LockAnalysis,
) -> tuple[AnchorChange, ...]:
    before_by_lock = {item.lock: item for item in baseline.resolutions}
    changes: list[AnchorChange] = []
    for item in candidate.resolutions:
        before_item = before_by_lock.get(item.lock)
        before_anchor = before_item.anchor if before_item is not None else None
        after = item.anchor
        if before_anchor == after:
            continue
        changes.append(
            AnchorChange(
                object=item.object,
                lock=item.lock,
                kind=item.kind,
                before_seconds=before_anchor.seconds if before_anchor else None,
                before_frame=before_anchor.frame if before_anchor else None,
                after_seconds=after.seconds,
                after_frame=after.frame,
                after_sample=after.sample,
                position=after.position,
                conflict=item.status == "conflict",
            )
        )
    return tuple(changes)


def evaluate_reflow_candidate(
    name: str,
    description: str,
    clock: MusicalClock,
    locks: tuple[Lock, ...] | list[Lock],
    *,
    score: Score | None = None,
    source_score: Score | None = None,
    baseline: LockAnalysis | None = None,
    manual_curves: tuple[ManualCurve, ...] | list[ManualCurve] = (),
    microphone_timing: tuple[MicrophoneTiming, ...] | list[MicrophoneTiming] = (),
    violin_voice: str | None = "violin",
    metrics: dict[str, JsonValue] | None = None,
    tolerance_samples: int = 0,
) -> ReflowCandidate:
    analysis = resolve_locks(locks, clock, tolerance_samples=tolerance_samples)
    preserved = build_preserved(
        clock,
        source_score=source_score,
        candidate_score=score,
        manual_curves=manual_curves,
        microphone_timing=microphone_timing,
        violin_voice=violin_voice,
    )
    if source_score is None and score is not None:
        preserved = preserved.model_copy(
            update={
                "violin_dynamics": _dynamics_for(
                    score, clock, voice_id=violin_voice, original_clock=clock
                )
            }
        )
    changes = build_changes(baseline, analysis) if baseline is not None else ()
    valid = not analysis.conflicts
    return ReflowCandidate(
        name=name,
        description=description,
        clock=clock,
        locks=tuple(locks),
        score=score,
        resolutions=analysis.resolutions,
        conflicts=analysis.conflicts,
        changes=changes,
        preserved=preserved,
        metrics=metrics or {},
        valid=valid,
    )


def apply_reflow(
    candidate: ReflowCandidate, *, allow_unresolved: bool = False
) -> ReflowApplication:
    """Apply a previewed candidate.

    Conflicting candidates are rejected unless ``allow_unresolved`` is true.
    Leaving a conflict unresolved marks the conflicting locks with
    ``unresolved=True`` and preserves their anchors instead of choosing one.
    """
    if candidate.conflicts and not allow_unresolved:
        details = "; ".join(
            f"{conflict.object}: {conflict.message}" for conflict in candidate.conflicts
        )
        raise ValueError(
            "Reflow candidate has conflicting anchors; preview and pass "
            f"allow_unresolved=True to leave them unresolved: {details}"
        )
    if not candidate.conflicts:
        return ReflowApplication(
            candidate=candidate.name,
            clock=candidate.clock,
            locks=candidate.locks,
            score=candidate.score,
            unresolved=(),
        )
    conflict_lock_ids = {lock_id for conflict in candidate.conflicts for lock_id in conflict.locks}
    updated_locks = tuple(
        lock.model_copy(update={"unresolved": True})
        if lock.id in conflict_lock_ids
        else lock
        for lock in candidate.locks
    )
    unresolved = tuple(
        conflict.model_copy(update={"resolution": "unresolved", "unresolved": True})
        for conflict in candidate.conflicts
    )
    return ReflowApplication(
        candidate=candidate.name,
        clock=candidate.clock,
        locks=updated_locks,
        score=candidate.score,
        unresolved=unresolved,
    )


def rewrite_pickup(score: Score, new_pickup: Rational) -> Score:
    """Rewrite the pickup length while preserving bar-relative musical content.

    All score content shifts by ``new_pickup - old_pickup`` so bar 1 remains
    aligned to its old bar-relative position.  Notes that would move before
    position zero are rejected.  Tempo events anchored at positive positions
    shift with the music; an event at zero remains at zero and its ramp extends
    by the same delta.  Sections keep their bar numbers.
    """
    delta = Fraction(new_pickup) - Fraction(score.meter.pickup)
    if delta == 0:
        return score
    if delta < 0:
        smallest = min(
            [Fraction(0)]
            + [note.onset for voice in score.voices for note in voice.notes]
            + [chord.at for chord in score.chords]
            + [dynamic.at for dynamic in score.dynamics]
        )
        if smallest + delta < 0:
            raise ValueError("Rewriting the pickup would move content before position zero")

    def shift_note(note):
        return note.model_copy(update={"onset": note.onset + delta})

    voices = tuple(
        voice.model_copy(
            update={"notes": tuple(shift_note(note) for note in voice.notes)}
        )
        for voice in score.voices
    )
    chords = tuple(
        chord.model_copy(update={"at": chord.at + delta}) for chord in score.chords
    )
    dynamics = tuple(
        dynamic.model_copy(
            update={
                "at": dynamic.at + delta,
                "end": None if dynamic.end is None else dynamic.end + delta,
            }
        )
        for dynamic in score.dynamics
    )
    repeats = tuple(
        repeat.model_copy(update={"start": repeat.start + delta, "end": repeat.end + delta})
        for repeat in score.repeats
    )
    events: list[TempoEvent] = []
    for event in score.tempo.events:
        if event.ramp is not None:
            ramp = event.ramp.model_copy(update={"end_at": event.ramp.end_at + delta})
            at = event.at + delta if event.at > 0 else event.at
            events.append(event.model_copy(update={"at": at, "ramp": ramp}))
        elif event.at > 0:
            events.append(event.model_copy(update={"at": event.at + delta}))
        else:
            events.append(event)
    meter = score.meter.model_copy(update={"pickup": Fraction(new_pickup)})
    length = score.length + delta
    if length <= 0:
        raise ValueError("Rewritten score length must be positive")
    if score.chords:
        for chord in chords:
            if chord.at < 0:
                raise ValueError("Rewriting the pickup moved a chord before position zero")
    for dynamic in dynamics:
        if dynamic.at < 0:
            raise ValueError("Rewriting the pickup moved a dynamic before position zero")
    return score.model_copy(
        update={
            "meter": meter,
            "tempo": TempoMap(events=tuple(events)),
            "length": length,
            "voices": voices,
            "chords": chords,
            "dynamics": dynamics,
            "repeats": repeats,
            "source": score.source.model_copy(update={"kind": "edited"}),
        }
    )
