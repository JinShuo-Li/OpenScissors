"""Immutable edit data. Timeline spans use frames, source offsets use exact seconds."""

from collections.abc import Iterable
from fractions import Fraction
from graphlib import TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, StrictBool, model_validator

from .captions import Cue, Style
from .colors import Color, Opaque
from .effects import Card, Picture, Transition
from .sound import Mix
from .timing import Clock, Count, Frame, FrameRange, Rational, Record

Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]
Kind = Literal["video", "audio"]


class MediaInfo(Record):
    alpha: bool = False
    fps: Rational | None = None
    width: int | None = None
    height: int | None = None
    rotation: int = 0
    aspect: str | None = None
    color: str | None = None
    transfer: str | None = None
    layout: str | None = None
    timecode: str | None = None
    fingerprint: str | None = None


class MotionSource(Record):
    directory: str
    entry: str
    composition: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    props_json: str
    opaque: bool = False


class Asset(Record):
    kind: Literal["media", "image", "solid", "card"] = "media"
    motion: MotionSource | None = None
    info: MediaInfo = MediaInfo()
    bin: str = ""
    tags: tuple[str, ...] = ()
    rating: int = Field(default=0, ge=0, le=5)
    proxy: str | None = None
    solid: Color | None = None
    card: Card | None = None
    id: Id
    path: str = ""
    duration: Rational | None = Field(default=None, gt=0)
    streams: tuple[Kind, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _synthetic_streams(cls, data):
        if isinstance(data, dict):
            kind = data.get("kind", "media")
            if kind in ("image", "solid", "card") and not data.get("streams"):
                return {**data, "streams": ("video",)}
        return data

    @model_validator(mode="after")
    def check_kind(self) -> Self:
        if self.kind == "media":
            if not self.path:
                raise ValueError("Media asset requires a path")
            if self.duration is None:
                raise ValueError("Media asset requires a duration")
            if not self.streams:
                raise ValueError("Asset requires at least one stream")
            if self.solid is not None or self.card is not None:
                raise ValueError("Media asset cannot carry a solid or card definition")
            return self
        if self.motion is not None or self.duration is not None or self.proxy:
            raise ValueError("Native assets are unbounded and cannot carry motion, proxy or duration")
        if self.streams != ("video",):
            raise ValueError("Native assets only expose a video stream")
        if self.kind == "image":
            if not self.path:
                raise ValueError("Image asset requires a path")
            if self.solid is not None or self.card is not None:
                raise ValueError("Image asset cannot carry a solid or card definition")
        elif self.kind == "solid":
            if self.solid is None or self.path or self.card is not None:
                raise ValueError("Solid asset requires a solid colour and no path or card")
        else:
            if self.card is None or self.path or self.solid is not None:
                raise ValueError("Card asset requires a card definition and no path or solid")
        return self


class Marker(Record):
    id: Id
    kind: Literal["word", "beat", "event"] = "event"
    at: Frame
    text: str = ""


class Observation(Record):
    """A timed source fact referenced to an asset stream and fingerprint."""

    id: Id
    kind: Literal["word", "speech", "beat", "shot"]
    asset: Id
    stream: Literal["audio", "video"] = "audio"
    start: Rational = Field(default=Fraction(0), ge=0)
    end: Rational | None = None
    text: str = ""
    speaker: str = ""
    confidence: float | None = Field(default=None, ge=0, le=1)
    provider: str = "manual"
    version: str = "1"
    settings: str = ""
    fingerprint: str | None = None
    manual: bool = False

    @model_validator(mode="before")
    @classmethod
    def _infer_stream(cls, data):
        if isinstance(data, dict) and not data.get("stream"):
            kind = data.get("kind")
            return {**data, "stream": "video" if kind == "shot" else "audio"}
        return data

    @model_validator(mode="after")
    def check_kind(self) -> Self:
        if self.kind == "shot" and self.stream != "video":
            raise ValueError("Shot observations require the video stream")
        if self.kind != "shot" and self.stream != "audio":
            raise ValueError("Word, speech and beat observations require the audio stream")
        if self.kind == "beat":
            if self.end is not None:
                raise ValueError("Beat observations are points; omit end")
        elif self.end is None or self.end <= self.start:
            raise ValueError("Timed observations require end after start")
        return self

    def reference(self) -> dict:
        """The source reference shared with analysis caches and query output."""
        return {
            "asset": self.asset,
            "stream": self.stream,
            "start": str(self.start),
            "end": None if self.end is None else str(self.end),
            "fingerprint": self.fingerprint,
            "provider": self.provider,
            "version": self.version,
            "settings": self.settings,
        }


class ProtectedRange(Record):
    """A timeline span automatic or range edits must leave untouched."""

    id: Id
    span: FrameRange
    label: str = ""
    tracks: tuple[Id, ...] = ()


class SavedSelection(Record):
    """A named half-open timeline range persisted with the project."""

    id: Id
    span: FrameRange
    label: str = ""


class ComponentSelection(Record):
    """Stable IDs plus an optional half-open timeline window for a component."""

    sequence: Id = "main"
    tracks: tuple[Id, ...] = ()
    clips: tuple[Id, ...] = ()
    assets: tuple[Id, ...] = ()
    range: FrameRange | None = None
    roles: dict[str, Id] = {}
    observations: tuple[Id, ...] = ()
    occurrences: dict[Id, int] = {}

    @model_validator(mode="before")
    @classmethod
    def _shorthand_roles(cls, data):
        if isinstance(data, dict):
            known = set(cls.model_fields)
            extra = {k: v for k, v in data.items() if k not in known}
            if extra:
                if any(not isinstance(v, str) for v in extra.values()):
                    raise ValueError(
                        "Selection roles map role names to track or clip IDs"
                    )
                roles = dict(data.get("roles") or {})
                roles.update(extra)
                return {**{k: v for k, v in data.items() if k in known}, "roles": roles}
        return data

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        for name, values in (
            ("track", self.tracks),
            ("clip", self.clips),
            ("asset", self.assets),
            ("observation", self.observations),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"Selection {name} IDs must be unique")
        for role in self.roles:
            if not role or not all(c.isalnum() or c in "_-" for c in role):
                raise ValueError("Invalid selection role name")
        for value in self.occurrences.values():
            if value < 0:
                raise ValueError("Selection occurrence indices cannot be negative")
        return self


class OwnedField(Record):
    """One JSON field generated by a component and its previous value."""

    path: str = Field(min_length=1)
    value: JsonValue
    original: JsonValue | None = None
    existed: bool = True


class ComponentInstance(Record):
    """A versioned component application with its parameters and owned fields."""

    id: Id
    component: str = Field(pattern=r"^[a-z0-9_][a-z0-9_.-]*$")
    version: str = Field(min_length=1)
    preset: str = ""
    sequence: Id = "main"
    selection: ComponentSelection = ComponentSelection()
    params: dict[str, JsonValue] = {}
    tokens: dict[str, JsonValue] = {}
    token_overrides: dict[str, JsonValue] = {}
    fields: tuple[OwnedField, ...] = ()
    metadata: dict[str, JsonValue] = {}


class GroupTransition(Record):
    """A sequence-level cut between explicit video-track layer groups."""

    id: Id
    at: Frame
    transition: Transition
    outgoing: tuple[Id, ...] = Field(min_length=1)
    incoming: tuple[Id, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_groups(self) -> Self:
        _unique(self.outgoing, "outgoing group track")
        _unique(self.incoming, "incoming group track")
        return self

    @property
    def start(self) -> int:
        return self.at - self.transition.frames // 2

    @property
    def end(self) -> int:
        return self.at + (self.transition.frames - self.transition.frames // 2)


class Anchor(Record):
    target: Id
    offset: int = 0


class Clip(Record):
    nested: StrictBool = False
    picture: Picture = Picture()
    transition: Transition | None = None
    mix: Mix = Mix()
    rate: Rational = Fraction(1)
    end_rate: Rational | None = None
    interpolation: Literal["nearest", "blend", "flow"] = "nearest"
    anchor: Anchor | None = None
    enabled: StrictBool = True

    @model_validator(mode="after")
    def check_rate(self) -> Self:
        if self.end_rate is not None and self.rate * self.end_rate < 0:
            raise ValueError("Split at a change of direction")
        return self

    id: Id
    asset: Id
    span: FrameRange
    source_in: Rational = Field(default=Fraction(0), ge=0)

    def source_time(self, frame: int, fps: Fraction) -> Fraction:
        """Map an edit boundary, including the exclusive end, to source seconds."""
        if not self.span.start <= frame <= self.span.end:
            raise ValueError(f"Frame {frame} is outside clip {self.id}")
        return self.map_time(frame, fps)

    def velocity(self, frame: int) -> Fraction:
        if self.end_rate is None:
            return self.rate
        return self.rate + (self.end_rate - self.rate) * Fraction(
            frame - self.span.start, self.span.length
        )

    def map_time(self, frame: int, fps: Fraction) -> Fraction:
        """Integrate the linear speed curve, including trim handles."""
        return self.source_in + (frame - self.span.start) * (
            self.rate + self.velocity(frame)
        ) / (2 * fps)

    def timeline_frame(self, seconds: Fraction, fps: Fraction) -> int:
        """Nearest boundary. A hold resolves to its first frame."""
        end = self.source_time(self.span.end, fps)
        if not min(self.source_in, end) <= seconds <= max(self.source_in, end):
            raise ValueError("Source time outside clip")
        lo, hi = self.span.start, self.span.end
        while lo < hi:
            mid = (lo + hi) // 2
            if (self.map_time(mid, fps) - seconds) * (1 if end >= self.source_in else -1) < 0:
                lo = mid + 1
            else:
                hi = mid
        return min(
            (lo, max(self.span.start, lo - 1)),
            key=lambda n: abs(self.map_time(n, fps) - seconds),
        )


class Track(Record):
    mix: Mix = Mix()
    muted: bool = False
    duck_by: Id | None = None
    id: Id
    kind: Kind
    locked: StrictBool = False
    clips: tuple[Clip, ...] = ()

    @model_validator(mode="after")
    def check_order(self) -> Self:
        for left, right in zip(self.clips, self.clips[1:], strict=False):
            if left.span.end > right.span.start:
                raise ValueError(
                    f"Unordered or overlapping clips on {self.id}: {left.id}, {right.id}"
                )
        return self


def _unique(ids: Iterable[str], kind: str) -> None:
    seen = set()
    for key in ids:
        if key in seen:
            raise ValueError(f"Duplicate {kind} ID: {key}")
        seen.add(key)


def _handle_ok(clip: Clip, n: int, fps: Fraction, duration: Fraction, edge: int) -> bool:
    return (
        0 <= clip.map_time(n, fps) <= duration
        and clip.velocity(n) * clip.velocity(edge) >= 0
    )


def _available_handles(
    clip: Clip,
    boundary: int,
    toward: int,
    need: int,
    fps: Fraction,
    duration: Fraction,
    edge: int,
) -> int:
    for k in range(need, -1, -1):
        if _handle_ok(clip, boundary + toward * k, fps, duration, edge):
            return k
    return 0


def handle_error(
    clip: Clip,
    boundary: int,
    toward: int,
    need: int,
    fps: Fraction,
    duration: Fraction,
    edge: int,
) -> str:
    """Describe the exact shortfall so callers can fix source_in or length once."""
    side = "outgoing" if toward > 0 else "incoming"
    available = _available_handles(clip, boundary, toward, need, fps, duration, edge)
    anchor = clip.map_time(boundary, fps)
    required_time = abs(clip.map_time(boundary + toward * need, fps) - anchor)
    available_time = abs(clip.map_time(boundary + toward * available, fps) - anchor)
    return (
        f"Insufficient transition handles on {clip.id}: needs {need} frames "
        f"({float(required_time):.3f} s) of {side} handle, has {available} frames "
        f"({float(available_time):.3f} s), short by {need - available} frames "
        f"({float(required_time - available_time):.3f} s)"
    )


class Sequence(Clock):
    background: Opaque = "#000000"
    cues: tuple[Cue, ...] = ()
    selections: tuple[SavedSelection, ...] = ()
    transitions: tuple[GroupTransition, ...] = ()
    styles: tuple[Style, ...] = (Style(),)
    master: Mix = Mix()
    lufs: float | None = Field(default=None, ge=-70, le=-5)
    id: Id
    width: Count = 1920
    height: Count = 1080
    markers: tuple[Marker, ...] = ()
    protected: tuple[ProtectedRange, ...] = ()
    tracks: tuple[Track, ...] = ()

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        _unique((t.id for t in self.tracks), "track")
        _unique((c.id for t in self.tracks for c in t.clips), "clip")
        _unique(
            [m.id for m in self.markers]
            + [c.id for t in self.tracks for c in t.clips]
            + [g.id for g in self.transitions]
            + [p.id for p in self.protected],
            "timeline item",
        )
        _unique((p.id for p in self.protected), "protected range")
        track_ids = {t.id for t in self.tracks}
        for protection in self.protected:
            for name in protection.tracks:
                if name not in track_ids:
                    raise ValueError(
                        f"Protected range {protection.id} references unknown track: {name}"
                    )
        audio = {t.id for t in self.tracks if t.kind == "audio"}
        for t in self.tracks:
            if t.duck_by and (t.id not in audio or t.duck_by not in audio - {t.id}):
                raise ValueError("Sidechain must reference another audio track")
        _unique((s.id for s in self.selections), "selection")
        _unique((g.id for g in self.transitions), "group transition")
        ordered = sorted(self.transitions, key=lambda g: (g.start, g.end))
        for left, right in zip(ordered, ordered[1:], strict=False):
            if right.start < left.end:
                raise ValueError("Group transition windows overlap")
        _unique((s.name for s in self.styles), "caption style")
        cue_ids = [c.id for c in self.cues if c.id is not None]
        if len(set(cue_ids)) != len(cue_ids):
            raise ValueError("Duplicate cue ID")
        names = {s.name for s in self.styles}
        for cue in self.cues:
            for name in [cue.style, *(part.style for part in cue.emphasis)]:
                if name not in names:
                    raise ValueError(f"Unknown caption style: {name}")
        self.positions()
        return self

    def resolve_time(self, label: str) -> int:
        if label.startswith("@"):
            positions = self.positions()
            if label[1:] not in positions:
                raise ValueError(f"Unknown timeline item: {label}")
            return positions[label[1:]]
        return int(label) if label.isdigit() else self.frame_at(label)

    def positions(self) -> dict[str, int]:
        starts = {m.id: m.at for m in self.markers}
        clips = {c.id: c for t in self.tracks for c in t.clips}
        visiting = set()

        def resolve(key):
            if key in visiting:
                raise ValueError(f"Anchor cycle at {key}")
            if key not in starts:
                visiting.add(key)
                c = clips[key]
                a = c.anchor
                starts[key] = (
                    resolve(a.target) + a.offset
                    if a and (a.target in clips or a.target in starts)
                    else c.span.start
                )
                visiting.remove(key)
            return starts[key]

        for key in clips:
            resolve(key)
        return starts

    @property
    def orphans(self) -> list[str]:
        positions = self.positions()
        return [
            c.id
            for t in self.tracks
            for c in t.clips
            if c.anchor and c.anchor.target not in positions
        ]

    @property
    def duration_frames(self) -> int:
        return max(
            [
                0,
                *[t.clips[-1].span.end for t in self.tracks if t.clips],
                *[c.span.end for c in self.cues],
            ]
        )


class Project(Record):
    schema_version: Literal[1] = 1
    revision: Frame = 0
    assets: tuple[Asset, ...] = ()
    sequences: tuple[Sequence, ...] = ()
    observations: tuple[Observation, ...] = ()
    components: tuple[ComponentInstance, ...] = ()

    def asset(self, name: str) -> Asset:
        for asset in self.assets:
            if asset.id == name:
                return asset
        raise ValueError(f"Unknown asset: {name}")

    def sequence(self, name: str) -> Sequence:
        for seq in self.sequences:
            if seq.id == name:
                return seq
        raise ValueError(f"Unknown sequence: {name}")

    def component_instance(self, name: str) -> ComponentInstance:
        for instance in self.components:
            if instance.id == name:
                return instance
        raise ValueError(f"Unknown component instance: {name}")

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        _unique((a.id for a in self.assets), "asset")
        _unique((s.id for s in self.sequences), "sequence")
        _unique((c.id for c in self.components), "component instance")
        assets = {a.id: a for a in self.assets}
        children = {
            seq.id: {c.asset for t in seq.tracks for c in t.clips if c.nested}
            for seq in self.sequences
        }
        # CycleError is a ValueError, so bad documents fail at the same boundary as edits.
        TopologicalSorter(children).prepare()

        def duration(clip):
            if clip.nested:
                child = self.sequence(clip.asset)
                return child.duration_frames / child.fps
            asset = assets.get(clip.asset)
            if asset is None:
                raise ValueError(f"Unknown asset: {clip.asset}")
            return asset.duration

        def unbounded(clip):
            return (not clip.nested) and clip.asset in assets and assets[clip.asset].kind != "media"

        for seq in self.sequences:
            for track in seq.tracks:
                last_end = 0
                for index, clip in enumerate(track.clips):
                    if clip.transition:
                        prev = track.clips[index - 1]
                        cut = clip.span.start
                        left = clip.transition.frames // 2
                        right = clip.transition.frames - left
                        if (
                            not index
                            or track.kind != "video"
                            or prev.span.end != cut
                            or cut - left < max(last_end, prev.span.start)
                            or cut + right > clip.span.end
                        ):
                            raise ValueError(
                                "A transition requires adjacent clips and space on both sides"
                            )
                        last_end = cut + right
                        for c, n, need, toward, edge, boundary in (
                            (
                                prev,
                                cut + right,
                                right,
                                1,
                                prev.span.start,
                                prev.span.end,
                            ),
                            (
                                clip,
                                cut - left,
                                left,
                                -1,
                                clip.span.end,
                                clip.span.start,
                            ),
                        ):
                            if unbounded(c):
                                continue
                            if not _handle_ok(c, n, seq.fps, duration(c), edge):
                                raise ValueError(
                                    handle_error(
                                        c,
                                        boundary,
                                        toward,
                                        need,
                                        seq.fps,
                                        duration(c),
                                        edge,
                                    )
                                )
                    if not clip.nested and clip.asset not in assets:
                        raise ValueError(f"Unknown asset: {clip.asset}")
                    if not clip.nested and track.kind not in assets[clip.asset].streams:
                        raise ValueError(f"Asset {clip.asset} has no {track.kind} stream")
                    if unbounded(clip):
                        continue
                    length = duration(clip)
                    end = clip.source_time(clip.span.end, seq.fps)
                    if (
                        min(clip.source_in, end) < 0
                        or max(clip.source_in, end) > length
                        or (clip.source_in == end == length)
                    ):
                        raise ValueError(f"Clip {clip.id} exceeds asset {clip.asset}")
            tracks = {track.id: track for track in seq.tracks}
            for gt in seq.transitions:
                start, end = gt.start, gt.end
                if start < 0 or gt.at <= 0 or gt.at >= seq.duration_frames:
                    raise ValueError(
                        f"Group transition {gt.id} cut must lie inside the sequence"
                    )
                if end > seq.duration_frames:
                    raise ValueError(f"Group transition {gt.id} exceeds sequence duration")
                for name in (*gt.outgoing, *gt.incoming):
                    track = tracks.get(name)
                    if track is None or track.kind != "video":
                        raise ValueError(
                            f"Group transition {gt.id} references unknown video track: {name}"
                        )
                allowed = set(gt.outgoing) | set(gt.incoming)
                for track in seq.tracks:
                    if track.kind != "video" or track.muted:
                        continue
                    for clip in track.clips:
                        if not clip.enabled:
                            continue
                        if clip.span.start < end and clip.span.end > start:
                            if track.id not in allowed:
                                raise ValueError(
                                    f"Layer track {track.id} crosses group transition "
                                    f"{gt.id} without group membership"
                                )
                            if clip.transition:
                                left = clip.transition.frames // 2
                                window = (
                                    clip.span.start - left,
                                    clip.span.start + clip.transition.frames - left,
                                )
                                if max(start, window[0]) < min(end, window[1]):
                                    raise ValueError(
                                        f"Group transition {gt.id} overlaps a clip transition"
                                    )
                for name in gt.outgoing:
                    clip = next(
                        (
                            c
                            for c in tracks[name].clips
                            if c.enabled and c.span.start <= gt.at - 1 < c.span.end
                        ),
                        None,
                    )
                    if clip is None:
                        continue
                    if clip.span.start > start:
                        raise ValueError(
                            f"Group transition {gt.id} starts before outgoing clip {clip.id}"
                        )
                    if not unbounded(clip) and end > clip.span.end:
                        need = end - clip.span.end
                        if not _handle_ok(
                            clip, end, seq.fps, duration(clip), clip.span.start
                        ):
                            raise ValueError(
                                handle_error(
                                    clip,
                                    clip.span.end,
                                    1,
                                    need,
                                    seq.fps,
                                    duration(clip),
                                    clip.span.start,
                                )
                            )
                for name in gt.incoming:
                    clip = next(
                        (
                            c
                            for c in tracks[name].clips
                            if c.enabled and c.span.start <= gt.at < c.span.end
                        ),
                        None,
                    )
                    if clip is None:
                        continue
                    if end > clip.span.end:
                        raise ValueError(
                            f"Group transition {gt.id} ends after incoming clip {clip.id}"
                        )
                    if not unbounded(clip) and start < clip.span.start:
                        need = clip.span.start - start
                        if not _handle_ok(
                            clip, start, seq.fps, duration(clip), clip.span.end
                        ):
                            raise ValueError(
                                handle_error(
                                    clip,
                                    clip.span.start,
                                    -1,
                                    need,
                                    seq.fps,
                                    duration(clip),
                                    clip.span.end,
                                )
                            )
        _unique((o.id for o in self.observations), "observation")
        for observation in self.observations:
            asset = assets.get(observation.asset)
            if asset is None:
                raise ValueError(f"Unknown asset: {observation.asset}")
            if observation.stream not in asset.streams:
                raise ValueError(
                    f"Asset {observation.asset} has no {observation.stream} stream "
                    f"for observation {observation.id}"
                )
        return self
