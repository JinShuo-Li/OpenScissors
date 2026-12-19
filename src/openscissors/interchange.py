"""NLE interchange with explicit, machine-readable loss reporting.

Supported targets are CMX3600 EDL, FCPXML 1.9 and OpenTimelineIO JSON. All
three exporters map the ordinary OpenScissors timeline (half-open frame spans,
rational source offsets, tracks, clips, markers and basic transitions) and emit
a loss report for every translation that is approximated or unsupported. An
optional OpenScissors extension block carries exact project/sequence records for
lossless round trips between OpenScissors installations; standard-only export
sets `include_extensions=False`.

Importers parse third-party documents without the extension by mapping the
format's native structure, and validate that native structure independently of
the extension before applying it.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr as xml_attr

from .captions import Style
from .colors import Color
from .effects import Picture, Transition
from .model import Asset, Clip, Marker, MediaInfo, Project, Sequence, Track
from .sound import Mix
from .store import Document
from .timing import FrameRange

FORMAT_VERSION = {"edl": "CMX3600", "fcpxml": "1.9", "otio": "OpenTimelineIO JSON"}
LOSS_REPORT_FORMAT = "openscissors.loss-report/1"
EXTENSION_FORMAT = "openscissors.interchange.extension/1"
OTIO_EXTENSION_KEY = "openscissors_extension"
_FCPXML_EXTENSION_RE = re.compile(
    r"^[ \t]*<!--\s*openscissors-extension:\s*([A-Za-z0-9+/=]+)\s*-->[ \t]*\r?\n?", re.M
)
_EDL_EXTENSION_RE = re.compile(
    r"^[ \t]*\* OSC EXTENSION:[ \t]*([A-Za-z0-9+/=]+)[ \t]*\r?\n?", re.M
)
_ID_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")


def _update(record, **fields):
    values = {name: getattr(record, name) for name in type(record).model_fields}
    return type(record).model_validate({**values, **fields})


def _changed_fields(record, default) -> list[str]:
    current = record.model_dump(mode="json")
    baseline = default.model_dump(mode="json")
    return [name for name in current if current[name] != baseline[name]]


class _Losses:
    def __init__(self, target: str, extensions: bool):
        self.target = target
        self.extensions = bool(extensions)
        self.items: list[dict] = []
        self._seen: set[str] = set()

    def add(
        self,
        code: str,
        category: str,
        severity: str,
        target: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        if severity not in ("lossy", "approximated", "unsupported"):
            raise ValueError("Unknown loss severity")
        payload = details or {}
        key = json.dumps(
            [code, category, target, payload], sort_keys=True, ensure_ascii=False
        )
        if key in self._seen:
            return
        self._seen.add(key)
        self.items.append(
            {
                "code": code,
                "category": category,
                "severity": severity,
                "target": target,
                "message": message,
                "preserved_by_extension": self.extensions,
                "details": payload,
            }
        )

    def report(self) -> dict:
        categories: dict[str, int] = {}
        severities: dict[str, int] = {}
        for item in self.items:
            categories[item["category"]] = categories.get(item["category"], 0) + 1
            severities[item["severity"]] = severities.get(item["severity"], 0) + 1
        return {
            "format": LOSS_REPORT_FORMAT,
            "target": self.target,
            "extensions": self.extensions,
            "count": len(self.items),
            "counts": {
                "by_category": dict(sorted(categories.items())),
                "by_severity": dict(sorted(severities.items())),
            },
            "has_unsupported": any(
                item["severity"] == "unsupported" for item in self.items
            ),
            "losses": self.items,
        }


@dataclass(frozen=True)
class _ClipView:
    track: Track
    clip: Clip
    span: FrameRange
    source_start: Fraction
    source_end: Fraction
    rate: Fraction
    end_rate: Fraction | None
    transition: Transition | None
    clipped: bool

    def source_at(self, frame: int, base: int, fps: Fraction) -> Fraction:
        return self.clip.map_time(frame + base, fps)


@dataclass(frozen=True)
class _TrackView:
    track: Track
    clips: list[_ClipView]


@dataclass(frozen=True)
class _View:
    project: Project
    seq: Sequence
    window: FrameRange | None
    base: int
    duration_frames: int
    tracks: list[_TrackView]
    markers: list[tuple[Marker, int]]

    def track_clips(self, track_id: str) -> list[_ClipView]:
        for item in self.tracks:
            if item.track.id == track_id:
                return item.clips
        return []

    def all_views(self) -> list[_ClipView]:
        return [clip for track in self.tracks for clip in track.clips]

    def asset_for(self, clip: Clip) -> Asset:
        if clip.nested:
            return Asset(
                id=clip.asset,
                path=f"nested://{clip.asset}",
                duration=Fraction(1),
                streams=("video", "audio"),
            )
        return self.project.asset(clip.asset)


def _build_view(project: Project, sequence: str, window) -> _View:
    seq = project.sequence(sequence)
    if window is not None:
        window = FrameRange.model_validate(window)
        if window.end > seq.duration_frames:
            raise ValueError("Interchange window exceeds sequence duration")
    limit_start = window.start if window is not None else 0
    limit_end = window.end if window is not None else seq.duration_frames
    base = window.start if window is not None else 0
    limit = FrameRange(start=limit_start, end=limit_end) if limit_start < limit_end else None
    track_views = []
    for track in seq.tracks:
        clips = []
        for clip in track.clips:
            if limit is None:
                continue
            inter = clip.span.intersect(limit)
            if inter is None:
                continue
            source_start = clip.map_time(inter.start, seq.fps)
            source_end = clip.map_time(inter.end, seq.fps)
            rate = clip.velocity(inter.start)
            end_rate = clip.velocity(inter.end) if clip.end_rate is not None else None
            transition = None
            if clip.transition is not None:
                frames = clip.transition.frames
                left = frames // 2
                right = frames - left
                if (
                    inter.start == clip.span.start
                    and limit_start <= clip.span.start - left
                    and limit_end >= clip.span.start + right
                ):
                    transition = clip.transition
            clips.append(
                _ClipView(
                    track=track,
                    clip=clip,
                    span=FrameRange(start=inter.start - base, end=inter.end - base),
                    source_start=source_start,
                    source_end=source_end,
                    rate=rate,
                    end_rate=end_rate,
                    transition=transition,
                    clipped=inter != clip.span,
                )
            )
        track_views.append(_TrackView(track=track, clips=clips))
    markers = [
        (marker, marker.at - base)
        for marker in seq.markers
        if limit is None or (limit.start <= marker.at < limit.end)
    ]
    return _View(
        project=project,
        seq=seq,
        window=window,
        base=base,
        duration_frames=(limit_end - base) if limit else 0,
        tracks=track_views,
        markers=markers,
    )


def _fraction(value: Any, label: str = "value") -> Fraction:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid rational {label}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"Non-finite {label}")
        return Fraction(str(value))
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"Invalid rational {label}") from exc


def _rate_fraction(value: Any, fallback: Fraction = Fraction(30)) -> Fraction:
    try:
        fraction = _fraction(value, "rate")
    except ValueError:
        return fallback
    if fraction <= 0:
        return fallback
    if isinstance(value, float):
        return fraction.limit_denominator(1001)
    return fraction


def _frame_from_time(seconds: Fraction, fps: Fraction) -> int:
    value = seconds * fps
    if value >= 0:
        return int(value + Fraction(1, 2))
    return -int(-value + Fraction(1, 2))


def _round_half_up(value: Fraction) -> int:
    if value >= 0:
        return int(value + Fraction(1, 2))
    return -int(-value + Fraction(1, 2))


def _sanitize_id(value: Any, fallback: str, used: set[str]) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        text = fallback
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "_", text)
    text = text.strip("._-")
    if not text:
        text = fallback
    if not re.match(r"^[a-zA-Z0-9_]", text):
        text = "_" + text
    text = text[:96]
    candidate = text
    counter = 2
    while candidate in used:
        candidate = f"{text}_{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def _asset_duration_needed(view: _View, asset_id: str, fps: Fraction) -> Fraction:
    ends: list[Fraction] = []
    for track_view in view.tracks:
        for item in track_view.clips:
            if item.clip.nested or item.clip.asset != asset_id:
                continue
            ends.extend([item.source_start, item.source_end])
            if item.transition is not None:
                velocity = max(abs(item.rate), abs(item.end_rate or item.rate))
                margin = item.transition.frames * velocity / fps
                ends.append(max(item.source_start, item.source_end) + margin)
    if not ends:
        return Fraction(1)
    longest = max(ends)
    if longest <= 0:
        return Fraction(1)
    return longest


def _primary_video_track(view: _View) -> _TrackView | None:
    videos = [
        item
        for item in view.tracks
        if item.track.kind == "video" and item.clips
    ]
    if not videos:
        return None
    return videos[0]


def _record_common_losses(losses: _Losses, view: _View, target: str) -> None:
    seq = view.seq
    project = view.project
    if len(project.sequences) > 1:
        losses.add(
            "project.other_sequences",
            "metadata",
            "unsupported",
            f"project:{project.sequences[0].id}",
            "Only the selected sequence is exported; other project sequences are omitted",
            {
                "sequences": [
                    item.id for item in project.sequences if item.id != seq.id
                ]
            },
        )
    if project.observations:
        losses.add(
            "project.observations",
            "metadata",
            "unsupported",
            f"project:{seq.id}",
            "Source observations are not part of interchange timelines",
            {"count": len(project.observations)},
        )
    if project.components:
        losses.add(
            "project.components",
            "metadata",
            "unsupported",
            f"project:{seq.id}",
            "Component instance ownership records are not part of interchange timelines",
            {"count": len(project.components)},
        )
    if seq.protected:
        losses.add(
            "sequence.protected",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "Protected ranges are not represented by interchange formats",
            {"ids": [item.id for item in seq.protected]},
        )
    if seq.selections:
        losses.add(
            "sequence.selections",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "Saved selections are not represented by interchange formats",
            {"ids": [item.id for item in seq.selections]},
        )
    if seq.background not in ("#000000", "#000000FF") and target in ("edl", "fcpxml", "otio"):
        losses.add(
            "sequence.background",
            "effect",
            "unsupported",
            f"sequence:{seq.id}",
            "Sequence background colour is not represented by the target",
            {"color": seq.background},
        )
    if target == "edl":
        losses.add(
            "sequence.resolution",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "CMX3600 EDL has no canvas dimensions; OpenScissors comments carry them for round trips",
            {"width": seq.width, "height": seq.height},
        )
        losses.add(
            "sequence.sample_rate",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "CMX3600 EDL has no audio sample rate; OpenScissors comments carry it for round trips",
            {"sample_rate": seq.sample_rate},
        )
    if target == "otio":
        losses.add(
            "sequence.canvas",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "OpenTimelineIO has no canvas dimensions; OpenScissors metadata carries them",
            {"width": seq.width, "height": seq.height},
        )
        losses.add(
            "sequence.sample_rate",
            "metadata",
            "lossy",
            f"sequence:{seq.id}",
            "OpenTimelineIO has no audio sample rate field; OpenScissors metadata carries it",
            {"sample_rate": seq.sample_rate},
        )
    if seq.transitions:
        for transition in seq.transitions:
            losses.add(
                "transition.group",
                "transition",
                "unsupported",
                f"group_transition:{transition.id}",
                "Sequence-level group transitions between track groups are not representable",
                {
                    "at": transition.at,
                    "kind": transition.transition.kind,
                    "frames": transition.transition.frames,
                    "outgoing": list(transition.outgoing),
                    "incoming": list(transition.incoming),
                },
            )
    if target in ("fcpxml", "otio"):
        multi_video = [
            item.track.id
            for item in view.tracks
            if item.track.kind == "video" and item.clips
        ]
        if len(multi_video) > 1:
            losses.add(
                "layer.compositing",
                "layer",
                "lossy",
                f"sequence:{seq.id}",
                "Multiple video layers are exported as lanes/tracks; compositor stacking semantics may differ in other tools",
                {"video_tracks": multi_video},
            )
    if seq.cues:
        losses.add(
            "captions.unsupported",
            "caption",
            "unsupported",
            f"sequence:{seq.id}",
            "Captions are not emitted as a native caption track in the target",
            {"cues": len(seq.cues)},
        )
        style_changed = []
        for style in seq.styles:
            changed = _changed_fields(style, Style(name=style.name))
            if changed:
                style_changed.append({"style": style.name, "fields": changed})
        emphasis_cues = [cue.id for cue in seq.cues if cue.emphasis]
        positioned = [cue.id for cue in seq.cues if cue.position]
        faded = [cue.id for cue in seq.cues if any(cue.fade_ms)]
        spoken = [cue.id for cue in seq.cues if cue.speaker]
        sourced = [cue.id for cue in seq.cues if cue.source_words]
        if (
            style_changed
            or emphasis_cues
            or positioned
            or faded
            or spoken
            or sourced
        ):
            losses.add(
                "caption.style",
                "caption",
                "lossy",
                f"sequence:{seq.id}",
                "Caption styling, emphasis, placement, fades, speaker attribution and word links are lost",
                {
                    "styles": style_changed,
                    "emphasis_cues": emphasis_cues,
                    "positioned_cues": positioned,
                    "faded_cues": faded,
                    "speaker_cues": spoken,
                    "source_word_cues": sourced,
                },
            )
    if view.markers and target == "edl":
        for marker, at in view.markers:
            losses.add(
                "marker.unsupported",
                "marker",
                "unsupported",
                f"marker:{marker.id}",
                "CMX3600 EDL has no marker representation outside OpenScissors comments",
                {"at": at, "kind": marker.kind, "text": marker.text},
            )
    for track_view in view.tracks:
        track = track_view.track
        if track.locked:
            losses.add(
                "track.locked",
                "track",
                "lossy",
                f"track:{track.id}",
                "Track lock state is not natively represented by the target",
                {"locked": True},
            )
        if track.muted:
            losses.add(
                "track.muted",
                "track",
                "lossy",
                f"track:{track.id}",
                "Track mute state is not natively represented by the target",
                {"muted": True},
            )
        if track.duck_by:
            losses.add(
                "audio.sidechain",
                "audio",
                "unsupported",
                f"track:{track.id}",
                "Sidechain duck routing is not an interchange audio filter",
                {"duck_by": track.duck_by},
            )
        mix_fields = _changed_fields(track.mix, Mix())
        if mix_fields:
            losses.add(
                "audio.filter",
                "audio",
                "unsupported",
                f"track:{track.id}",
                "Track audio filters and gain automation are not interchange-native",
                {"fields": mix_fields, "scope": "track"},
            )
        for item in track_view.clips:
            clip = item.clip
            target_name = f"clip:{clip.id}"
            if not clip.enabled:
                losses.add(
                    "clip.enabled",
                    "clip",
                    "lossy",
                    target_name,
                    "Disabled clip state is not natively represented by the target",
                    {"enabled": False},
                )
            if clip.nested:
                losses.add(
                    "nested.sequence",
                    "nested",
                    "unsupported",
                    target_name,
                    "Nested sequence clips are omitted from standard target timelines",
                    {"sequence": clip.asset},
                )
                continue
            if clip.anchor is not None:
                losses.add(
                    "clip.anchor",
                    "metadata",
                    "lossy",
                    target_name,
                    "Logical anchor relationships are timeline metadata, not native NLE links",
                    {"target": clip.anchor.target, "offset": clip.anchor.offset},
                )
            if clip.interpolation != "nearest":
                losses.add(
                    "effect.interpolation",
                    "effect",
                    "unsupported",
                    target_name,
                    "Retime interpolation policy is not represented natively",
                    {"interpolation": clip.interpolation},
                )
            picture_fields = _changed_fields(clip.picture, Picture())
            if picture_fields:
                losses.add(
                    "effect.picture",
                    "effect",
                    "unsupported",
                    target_name,
                    "Picture transforms, masks, grades, keys and compositing effects are not interchange-native",
                    {"fields": picture_fields},
                )
            mix_fields = _changed_fields(clip.mix, Mix())
            if mix_fields:
                losses.add(
                    "audio.filter",
                    "audio",
                    "unsupported",
                    target_name,
                    "Clip audio filters, fades and gain automation are not interchange-native",
                    {"fields": mix_fields, "scope": "clip"},
                )
            if clip.rate != 1 or clip.end_rate is not None:
                if clip.end_rate is not None:
                    losses.add(
                        "rate.ramp",
                        "rate",
                        "unsupported",
                        target_name,
                        "Variable speed ramps are approximated or unsupported by the target",
                        {"rate": str(clip.rate), "end_rate": str(clip.end_rate)},
                    )
                else:
                    if target == "edl":
                        losses.add(
                            "rate.speed",
                            "rate",
                            "approximated",
                            target_name,
                            "CMX3600 has no speed field; source/record duration ratio approximates constant speed",
                            {"rate": str(clip.rate)},
                        )
                    elif target == "fcpxml":
                        losses.add(
                            "rate.speed",
                            "rate",
                            "unsupported",
                            target_name,
                            "FCPXML clip duration does not encode source speed without a retime map",
                            {"rate": str(clip.rate)},
                        )
                    elif target == "otio" and Fraction(str(float(clip.rate))) != clip.rate:
                        losses.add(
                            "rate.precision",
                            "rate",
                            "lossy",
                            target_name,
                            "LinearTimeWarp time_scalar is floating point; exact rational is in metadata",
                            {"rate": str(clip.rate)},
                        )
            if clip.transition is not None and item.transition is None:
                losses.add(
                    "transition.clipped",
                    "transition",
                    "lossy",
                    target_name,
                    "Transition window is not fully covered by the exported range; it was omitted",
                    {"frames": clip.transition.frames, "kind": clip.transition.kind},
                )
            if item.transition is not None:
                transition = item.transition
                advanced = [
                    name
                    for name, value, default in (
                        ("ease", transition.ease, "linear"),
                        ("blend", transition.blend, "display"),
                        ("feather", transition.feather, 0),
                        ("motion_blur", transition.motion_blur, 0),
                        ("direction", transition.direction, "left-to-right"),
                    )
                    if value != default
                ]
                if transition.kind == "dip" and transition.color != "#000000":
                    advanced.append("color")
                if target in ("edl", "fcpxml") and transition.kind != "dissolve":
                    losses.add(
                        "transition.kind",
                        "transition",
                        "approximated",
                        target_name,
                        "Only a basic dissolve is translated natively; this transition is approximated as a dissolve",
                        {"kind": transition.kind},
                    )
                if target == "otio" and transition.kind != "dissolve":
                    losses.add(
                        "transition.kind",
                        "transition",
                        "lossy",
                        target_name,
                        "OTIO stores the transition kind as a name/metadata hint rather than a native blend",
                        {"kind": transition.kind},
                    )
                if advanced:
                    losses.add(
                        "transition.parameters",
                        "transition",
                        "approximated",
                        target_name,
                        "Easing, blend mode, feathering, motion blur, direction or dip colour are lost natively",
                        {"fields": advanced, "kind": transition.kind},
                    )
            asset = view.asset_for(clip) if not clip.nested else None
            if asset is not None and not clip.nested and any(
                clip.asset == candidate.id for candidate in project.assets
            ):
                asset_target = f"asset:{asset.id}"
                if asset.motion is not None:
                    losses.add(
                        "baked.motion_source",
                        "baked",
                        "unsupported",
                        asset_target,
                        "Motion source authoring records are not interchange-native; only baked media is referenced",
                        {"directory": asset.motion.directory, "composition": asset.motion.composition},
                    )
                if asset.kind in ("solid", "card"):
                    losses.add(
                        "embedded.asset",
                        "asset",
                        "unsupported",
                        asset_target,
                        "Generated solid/card definitions are not interchange-native media",
                        {"kind": asset.kind},
                    )
                if asset.kind == "image" and target == "edl":
                    losses.add(
                        "asset.still",
                        "asset",
                        "approximated",
                        asset_target,
                        "CMX3600 still clips have no still-image metadata; clip duration defines the event",
                        {"path": asset.path},
                    )
                path = asset.path.replace("\\", "/")
                if ".osc/nested" in path or asset.id.startswith("nested_"):
                    losses.add(
                        "baked.layer",
                        "baked",
                        "unsupported",
                        asset_target,
                        "Baked nested intermediate layer is referenced as flat media",
                        {"path": asset.path},
                    )
    if seq.master != Mix():
        fields = _changed_fields(seq.master, Mix())
        losses.add(
            "audio.master",
            "audio",
            "unsupported",
            f"sequence:{seq.id}",
            "Master bus audio filters and gain automation are not interchange-native",
            {"fields": fields},
        )
    if seq.lufs is not None:
        losses.add(
            "audio.loudness",
            "audio",
            "unsupported",
            f"sequence:{seq.id}",
            "Loudness normalisation target is not an interchange timeline property",
            {"lufs": seq.lufs},
        )


def _window_sequence(view: _View) -> Sequence:
    if view.window is None:
        return view.seq
    from .edit import _slice

    base = view.base
    tracks = []
    for track_view in view.tracks:
        clips = []
        for item in track_view.clips:
            absolute = FrameRange(start=item.span.start + base, end=item.span.end + base)
            sliced = _slice(item.clip, absolute.start, absolute.end, view.seq.fps)
            clips.append(
                _update(
                    sliced,
                    span=item.span,
                    transition=item.transition,
                )
            )
        tracks.append(_update(track_view.track, clips=tuple(clips)))
    cues = []
    window = view.window
    for cue in view.seq.cues:
        intersection = cue.span.intersect(window)
        if intersection is not None:
            cues.append(
                _update(
                    cue,
                    span=FrameRange(
                        start=intersection.start - base,
                        end=intersection.end - base,
                    ),
                )
            )
    return _update(
        view.seq,
        tracks=tuple(tracks),
        markers=tuple(_update(marker, at=at) for marker, at in view.markers),
        cues=tuple(cues),
        protected=(),
        selections=(),
        transitions=(),
    )


def _extension_snapshot(
    project: Project,
    seq: Sequence,
    base_digest: str,
    *,
    view: _View | None = None,
) -> dict:
    if view is not None and view.window is not None:
        snapshot_seq = _window_sequence(view)
        sequences = [snapshot_seq]
    else:
        snapshot_seq = seq
        sequences = list(project.sequences)
    return {
        "format": EXTENSION_FORMAT,
        "base_digest": base_digest,
        "schema_version": project.schema_version,
        "revision": project.revision,
        "assets": [asset.model_dump(mode="json") for asset in project.assets],
        "sequence": snapshot_seq.model_dump(mode="json"),
        "selected_sequence": snapshot_seq.id,
        "sequences": [item.model_dump(mode="json") for item in sequences],
        "observations": [item.model_dump(mode="json") for item in project.observations],
        "components": [item.model_dump(mode="json") for item in project.components],
    }


def _encode_extension(payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return base64.b64encode(text.encode("utf8")).decode("ascii")


def _decode_extension(encoded: str) -> dict:
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
        payload = json.loads(raw.decode("utf8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid OpenScissors interchange extension payload") from exc
    if not isinstance(payload, dict) or payload.get("format") != EXTENSION_FORMAT:
        raise ValueError("Unsupported OpenScissors interchange extension payload")
    return payload


def _project_from_extension(payload: dict) -> Project:
    sequences = payload.get("sequences")
    if not isinstance(sequences, list) or not sequences:
        sequences = [payload["sequence"]]
    return Project.model_validate(
        {
            "schema_version": payload.get("schema_version", 1),
            "revision": payload.get("revision", 0),
            "assets": payload.get("assets", []),
            "sequences": sequences,
            "observations": payload.get("observations", []),
            "components": payload.get("components", []),
        }
    )


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _make_export_result(
    *,
    fmt: str,
    project: Project,
    seq: Sequence,
    window,
    content: str,
    losses: _Losses,
    include_extensions: bool,
) -> dict:
    report = losses.report()
    return {
        "format": fmt,
        "version": FORMAT_VERSION[fmt],
        "sequence": seq.id,
        "revision": project.revision,
        "window": window.model_dump() if window is not None else None,
        "extensions": bool(include_extensions),
        "content": content,
        "losses": report["losses"],
        "loss_count": report["count"],
        "loss_counts": report["counts"],
        "loss_report": report,
    }


# ---------------------------------------------------------------------------
# CMX3600 EDL


_EDL_TIME = r"\d+:\d{2}:\d{2}[:;]\d{2,}"
_EDL_EVENT_RE = re.compile(
    r"^(?P<event>\d{3,})\s+(?P<reel>\S+)\s+(?P<channel>\S+)\s+(?P<rest>.*)$"
)
_EDL_TAIL_RE = re.compile(
    rf"^(?P<code>.*?)\s*(?P<src_in>{_EDL_TIME})\s+(?P<src_out>{_EDL_TIME})"
    rf"\s+(?P<rec_in>{_EDL_TIME})\s+(?P<rec_out>{_EDL_TIME})\s*$"
)


def _edl_drop(seq: Sequence) -> bool:
    return seq.fps in (Fraction(30000, 1001), Fraction(60000, 1001))


def _edl_header(seq: Sequence, project: Project) -> list[str]:
    drop = _edl_drop(seq)
    return [
        f"TITLE: {seq.id}",
        "FCM: " + ("DROP FRAME" if drop else "NON-DROP FRAME"),
        f"* OSC FPS: {seq.fps}",
        f"* OSC SIZE: {seq.width}x{seq.height}",
        f"* OSC SAMPLE RATE: {seq.sample_rate}",
        f"* OSC BACKGROUND: {seq.background}",
        f"* OSC SEQUENCE: {seq.id}",
        f"* OSC REVISION: {project.revision}",
    ]


def _edl_reels(project: Project) -> dict[str, str]:
    used: set[str] = set()
    reels: dict[str, str] = {}
    for asset in sorted(project.assets, key=lambda item: item.id):
        base = re.sub(r"[^A-Za-z0-9]", "", asset.id).upper()[:8] or "AX"
        candidate = base
        counter = 2
        while candidate in used:
            suffix = f"{counter:02d}"
            candidate = (base[: max(1, 8 - len(suffix))] + suffix)[:8]
            counter += 1
        used.add(candidate)
        reels[asset.id] = candidate
    return reels


def export_edl(
    project: Project,
    sequence: str = "main",
    *,
    window: FrameRange | None = None,
    include_extensions: bool = True,
) -> dict:
    view = _build_view(project, sequence, window)
    seq = view.seq
    losses = _Losses("edl", include_extensions)
    _record_common_losses(losses, view, "edl")
    drop = _edl_drop(seq)
    if not drop and seq.fps.denominator != 1:
        losses.add(
            "timebase.approximated",
            "timebase",
            "approximated",
            f"sequence:{seq.id}",
            "CMX3600 only defines integer 24/25/30/60 and 30000/1001 or 60000/1001 drop-frame bases",
            {"fps": str(seq.fps), "nominal": round(seq.fps)},
        )
    reels = _edl_reels(project)
    video_track = _primary_video_track(view)
    video_tracks_with_clips = [
        item for item in view.tracks if item.track.kind == "video" and item.clips
    ]
    for extra in video_tracks_with_clips:
        if video_track is None or extra.track.id != video_track.track.id:
            losses.add(
                "layer.unsupported",
                "layer",
                "unsupported",
                f"track:{extra.track.id}",
                "CMX3600 EDL supports one video layer; additional video tracks are omitted",
                {"clips": len(extra.clips)},
            )
    audio_tracks = [item for item in view.tracks if item.track.kind == "audio" and item.clips]
    channels = ["A", "A2", "A3", "A4"]
    if len(audio_tracks) > len(channels):
        for extra in audio_tracks[len(channels) :]:
            losses.add(
                "layer.unsupported",
                "layer",
                "unsupported",
                f"track:{extra.track.id}",
                "CMX3600 EDL maps at most four audio channels",
                {"clips": len(extra.clips)},
            )
    events = []
    if video_track is not None:
        for item in video_track.clips:
            events.append(("V", video_track.track, item))
    for index, track_view in enumerate(audio_tracks[: len(channels)]):
        for item in track_view.clips:
            events.append((channels[index], track_view.track, item))
    events.sort(
        key=lambda entry: (
            entry[2].span.start,
            ["V", *channels].index(entry[0]),
            entry[2].span.end,
            entry[2].clip.id,
        )
    )
    lines = _edl_header(seq, project)
    for number, (channel, track, item) in enumerate(events, 1):
        clip = item.clip
        asset = view.asset_for(clip)
        rec_in = item.span.start
        rec_out = item.span.end
        src_in_frames = _round_half_up(item.source_start * seq.fps)
        if (item.source_start * seq.fps).denominator != 1:
            losses.add(
                "time.source_offset",
                "time",
                "approximated",
                f"clip:{clip.id}",
                "EDL source timecode quantizes the source start to a frame boundary",
                {
                    "source_in": str(item.source_start),
                    "fps": str(seq.fps),
                },
            )
        if (item.source_end * seq.fps).denominator != 1:
            losses.add(
                "time.source_offset",
                "time",
                "approximated",
                f"clip:{clip.id}",
                "EDL source timecode quantizes the source end to a frame boundary",
                {
                    "source_out": str(item.source_end),
                    "fps": str(seq.fps),
                },
            )
        src_out_frames = _round_half_up(item.source_end * seq.fps)
        if src_in_frames < 0:
            src_in_frames = 0
        if src_out_frames <= src_in_frames:
            losses.add(
                "rate.non_positive",
                "rate",
                "unsupported",
                f"clip:{clip.id}",
                "EDL cannot represent reverse or zero-speed source mapping; a normal-speed span is written",
                {"source_in": str(item.source_start), "source_out": str(item.source_end)},
            )
            src_out_frames = src_in_frames + max(1, rec_out - rec_in)
        code = "C"
        if item.transition is not None:
            transition = item.transition
            frames = max(1, transition.frames)
            if transition.kind != "dissolve":
                losses.add(
                    "transition.kind",
                    "transition",
                    "approximated",
                    f"clip:{clip.id}",
                    "EDL only defines dissolve events here; transition is written as a dissolve",
                    {"kind": transition.kind},
                )
            if frames > 999:
                losses.add(
                    "transition.duration",
                    "transition",
                    "unsupported",
                    f"clip:{clip.id}",
                    "CMX3600 transition duration field is limited to three digits",
                    {"frames": frames},
                )
            code = f"D    {frames:03d}"
        src_in_tc = seq.timecode(src_in_frames, drop=drop)
        src_out_tc = seq.timecode(src_out_frames, drop=drop)
        rec_in_tc = seq.timecode(rec_in, drop=drop)
        rec_out_tc = seq.timecode(rec_out, drop=drop)
        reel = reels.get(asset.id, "AX")
        lines.append(
            f"{number:03d}  {reel:<8} {channel:<5} {code:<8} "
            f"{src_in_tc} {src_out_tc} {rec_in_tc} {rec_out_tc}"
        )
        lines.append(f"* FROM CLIP NAME: {clip.id}")
        lines.append(f"* FROM FILE: {asset.path or f'generated://{asset.id}'}")
        lines.append(f"* OSC TRACK: {track.id}")
        lines.append(f"* OSC ASSET: {asset.id}")
        if asset.kind != "media":
            lines.append(f"* OSC KIND: {asset.kind}")
    standard = "\n".join(lines) + "\n"
    if include_extensions:
        payload = _extension_snapshot(project, seq, _sha256_text(standard), view=view)
        standard += f"* OSC EXTENSION: {_encode_extension(payload)}\n"
    return _make_export_result(
        fmt="edl",
        project=project,
        seq=seq,
        window=view.window,
        content=standard,
        losses=losses,
        include_extensions=include_extensions,
    )


def _edl_parse_event_line(line: str, line_number: int) -> dict:
    match = _EDL_EVENT_RE.match(line)
    if not match:
        raise ValueError(f"Malformed EDL event at line {line_number}: {line[:120]}")
    tail = _EDL_TAIL_RE.match(match.group("rest"))
    if not tail:
        raise ValueError(
            f"Malformed EDL event timecodes at line {line_number}: {line[:120]}"
        )
    code = tail.group("code").strip()
    if not code:
        raise ValueError(f"Missing EDL transition code at line {line_number}")
    transition_kind = None
    transition_frames = None
    if code == "C":
        pass
    elif code.startswith("D"):
        transition_kind = "dissolve"
        digits = code[1:].strip()
        if not digits.isdigit():
            raise ValueError(f"Invalid EDL dissolve code at line {line_number}: {code!r}")
        transition_frames = int(digits)
    elif code.startswith("W"):
        transition_kind = "wipe"
        digits = code[1:].strip()
        if not digits.isdigit():
            raise ValueError(f"Invalid EDL wipe code at line {line_number}: {code!r}")
        transition_frames = int(digits)
    else:
        raise ValueError(f"Unsupported EDL transition code at line {line_number}: {code!r}")
    if transition_frames is not None and transition_frames <= 0:
        raise ValueError(f"EDL transition duration must be positive at line {line_number}")
    return {
        "event": match.group("event"),
        "reel": match.group("reel"),
        "channel": match.group("channel"),
        "src_in": tail.group("src_in"),
        "src_out": tail.group("src_out"),
        "rec_in": tail.group("rec_in"),
        "rec_out": tail.group("rec_out"),
        "transition_kind": transition_kind,
        "transition_frames": transition_frames,
    }


def _edl_timecode_frame(label: str, clock, fcm_drop: bool) -> int:
    if fcm_drop and ";" not in label:
        label = label[:-3] + ";" + label[-2:]
    return clock.frame_at(label)


def import_edl(
    content: str,
    *,
    sequence: str = "main",
    fps: Fraction | str | int | None = None,
    sample_rate: int = 48000,
    width: int = 1920,
    height: int = 1080,
    background: Color = "#000000",
    origin: int | None = None,
) -> tuple[Project, dict]:
    if not isinstance(content, str):
        raise ValueError("EDL content must be text")
    extension_match = _EDL_EXTENSION_RE.search(content)
    extension_payload = None
    if extension_match:
        extension_payload = _decode_extension(extension_match.group(1))
        standard_content = _EDL_EXTENSION_RE.sub("", content)
    else:
        standard_content = content
    lines = content.splitlines()
    title = None
    fcm_drop = False
    comment_fps = None
    comment_sequence = None
    comment_width = width
    comment_height = height
    comment_sample_rate = sample_rate
    comment_background = background
    parsed_events: list[dict] = []
    current_comments: dict[str, str] = {}
    for number, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("*"):
            body = line[1:].strip()
            if body.startswith("OSC EXTENSION:"):
                continue
            if body.startswith("OSC FPS:"):
                comment_fps = _fraction(body.split(":", 1)[1].strip(), "EDL FPS")
            elif body.startswith("OSC SEQUENCE:"):
                comment_sequence = body.split(":", 1)[1].strip()
            elif body.startswith("OSC SIZE:"):
                size = body.split(":", 1)[1].strip().lower()
                match = re.fullmatch(r"(\d+)x(\d+)", size)
                if not match:
                    raise ValueError(f"Invalid OSC SIZE comment at line {number}")
                comment_width, comment_height = int(match.group(1)), int(match.group(2))
            elif body.startswith("OSC SAMPLE RATE:"):
                comment_sample_rate = int(body.split(":", 1)[1].strip())
            elif body.startswith("OSC BACKGROUND:"):
                comment_background = body.split(":", 1)[1].strip()
            elif body.startswith("FROM CLIP NAME:"):
                current_comments["clip"] = body.split(":", 1)[1].strip()
            elif body.startswith("FROM FILE:"):
                current_comments["file"] = body.split(":", 1)[1].strip()
            elif body.startswith("OSC TRACK:"):
                current_comments["track"] = body.split(":", 1)[1].strip()
            elif body.startswith("OSC ASSET:"):
                current_comments["asset"] = body.split(":", 1)[1].strip()
            elif body.startswith("OSC KIND:"):
                current_comments["kind"] = body.split(":", 1)[1].strip()
            continue
        upper = line.upper()
        if upper.startswith("TITLE:"):
            title = line.split(":", 1)[1].strip()
            continue
        if upper.startswith("FCM:"):
            value = upper.split(":", 1)[1].strip()
            if value not in ("DROP FRAME", "NON-DROP FRAME"):
                raise ValueError(f"Unsupported EDL FCM value: {value}")
            fcm_drop = value == "DROP FRAME"
            continue
        if parsed_events:
            parsed_events[-1]["comments"] = dict(current_comments)
            current_comments.clear()
        event = _edl_parse_event_line(line, number)
        event["comments"] = {}
        parsed_events.append(event)
    if parsed_events:
        parsed_events[-1]["comments"] = dict(current_comments)
        current_comments.clear()
    if fps is None:
        if comment_fps is not None:
            resolved_fps = comment_fps
        elif fcm_drop:
            resolved_fps = Fraction(30000, 1001)
        else:
            resolved_fps = Fraction(30)
    else:
        resolved_fps = _fraction(fps, "fps")
    if resolved_fps <= 0:
        raise ValueError("EDL fps must be positive")
    from .timing import Clock

    clock = Clock(fps=resolved_fps, sample_rate=comment_sample_rate)
    reports = {
        "format": "edl",
        "version": FORMAT_VERSION["edl"],
        "fps": str(resolved_fps),
        "fcm_drop": fcm_drop,
        "events": len(parsed_events),
    }
    seq_id = _sanitize_id(
        comment_sequence or title or sequence,
        sequence or "main",
        set(),
    )
    if origin is None:
        origin = 0
    used_assets: set[str] = set()
    used_tracks: set[str] = set()
    channel_tracks: dict[str, str] = {}
    used_clips: set[str] = set()
    asset_models: dict[str, dict] = {}
    track_events: dict[str, list[dict]] = {}
    track_kinds: dict[str, str] = {}
    track_order: list[str] = []
    reel_assets: dict[str, str] = {}
    for item in parsed_events:
        comments = item["comments"]
        channel = item["channel"]
        if channel.upper().startswith("V"):
            kind = "video"
        elif channel.upper().startswith("A"):
            kind = "audio"
        else:
            raise ValueError(f"Unsupported EDL channel: {channel}")
        rec_in = _edl_timecode_frame(item["rec_in"], clock, fcm_drop) - origin
        rec_out = _edl_timecode_frame(item["rec_out"], clock, fcm_drop) - origin
        src_in = _edl_timecode_frame(item["src_in"], clock, fcm_drop)
        src_out = _edl_timecode_frame(item["src_out"], clock, fcm_drop)
        if rec_in < 0 or rec_out <= rec_in:
            raise ValueError("EDL event has an invalid record time range")
        if src_out <= src_in:
            raise ValueError("EDL event has an invalid source time range")
        if comments.get("track"):
            track_id = comments["track"]
            if not _ID_RE.fullmatch(track_id):
                raise ValueError(f"Invalid EDL track ID: {track_id}")
            used_tracks.add(track_id)
            channel_tracks.setdefault(channel, track_id)
        elif channel in channel_tracks:
            track_id = channel_tracks[channel]
        else:
            track_id = _sanitize_id(channel, channel, used_tracks)
            channel_tracks[channel] = track_id
            used_tracks.add(track_id)
        if track_id in track_kinds and track_kinds[track_id] != kind:
            raise ValueError(f"EDL channel mixes video and audio on track {track_id}")
        track_kinds[track_id] = kind
        if track_id not in track_order:
            track_order.append(track_id)
        clip_name = comments.get("clip")
        clip_id = _sanitize_id(
            clip_name, f"clip_{len(used_clips) + 1}_{item['event']}", used_clips
        )
        asset_hint = comments.get("asset")
        from_file = comments.get("file")
        asset_key = asset_hint or from_file or item["reel"]
        if item["reel"] in reel_assets and asset_key not in asset_models:
            asset_key = reel_assets[item["reel"]]
        if asset_hint:
            if not _ID_RE.fullmatch(asset_hint):
                raise ValueError(f"Invalid EDL asset ID: {asset_hint}")
            asset_id = asset_hint
            used_assets.add(asset_id)
        else:
            asset_id = _sanitize_id(asset_key, f"asset_{item['reel']}", used_assets)
        reel_assets.setdefault(item["reel"], asset_id)
        path = from_file or f"offline/{asset_id}"
        source_in = Fraction(src_in, 1) / resolved_fps
        record_frames = rec_out - rec_in
        source_frames = src_out - src_in
        rate = Fraction(source_frames, record_frames) if source_frames != record_frames else Fraction(1)
        kind_comment = comments.get("kind")
        if kind_comment is not None and kind_comment not in ("media", "image", "solid", "card"):
            raise ValueError(f"Invalid EDL OSC KIND comment: {kind_comment}")
        asset_info = asset_models.setdefault(
            asset_id,
            {
                "id": asset_id,
                "path": path,
                "duration": Fraction(0),
                "streams": set(),
                "kind": kind_comment or "media",
                "fps": resolved_fps,
            },
        )
        if asset_info["path"].startswith("offline/") and from_file:
            asset_info["path"] = from_file
        asset_info["streams"].add(kind)
        needed = source_in + record_frames * rate
        if item["transition_frames"] is not None:
            needed += Fraction(item["transition_frames"]) * abs(rate) / resolved_fps
        asset_info["duration"] = max(asset_info["duration"], needed)
        track_events.setdefault(track_id, []).append(
            {
                "clip_id": clip_id,
                "asset_id": asset_id,
                "span": FrameRange(start=rec_in, end=rec_out),
                "source_in": source_in,
                "rate": rate,
                "transition": (
                    {
                        "kind": item["transition_kind"],
                        "frames": item["transition_frames"],
                    }
                    if item["transition_frames"] is not None
                    else None
                ),
            }
        )
    if not track_order:
        # An empty EDL still yields a valid empty main sequence.
        tracks = []
    else:
        tracks = []
        for track_id in track_order:
            events = sorted(track_events[track_id], key=lambda item: (item["span"].start, item["span"].end))
            previous_end = None
            clips = []
            for event in events:
                transition = event["transition"]
                if event["span"].start < 0 or (
                    previous_end is not None and event["span"].start < previous_end
                ):
                    raise ValueError(f"Overlapping EDL events on track {track_id}")
                if transition is not None:
                    if track_kinds[track_id] != "video":
                        raise ValueError("EDL transitions require a video track")
                    if previous_end != event["span"].start:
                        raise ValueError(
                            "EDL transitions require adjacent clips with space on both sides"
                        )
                clips.append(
                    Clip(
                        id=event["clip_id"],
                        asset=event["asset_id"],
                        span=event["span"],
                        source_in=event["source_in"],
                        rate=event["rate"],
                        transition=(
                            Transition(
                                kind=transition["kind"], frames=transition["frames"]
                            )
                            if transition
                            else None
                        ),
                    )
                )
                previous_end = event["span"].end
            tracks.append(Track(id=track_id, kind=track_kinds[track_id], clips=tuple(clips)))
    assets = []
    for asset_id in sorted(asset_models):
        info = asset_models[asset_id]
        duration = info["duration"]
        if duration <= 0:
            duration = Fraction(1)
        streams = tuple(
            name for name in ("video", "audio") if name in info["streams"]
        )
        if info.get("kind") == "image":
            assets.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    path=info["path"],
                    info=MediaInfo(fps=resolved_fps),
                )
            )
        else:
            assets.append(
                Asset(
                    id=asset_id,
                    path=info["path"],
                    duration=duration,
                    streams=streams or ("video",),
                    info=MediaInfo(fps=resolved_fps),
                )
            )
    project = Project(
        assets=tuple(assets),
        sequences=[
            Sequence(
                id=seq_id,
                fps=resolved_fps,
                sample_rate=comment_sample_rate,
                width=comment_width,
                height=comment_height,
                background=comment_background,
                tracks=tuple(tracks),
            )
        ],
    )
    extension_report = {"present": extension_payload is not None, "applied": False, "stale": False}
    warnings = []
    if extension_payload is not None:
        digest = _sha256_text(standard_content)
        if extension_payload.get("base_digest") == digest:
            project = _project_from_extension(extension_payload)
            extension_report["applied"] = True
        else:
            extension_report["stale"] = True
            warnings.append(
                "OpenScissors extension digest did not match the edited EDL; native timeline used"
            )
    report_seq = (
        project.sequence(sequence)
        if any(item.id == sequence for item in project.sequences)
        else project.sequences[0]
    )
    reports.update(
        {
            "sequence": report_seq.id,
            "tracks": len(report_seq.tracks),
            "clips": sum(len(track.clips) for track in report_seq.tracks),
            "extension": extension_report,
            "warnings": warnings,
            "losses": [],
            "loss_count": 0,
        }
    )
    return project, reports


# ---------------------------------------------------------------------------
# FCPXML


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _fcpxml_time(seconds: Fraction) -> str:
    seconds = Fraction(seconds)
    if seconds.denominator == 1:
        return f"{seconds.numerator}s"
    return f"{seconds.numerator}/{seconds.denominator}s"


def _parse_fcpxml_time(value: str | None, label: str = "time") -> Fraction:
    if value is None or not isinstance(value, str):
        raise ValueError(f"Missing FCPXML {label}")
    text = value.strip()
    if not text:
        raise ValueError(f"Empty FCPXML {label}")
    if text.endswith("s"):
        text = text[:-1]
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        try:
            result = Fraction(int(numerator), int(denominator))
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"Invalid FCPXML {label}: {value!r}") from exc
    else:
        try:
            result = Fraction(text)
        except ValueError as exc:
            raise ValueError(f"Invalid FCPXML {label}: {value!r}") from exc
    return result


def _fcpxml_src_to_path(src: str | None) -> str:
    if not src:
        return ""
    parsed = urllib.parse.urlparse(src)
    if parsed.scheme == "file":
        path = urllib.parse.unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        return path
    return src


def _fcpxml_clip_time(seconds: Fraction) -> str:
    return _fcpxml_time(seconds)


def _fcpxml_extension_comment(payload: dict) -> str:
    return f"  <!-- openscissors-extension: {_encode_extension(payload)} -->\n"


def _fcpxml_build(
    project: Project,
    view: _View,
    losses: _Losses,
    include_extensions: bool,
    name: str | None,
) -> tuple[str, list[str]]:
    seq = view.seq
    fps = seq.fps
    frame_duration = _fcpxml_time(Fraction(1, 1) / fps)
    if fps in (Fraction(30000, 1001), Fraction(60000, 1001)):
        tc_format = "DF"
    else:
        tc_format = "NDF"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<fcpxml version="1.9">',
        "  <resources>",
        f"    <format id=\"r1\" name=\"OpenScissorsFormat\" frameDuration={xml_attr(frame_duration)} "
        f"width={xml_attr(str(seq.width))} height={xml_attr(str(seq.height))}/>",
    ]
    asset_ids = sorted({asset.id for asset in project.assets})
    resource_map = {asset_id: f"r{index + 2}" for index, asset_id in enumerate(asset_ids)}
    asset_lookup = {asset.id: asset for asset in project.assets}
    used_assets = {
        item.clip.asset
        for track_view in view.tracks
        for item in track_view.clips
        if not item.clip.nested
    }
    for asset_id in asset_ids:
        if asset_id not in used_assets:
            continue
        asset = asset_lookup[asset_id]
        duration = asset.duration if asset.duration is not None else _asset_duration_needed(view, asset_id, fps)
        if duration <= 0:
            duration = Fraction(1)
        src = asset.path or f"generated://{asset.id}"
        has_video = "1" if "video" in asset.streams else "0"
        has_audio = "1" if "audio" in asset.streams else "0"
        kind_attr = "" if asset.kind == "media" else f" osKind={xml_attr(asset.kind)}"
        lines.append(
            f"    <asset id={xml_attr(resource_map[asset_id])} name={xml_attr(asset.id)} "
            f"start=\"0s\" duration={xml_attr(_fcpxml_time(duration))} "
            f"hasVideo=\"{has_video}\" hasAudio=\"{has_audio}\"{kind_attr}>"
        )
        lines.append(
            f"      <media-rep kind=\"original-media\" src={xml_attr(src)}/>"
        )
        lines.append("    </asset>")
    transition_resource_id = None
    has_transition = any(
        item.transition is not None
        for track_view in view.tracks
        for item in track_view.clips
    )
    if has_transition:
        transition_resource_id = f"r{len(asset_ids) + 2}"
        lines.append(
            f"    <effect id={xml_attr(transition_resource_id)} name=\"Cross Dissolve\" "
            f"uid=\"FFCrossDissolve\"/>"
        )
    lines.append("  </resources>")
    seq_name = name or seq.id
    lines.append("  <library>")
    lines.append(f"    <event name={xml_attr(seq_name)}>")
    lines.append(f"      <project name={xml_attr(seq_name)}>")
    lines.append(
        f"        <sequence format=\"r1\" duration={xml_attr(_fcpxml_time(Fraction(view.duration_frames, 1) / fps))} "
        f"tcStart=\"0s\" tcFormat={xml_attr(tc_format)} name={xml_attr(seq.id)}>"
    )
    lines.append("          <spine>")
    video_tracks = [item for item in view.tracks if item.track.kind == "video"]
    audio_tracks = [item for item in view.tracks if item.track.kind == "audio"]
    primary = _primary_video_track(view)
    lane_map: dict[str, int] = {}
    if primary is not None:
        lane_map[primary.track.id] = 0
    extra_video = 0
    for track_view in video_tracks:
        if track_view.track.id == (primary.track.id if primary else None):
            continue
        extra_video += 1
        lane_map[track_view.track.id] = extra_video
    for index, track_view in enumerate(audio_tracks):
        lane_map[track_view.track.id] = -(index + 1)
    # Primary video clips first in offset order; connected tracks follow.
    ordered_tracks = []
    if primary is not None:
        ordered_tracks.append(primary)
    ordered_tracks.extend(
        item
        for item in video_tracks
        if primary is None or item.track.id != primary.track.id
    )
    ordered_tracks.extend(audio_tracks)
    for track_view in ordered_tracks:
        lane = lane_map[track_view.track.id]
        lane_attr = "" if lane == 0 else f" lane=\"{lane}\""
        for item in track_view.clips:
            clip = item.clip
            if clip.nested:
                continue
            offset = Fraction(item.span.start, 1) / fps
            duration = Fraction(item.span.length, 1) / fps
            start = item.source_start
            lines.append(
                f"            <asset-clip ref={xml_attr(resource_map[clip.asset])} "
                f"name={xml_attr(clip.id)} offset={xml_attr(_fcpxml_time(offset))} "
                f"start={xml_attr(_fcpxml_time(start))} "
                f"duration={xml_attr(_fcpxml_time(duration))}{lane_attr}/>"
            )
            if item.transition is not None:
                transition = item.transition
                left = transition.frames // 2
                offset_start = max(0, item.span.start - left)
                transition_offset = Fraction(offset_start, 1) / fps
                transition_duration = Fraction(transition.frames, 1) / fps
                lines.append(
                    "            <transition"
                    + (
                        f" ref={xml_attr(transition_resource_id)}"
                        if transition_resource_id
                        else ""
                    )
                    + f" name=\"Cross Dissolve\" "
                    f"offset={xml_attr(_fcpxml_time(transition_offset))} "
                    f"duration={xml_attr(_fcpxml_time(transition_duration))}{lane_attr}/>"
                )
    lines.append("          </spine>")
    for marker, at in view.markers:
        lines.append(
            f"          <marker start={xml_attr(_fcpxml_time(Fraction(at, 1) / fps))} "
            f"duration=\"0s\" value={xml_attr(marker.text or marker.id)}/>"
        )
    lines.append("        </sequence>")
    lines.append("      </project>")
    lines.append("    </event>")
    lines.append("  </library>")
    lines.append("</fcpxml>")
    standard = "\n".join(lines) + "\n"
    if include_extensions:
        payload = _extension_snapshot(project, seq, _sha256_text(standard), view=view)
        encoded = _encode_extension(payload)
        marker = f"  <!-- openscissors-extension: {encoded} -->\n"
        standard = standard.replace("</fcpxml>\n", marker + "</fcpxml>\n")
    return standard, asset_ids


def export_fcpxml(
    project: Project,
    sequence: str = "main",
    *,
    window: FrameRange | None = None,
    include_extensions: bool = True,
    name: str | None = None,
) -> dict:
    view = _build_view(project, sequence, window)
    losses = _Losses("fcpxml", include_extensions)
    _record_common_losses(losses, view, "fcpxml")
    seq = view.seq
    if seq.fps.denominator != 1 and seq.fps not in (
        Fraction(30000, 1001),
        Fraction(60000, 1001),
    ):
        losses.add(
            "timebase.rational",
            "timebase",
            "lossy",
            f"sequence:{seq.id}",
            "FCPXML supports rational frame durations; some consumers assume common integer/29.97 bases",
            {"fps": str(seq.fps)},
        )
    content, _ = _fcpxml_build(project, view, losses, include_extensions, name)
    return _make_export_result(
        fmt="fcpxml",
        project=project,
        seq=seq,
        window=view.window,
        content=content,
        losses=losses,
        include_extensions=include_extensions,
    )


def _fcpxml_find_extension(content: str) -> tuple[str, dict | None]:
    match = _FCPXML_EXTENSION_RE.search(content)
    if not match:
        return content, None
    payload = _decode_extension(match.group(1))
    return _FCPXML_EXTENSION_RE.sub("", content, count=1), payload


def import_fcpxml(
    content: str,
    *,
    sequence: str = "main",
    sample_rate: int = 48000,
    background: Color = "#000000",
) -> tuple[Project, dict]:
    if not isinstance(content, str):
        raise ValueError("FCPXML content must be text")
    standard_content, extension_payload = _fcpxml_find_extension(content)
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid FCPXML document: {exc}") from exc
    if _xml_local(root.tag) != "fcpxml":
        raise ValueError("FCPXML root element must be 'fcpxml'")
    resources = None
    for child in root:
        if _xml_local(child.tag) == "resources":
            resources = child
            break
    if resources is None:
        raise ValueError("FCPXML document is missing resources")
    format_info = None
    resource_assets: dict[str, dict] = {}
    effects: dict[str, dict] = {}
    for child in resources:
        tag = _xml_local(child.tag)
        if tag == "format":
            format_info = {
                "id": child.get("id"),
                "frameDuration": child.get("frameDuration"),
                "width": child.get("width"),
                "height": child.get("height"),
            }
        elif tag == "asset":
            media = None
            for nested in child:
                if _xml_local(nested.tag) == "media-rep":
                    media = nested.get("src")
                    break
            resource_assets[child.get("id", "")] = {
                "id": child.get("id", ""),
                "name": child.get("name", ""),
                "src": media or child.get("src", ""),
                "duration": child.get("duration"),
                "hasVideo": child.get("hasVideo"),
                "hasAudio": child.get("hasAudio"),
                "osKind": child.get("osKind", "media"),
                "start": child.get("start"),
            }
        elif tag == "effect":
            effects[child.get("id", "")] = {
                "name": child.get("name", ""),
                "uid": child.get("uid", ""),
            }
    if format_info is None or not format_info.get("frameDuration"):
        raise ValueError("FCPXML sequence requires a format frameDuration")
    frame_duration = _parse_fcpxml_time(format_info["frameDuration"], "frameDuration")
    if frame_duration <= 0:
        raise ValueError("FCPXML frameDuration must be positive")
    fps = Fraction(1, 1) / frame_duration
    seq_width = int(format_info.get("width") or 1920)
    seq_height = int(format_info.get("height") or 1080)
    sequence_elem = None
    for elem in root.iter():
        if _xml_local(elem.tag) == "sequence":
            sequence_elem = elem
            break
    if sequence_elem is None:
        raise ValueError("FCPXML document is missing a sequence")
    if sequence_elem.get("format") and sequence_elem.get("format") != format_info.get("id"):
        for child in resources:
            if _xml_local(child.tag) == "format" and child.get("id") == sequence_elem.get("format"):
                frame_duration = _parse_fcpxml_time(
                    child.get("frameDuration"), "frameDuration"
                )
                if frame_duration <= 0:
                    raise ValueError("FCPXML frameDuration must be positive")
                fps = Fraction(1, 1) / frame_duration
                seq_width = int(child.get("width") or seq_width)
                seq_height = int(child.get("height") or seq_height)
                break
    if sequence_elem.get("width"):
        seq_width = int(sequence_elem.get("width"))
    if sequence_elem.get("height"):
        seq_height = int(sequence_elem.get("height"))
    spine = None
    for child in sequence_elem:
        if _xml_local(child.tag) == "spine":
            spine = child
            break
    if spine is None:
        raise ValueError("FCPXML sequence is missing a spine")
    used_assets: set[str] = set()
    used_tracks: set[str] = set()
    used_clips: set[str] = set()
    resource_to_asset: dict[str, str] = {}
    asset_data: dict[str, dict] = {}
    track_events: dict[tuple[str, int], list[dict]] = {}
    track_order: list[tuple[str, int]] = []
    track_kind_map: dict[tuple[str, int], str] = {}
    pending_transitions: list[dict] = []
    warnings: list[str] = []
    for child in spine:
        tag = _xml_local(child.tag)
        if tag in ("asset-clip", "clip"):
            ref = child.get("ref", "")
            if ref not in resource_assets:
                raise ValueError(f"FCPXML clip references unknown resource: {ref}")
            if ref not in resource_to_asset:
                info = resource_assets[ref]
                name = info.get("name") or ref
                if name in used_assets and any(
                    data["id"] == name for data in asset_data.values()
                ):
                    raise ValueError(f"Duplicate FCPXML asset name: {name}")
                asset_id = name if _ID_RE.fullmatch(name) else _sanitize_id(name, ref, used_assets)
                used_assets.add(asset_id)
                resource_to_asset[ref] = asset_id
                asset_data[asset_id] = {
                    "id": asset_id,
                    "path": _fcpxml_src_to_path(info.get("src")) or f"offline/{asset_id}",
                    "declared_duration": (
                        _parse_fcpxml_time(info["duration"], "asset duration")
                        if info.get("duration")
                        else None
                    ),
                    "hasVideo": info.get("hasVideo"),
                    "hasAudio": info.get("hasAudio"),
                    "kind": info.get("osKind", "media"),
                    "streams": set(),
                    "needed": Fraction(0),
                }
            asset_id = resource_to_asset[ref]
            lane_text = child.get("lane")
            try:
                lane = int(lane_text) if lane_text not in (None, "") else 0
            except ValueError as exc:
                raise ValueError(f"Invalid FCPXML lane: {lane_text!r}") from exc
            if lane < 0:
                kind = "audio"
                lane_index = -lane
            elif lane > 0:
                kind = "video"
                lane_index = lane
            else:
                info = asset_data[asset_id]
                kind = "audio" if info["hasVideo"] == "0" and info["hasAudio"] == "1" else "video"
                lane_index = 0
            track_key = (kind, lane_index)
            if track_key not in track_order:
                track_order.append(track_key)
            track_kind_map[track_key] = kind
            offset = _parse_fcpxml_time(child.get("offset"), "clip offset")
            offset_value = offset * fps
            start = _parse_fcpxml_time(child.get("start") or "0s", "clip start")
            duration = _parse_fcpxml_time(child.get("duration"), "clip duration")
            duration_value = duration * fps
            if duration <= 0:
                raise ValueError("FCPXML clip duration must be positive")
            if offset_value.denominator != 1:
                warnings.append("FCPXML clip offset was rounded to a frame boundary")
            if duration_value.denominator != 1:
                warnings.append("FCPXML clip duration was rounded to a frame boundary")
            offset_frames = _round_half_up(offset_value)
            duration_frames = _round_half_up(duration_value)
            if offset_frames < 0 or duration_frames <= 0:
                raise ValueError("FCPXML clip has an invalid frame range")
            clip_name = child.get("name") or f"clip_{len(used_clips) + 1}"
            clip_id = (
                clip_name
                if _ID_RE.fullmatch(clip_name) and clip_name not in used_clips
                else _sanitize_id(clip_name, f"clip_{len(used_clips) + 1}", used_clips)
            )
            used_clips.add(clip_id)
            span = FrameRange(start=offset_frames, end=offset_frames + duration_frames)
            asset = asset_data[asset_id]
            asset["streams"].add(kind)
            needed = start + duration * (abs(duration_frames) and 1)
            # Source time advances at normal speed in native FCPXML.
            needed = start + Fraction(duration_frames, 1) / fps
            required = max(needed, start)
            if required > asset["needed"]:
                asset["needed"] = required
            track_events.setdefault(track_key, []).append(
                {
                    "clip_id": clip_id,
                    "asset_id": asset_id,
                    "span": span,
                    "source_in": start,
                    "rate": Fraction(1),
                    "transition": None,
                }
            )
        elif tag == "transition":
            lane_text = child.get("lane")
            try:
                lane = int(lane_text) if lane_text not in (None, "") else 0
            except ValueError as exc:
                raise ValueError(f"Invalid FCPXML lane: {lane_text!r}") from exc
            seconds = _parse_fcpxml_time(child.get("duration"), "transition duration")
            offset = _parse_fcpxml_time(child.get("offset") or "0s", "transition offset")
            if seconds <= 0:
                raise ValueError("FCPXML transition duration must be positive")
            frames = _round_half_up(seconds * fps)
            start_frame = _round_half_up(offset * fps)
            if frames <= 0:
                raise ValueError("FCPXML transition duration is shorter than one frame")
            name = child.get("name", "")
            lower = name.lower()
            if "wipe" in lower:
                kind = "wipe"
            elif "push" in lower:
                kind = "push"
            elif "dip" in lower:
                kind = "dip"
            elif "luma" in lower:
                kind = "luma"
            else:
                kind = "dissolve"
            cutoff = start_frame + frames // 2
            pending_transitions.append(
                {
                    "lane": lane,
                    "cut": cutoff,
                    "start": start_frame,
                    "frames": frames,
                    "kind": kind,
                    "name": name,
                }
            )
        elif tag == "gap":
            continue
        else:
            raise ValueError(f"Unsupported FCPXML spine element: {tag}")
    # Attach transitions to the incoming clip on the matching lane.
    for transition in pending_transitions:
        lane = transition["lane"]
        candidate_key = None
        if lane < 0:
            candidate_key = ("audio", -lane)
        elif lane > 0:
            candidate_key = ("video", lane)
        else:
            candidate_key = ("video", 0)
        events = track_events.get(candidate_key)
        if events is None and lane == 0:
            # A single audio-only track may have been classified as audio lane 0.
            events = track_events.get(("audio", 0))
            candidate_key = ("audio", 0)
        if not events:
            raise ValueError("FCPXML transition does not match a clip lane")
        target = None
        for event in events:
            if event["span"].start == transition["cut"] and event["transition"] is None:
                target = event
                break
        if target is None:
            for event in events:
                if (
                    transition["start"]
                    <= event["span"].start
                    <= transition["start"] + transition["frames"]
                    and event["transition"] is None
                ):
                    target = event
                    break
        if target is None:
            raise ValueError(
                "FCPXML transition does not align with an adjacent incoming clip"
            )
        if track_kind_map.get(candidate_key) != "video":
            raise ValueError("FCPXML transitions require a video lane")
        target["transition"] = {
            "kind": transition["kind"],
            "frames": transition["frames"],
        }
    markers = []
    used_markers: set[str] = set()
    for child in sequence_elem:
        if _xml_local(child.tag) != "marker":
            continue
        start = _parse_fcpxml_time(child.get("start") or "0s", "marker start")
        at_value = start * fps
        if at_value.denominator != 1:
            warnings.append("FCPXML marker start was rounded to a frame boundary")
        at = max(0, _round_half_up(at_value))
        marker_id = _sanitize_id(
            child.get("name"), f"marker_{len(markers) + 1}", used_markers
        )
        markers.append(
            Marker(id=marker_id, at=at, text=child.get("value", ""))
        )
    tracks = []
    for kind, lane_index in track_order:
        events = sorted(
            track_events.get((kind, lane_index), []),
            key=lambda item: (item["span"].start, item["span"].end),
        )
        previous_end = None
        clips = []
        for event in events:
            if previous_end is not None and event["span"].start < previous_end:
                raise ValueError("Overlapping FCPXML clips on one lane")
            transition = event["transition"]
            if transition is not None:
                if previous_end != event["span"].start:
                    raise ValueError("FCPXML transitions require adjacent clips")
                transition_obj = Transition(
                    kind=transition["kind"], frames=transition["frames"]
                )
            else:
                transition_obj = None
            clips.append(
                Clip(
                    id=event["clip_id"],
                    asset=event["asset_id"],
                    span=event["span"],
                    source_in=event["source_in"],
                    transition=transition_obj,
                )
            )
            previous_end = event["span"].end
        if kind == "video":
            track_id = _sanitize_id(f"V{lane_index + 1}", f"V{lane_index + 1}", used_tracks)
        else:
            track_id = _sanitize_id(f"A{lane_index}", f"A{lane_index}", used_tracks)
        tracks.append(Track(id=track_id, kind=kind, clips=tuple(clips)))
    assets = []
    for asset_id in sorted(asset_data):
        info = asset_data[asset_id]
        declared = info["declared_duration"]
        needed = info["needed"]
        duration = declared if declared is not None and declared > 0 else needed
        if duration <= 0:
            duration = Fraction(1)
        if declared is not None and needed > declared:
            duration = needed
            warnings.append(
                f"FCPXML asset {asset_id} duration was extended to cover clip source ranges"
            )
        streams = set(info["streams"])
        if info["hasVideo"] == "1":
            streams.add("video")
        if info["hasAudio"] == "1":
            streams.add("audio")
        if not streams:
            streams.add("video")
        if info.get("kind") == "image":
            assets.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    path=info["path"],
                    info=MediaInfo(fps=fps),
                )
            )
        else:
            assets.append(
                Asset(
                    id=asset_id,
                    path=info["path"],
                    duration=duration,
                    streams=tuple(name for name in ("video", "audio") if name in streams),
                    info=MediaInfo(fps=fps),
                )
            )
    sequence_id = _sanitize_id(
        sequence_elem.get("name") or sequence,
        sequence or "main",
        set(),
    )
    project = Project(
        assets=tuple(assets),
        sequences=[
            Sequence(
                id=sequence_id,
                fps=fps,
                sample_rate=sample_rate,
                width=seq_width,
                height=seq_height,
                background=background,
                tracks=tuple(tracks),
                markers=tuple(markers),
            )
        ],
    )
    extension_report = {"present": extension_payload is not None, "applied": False, "stale": False}
    if extension_payload is not None:
        digest = _sha256_text(standard_content)
        if extension_payload.get("base_digest") == digest:
            project = _project_from_extension(extension_payload)
            extension_report["applied"] = True
        else:
            extension_report["stale"] = True
            warnings.append(
                "OpenScissors extension digest did not match the edited FCPXML; native timeline used"
            )
    report_seq = (
        project.sequence(sequence)
        if any(item.id == sequence for item in project.sequences)
        else project.sequences[0]
    )
    report = {
        "format": "fcpxml",
        "version": FORMAT_VERSION["fcpxml"],
        "fps": str(fps),
        "sequence": report_seq.id,
        "tracks": len(report_seq.tracks),
        "clips": sum(len(track.clips) for track in report_seq.tracks),
        "markers": len(report_seq.markers),
        "extension": extension_report,
        "warnings": warnings,
        "losses": [],
        "loss_count": 0,
    }
    return project, report


# ---------------------------------------------------------------------------
# OpenTimelineIO JSON


def _otio_rational_time(value: float, rate: float) -> dict:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": rate, "value": value}


def _otio_time_range(start: float, duration: float, rate: float) -> dict:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _otio_rational_time(start, rate),
        "duration": _otio_rational_time(duration, rate),
    }


def _otio_canonical(document: dict) -> str:
    return (
        json.dumps(
            document,
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )


def _otio_time_seconds(value: dict, label: str = "time") -> Fraction:
    if not isinstance(value, dict) or "value" not in value or "rate" not in value:
        raise ValueError(f"Invalid OTIO RationalTime for {label}")
    rate = value["rate"]
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate <= 0:
        raise ValueError(f"Invalid OTIO rate for {label}")
    numeric = value["value"]
    if not isinstance(numeric, (int, float)) or isinstance(numeric, bool):
        raise ValueError(f"Invalid OTIO value for {label}")
    return _fraction(numeric, label) / _rate_fraction(rate)


def _otio_frames_from_time_range(range_value: dict, fps: Fraction) -> tuple[int, Fraction]:
    start = _otio_time_seconds(range_value.get("start_time"), "source_range start")
    duration = _otio_time_seconds(range_value.get("duration"), "source_range duration")
    if duration < 0:
        raise ValueError("OTIO duration cannot be negative")
    frames_value = duration * fps
    return _round_half_up(frames_value), start


def _otio_asset_duration(asset: Asset, view: _View, fps: Fraction) -> Fraction:
    if asset.duration is not None:
        return asset.duration
    needed = _asset_duration_needed(view, asset.id, fps)
    return needed if needed > 0 else Fraction(1)


def _otio_build(
    project: Project,
    view: _View,
    losses: _Losses,
    include_extensions: bool,
) -> dict:
    seq = view.seq
    fps = seq.fps
    rate_float = float(fps)
    asset_by_id = {asset.id: asset for asset in project.assets}
    track_children = []
    for track_view in view.tracks:
        track = track_view.track
        children = []
        cursor = 0
        for item in track_view.clips:
            clip = item.clip
            if item.span.start > cursor:
                children.append(
                    {
                        "OTIO_SCHEMA": "Gap.1",
                        "name": f"gap-{cursor}-{item.span.start}",
                        "source_range": _otio_time_range(
                            0.0, float(item.span.start - cursor), rate_float
                        ),
                        "media_reference": None,
                        "effects": [],
                        "markers": [],
                        "metadata": {},
                    }
                )
                cursor = item.span.start
            if clip.nested:
                children.append(
                    {
                        "OTIO_SCHEMA": "Gap.1",
                        "name": f"nested-{clip.id}",
                        "source_range": _otio_time_range(
                            0.0, float(item.span.length), rate_float
                        ),
                        "media_reference": None,
                        "effects": [],
                        "markers": [],
                        "metadata": {
                            "openscissors": {
                                "skipped_nested_sequence": clip.asset,
                                "clip_id": clip.id,
                            }
                        },
                    }
                )
                cursor = item.span.end
                continue
            if item.transition is not None:
                transition = item.transition
                left = transition.frames // 2
                right = transition.frames - left
                children.append(
                    {
                        "OTIO_SCHEMA": "Transition.1",
                        "name": f"{clip.id}.transition",
                        "in_offset": _otio_rational_time(float(left), rate_float),
                        "out_offset": _otio_rational_time(float(right), rate_float),
                        "metadata": {
                            "openscissors": {
                                "kind": transition.kind,
                                "frames": transition.frames,
                                "ease": transition.ease,
                                "blend": transition.blend,
                                "color": transition.color,
                                "direction": transition.direction,
                                "feather": transition.feather,
                                "motion_blur": transition.motion_blur,
                            }
                        },
                    }
                )
            asset = asset_by_id.get(clip.asset)
            if asset is None:
                asset = Asset(
                    id=clip.asset,
                    path=f"offline/{clip.asset}",
                    duration=Fraction(1),
                    streams=(track.kind,),
                )
            asset_duration = _otio_asset_duration(asset, view, fps)
            available = _otio_time_range(
                0.0, float(asset_duration * fps), rate_float
            )
            source_frames = item.source_start * fps
            if source_frames.denominator != 1:
                losses.add(
                    "time.source_offset",
                    "time",
                    "lossy",
                    f"clip:{clip.id}",
                    "OTIO RationalTime values are floating point in JSON; exact rational source_in is stored in metadata",
                    {"source_in": str(item.source_start), "fps": str(fps)},
                )
            media_reference = {
                "OTIO_SCHEMA": "ExternalReference.1",
                "target_url": asset.path or f"generated://{asset.id}",
                "available_range": available,
                "metadata": {
                    "openscissors": {
                        "asset_id": asset.id,
                        "path": asset.path,
                        "duration": (
                            str(asset.duration) if asset.duration is not None else None
                        ),
                        "streams": list(asset.streams),
                        "kind": asset.kind,
                        "definition": asset.model_dump(mode="json"),
                        "fingerprint": asset.info.fingerprint,
                    }
                },
            }
            effects = []
            if item.rate != 1 and item.end_rate is None:
                effects.append(
                    {
                        "OTIO_SCHEMA": "LinearTimeWarp.1",
                        "name": "Speed",
                        "effect_name": "LinearTimeWarp",
                        "time_scalar": float(item.rate),
                        "metadata": {"openscissors": {"rate": str(item.rate)}},
                    }
                )
            elif item.rate != 1 and item.end_rate is not None:
                effects.append(
                    {
                        "OTIO_SCHEMA": "LinearTimeWarp.1",
                        "name": "SpeedRampApproximation",
                        "effect_name": "LinearTimeWarp",
                        "time_scalar": float((item.rate + item.end_rate) / 2),
                        "metadata": {
                            "openscissors": {
                                "rate": str(item.rate),
                                "end_rate": str(item.end_rate),
                                "approximation": "average",
                            }
                        },
                    }
                )
            clip_metadata = {
                "openscissors": {
                    "clip_id": clip.id,
                    "asset": clip.asset,
                    "enabled": clip.enabled,
                    "source_in": str(item.source_start),
                    "rate": str(item.rate),
                    "end_rate": str(item.end_rate) if item.end_rate is not None else None,
                    "interpolation": clip.interpolation,
                    "span": item.span.model_dump(),
                    "anchor": (
                        {"target": clip.anchor.target, "offset": clip.anchor.offset}
                        if clip.anchor is not None
                        else None
                    ),
                }
            }
            children.append(
                {
                    "OTIO_SCHEMA": "Clip.1",
                    "name": clip.id,
                    "source_range": _otio_time_range(
                        float(source_frames),
                        float(item.span.length),
                        rate_float,
                    ),
                    "media_reference": media_reference,
                    "effects": effects,
                    "markers": [],
                    "metadata": clip_metadata,
                }
            )
            cursor = item.span.end
        track_children.append(
            {
                "OTIO_SCHEMA": "Track.1",
                "name": track.id,
                "kind": "Video" if track.kind == "video" else "Audio",
                "children": children,
                "source_range": None,
                "effects": [],
                "markers": [],
                "metadata": {
                    "openscissors": {
                        "track_id": track.id,
                        "locked": track.locked,
                        "muted": track.muted,
                        "duck_by": track.duck_by,
                    }
                },
            }
        )
    stack_markers = []
    for marker, at in view.markers:
        stack_markers.append(
            {
                "OTIO_SCHEMA": "Marker.2",
                "name": marker.text or marker.id,
                "color": "GREEN",
                "marked_range": _otio_time_range(
                    float(at), 0.0, rate_float
                ),
                "metadata": {
                    "openscissors": {
                        "id": marker.id,
                        "kind": marker.kind,
                        "text": marker.text,
                        "at": at,
                    }
                },
            }
        )
    stack = {
        "OTIO_SCHEMA": "Stack.1",
        "name": "tracks",
        "children": track_children,
        "source_range": None,
        "effects": [],
        "markers": stack_markers,
        "metadata": {
            "openscissors": {
                "sequence": seq.id,
                "fps": str(fps),
                "width": seq.width,
                "height": seq.height,
                "sample_rate": seq.sample_rate,
                "background": seq.background,
                "duration_frames": view.duration_frames,
            }
        },
    }
    timeline = {
        "OTIO_SCHEMA": "Timeline.1",
        "name": seq.id,
        "global_start_time": _otio_rational_time(0.0, rate_float),
        "tracks": stack,
        "metadata": {
            "openscissors": {
                "sequence": seq.id,
                "fps": str(fps),
                "revision": project.revision,
            }
        },
    }
    return timeline


def export_otio(
    project: Project,
    sequence: str = "main",
    *,
    window: FrameRange | None = None,
    include_extensions: bool = True,
) -> dict:
    view = _build_view(project, sequence, window)
    losses = _Losses("otio", include_extensions)
    _record_common_losses(losses, view, "otio")
    timeline = _otio_build(project, view, losses, include_extensions)
    base = _otio_canonical(timeline)
    if include_extensions:
        payload = _extension_snapshot(project, view.seq, _sha256_text(base), view=view)
        timeline["metadata"] = {
            **timeline.get("metadata", {}),
            OTIO_EXTENSION_KEY: payload,
        }
    content = _otio_canonical(timeline)
    return _make_export_result(
        fmt="otio",
        project=project,
        seq=view.seq,
        window=view.window,
        content=content,
        losses=losses,
        include_extensions=include_extensions,
    )


def _otio_strip_extension(document: dict) -> tuple[dict, dict | None]:
    if not isinstance(document, dict):
        return document, None
    metadata = document.get("metadata")
    payload = None
    if isinstance(metadata, dict) and OTIO_EXTENSION_KEY in metadata:
        payload = _decode_extension_from_value(metadata[OTIO_EXTENSION_KEY])
        stripped = {
            **document,
            "metadata": {
                key: value
                for key, value in metadata.items()
                if key != OTIO_EXTENSION_KEY
            },
        }
        return stripped, payload
    return document, None


def _decode_extension_from_value(value: Any) -> dict:
    if isinstance(value, str):
        return _decode_extension(value)
    if isinstance(value, dict):
        if value.get("format") != EXTENSION_FORMAT:
            raise ValueError("Unsupported OpenScissors OTIO extension metadata")
        return value
    raise ValueError("Invalid OpenScissors OTIO extension metadata")


def import_otio(
    content: str | dict,
    *,
    sequence: str = "main",
    sample_rate: int = 48000,
    background: Color = "#000000",
) -> tuple[Project, dict]:
    if isinstance(content, dict):
        document = content
        raw_content = None
    else:
        if not isinstance(content, str):
            raise ValueError("OTIO content must be JSON text or a dict")
        raw_content = content
        try:
            document = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid OTIO JSON: {exc}") from exc
    if not isinstance(document, dict) or not str(
        document.get("OTIO_SCHEMA", "")
    ).startswith("Timeline."):
        raise ValueError("OTIO root must be a Timeline.1 object")
    stripped, extension_payload = _otio_strip_extension(document)
    if extension_payload is None:
        stripped = document
    warnings: list[str] = []
    stack = document.get("tracks")
    if not isinstance(stack, dict) or not str(
        stack.get("OTIO_SCHEMA", "")
    ).startswith("Stack."):
        raise ValueError("OTIO timeline requires a Stack.1 tracks object")
    stack_meta = {}
    if isinstance(stack.get("metadata"), dict):
        stack_meta = stack["metadata"].get("openscissors", {})
    timeline_meta = {}
    if isinstance(document.get("metadata"), dict):
        meta = document["metadata"].get("openscissors", {})
        if isinstance(meta, dict):
            timeline_meta = meta
    fps_source = (
        stack_meta.get("fps")
        or timeline_meta.get("fps")
        or (
            document.get("global_start_time", {}).get("rate")
            if isinstance(document.get("global_start_time"), dict)
            else None
        )
        or 30
    )
    fps = (
        _fraction(fps_source, "OTIO fps")
        if not isinstance(fps_source, float)
        else _rate_fraction(fps_source)
    )
    if fps <= 0:
        raise ValueError("OTIO fps must be positive")
    seq_width = int(stack_meta.get("width", 1920))
    seq_height = int(stack_meta.get("height", 1080))
    seq_sample_rate = int(stack_meta.get("sample_rate", sample_rate))
    seq_background = stack_meta.get("background", background)
    sequence_id = _sanitize_id(
        stack_meta.get("sequence") or document.get("name") or sequence,
        sequence or "main",
        set(),
    )
    track_children = stack.get("children", [])
    if not isinstance(track_children, list):
        raise ValueError("OTIO Stack children must be a list")
    used_tracks: set[str] = set()
    used_clips: set[str] = set()
    used_assets: set[str] = set()
    asset_data: dict[str, dict] = {}
    tracks: list[Track] = []
    collected_markers: list[dict] = []

    def asset_for_reference(reference: dict | None, kind: str) -> str:
        if not isinstance(reference, dict):
            asset_id = _sanitize_id("offline_asset", "offline_asset", used_assets)
            asset_data.setdefault(
                asset_id,
                {
                    "id": asset_id,
                    "path": f"offline/{asset_id}",
                    "duration": None,
                    "streams": set(),
                    "needed": Fraction(0),
                    "fps": fps,
                    "kind": "media",
                    "definition": None,
                },
            )
            asset_data[asset_id]["streams"].add(kind)
            return asset_id
        meta = {}
        if isinstance(reference.get("metadata"), dict):
            meta = reference["metadata"].get("openscissors", {})
        target_url = reference.get("target_url") or ""
        if meta.get("asset_id"):
            asset_id = _sanitize_id(meta["asset_id"], "asset", used_assets)
            if _ID_RE.fullmatch(str(meta["asset_id"])) and meta["asset_id"] not in {
                data["id"] for data in asset_data.values()
            }:
                used_assets.add(meta["asset_id"])
                asset_id = meta["asset_id"]
            else:
                asset_id = meta["asset_id"]
                if asset_id not in used_assets:
                    used_assets.add(asset_id)
        else:
            raw_name = Path(urllib.parse.urlparse(str(target_url)).path).stem or "asset"
            asset_id = _sanitize_id(raw_name, "asset", used_assets)
        path = meta.get("path")
        if path is None:
            parsed = urllib.parse.urlparse(str(target_url))
            path = (
                urllib.parse.unquote(parsed.path)
                if parsed.scheme == "file"
                else str(target_url) or f"offline/{asset_id}"
            )
        if asset_id not in asset_data:
            declared = None
            if meta.get("duration") is not None:
                declared = _fraction(meta["duration"], "asset duration")
            else:
                available = reference.get("available_range")
                if isinstance(available, dict) and available.get("duration"):
                    declared = _otio_time_seconds(available["duration"], "available_range")
            streams = meta.get("streams")
            definition = meta.get("definition")
            asset_data[asset_id] = {
                "id": asset_id,
                "path": path,
                "duration": declared,
                "streams": set(streams) if streams else set(),
                "needed": Fraction(0),
                "fps": fps,
                "fingerprint": meta.get("fingerprint"),
                "kind": meta.get("kind", "media"),
                "definition": definition if isinstance(definition, dict) else None,
            }
        asset_data[asset_id]["streams"].add(kind)
        return asset_id

    for track_index, track_dict in enumerate(track_children):
        if not isinstance(track_dict, dict) or not str(
            track_dict.get("OTIO_SCHEMA", "")
        ).startswith("Track."):
            raise ValueError("OTIO Stack children must be Track.1 objects")
        kind_label = str(track_dict.get("kind", "Video"))
        if kind_label.lower() == "video":
            kind = "video"
        elif kind_label.lower() == "audio":
            kind = "audio"
        else:
            raise ValueError(f"Unsupported OTIO track kind: {kind_label}")
        track_name = track_dict.get("name") or f"T{track_index + 1}"
        track_id = (
            track_name
            if _ID_RE.fullmatch(str(track_name)) and track_name not in used_tracks
            else _sanitize_id(track_name, f"T{track_index + 1}", used_tracks)
        )
        used_tracks.add(track_id)
        track_meta = {}
        if isinstance(track_dict.get("metadata"), dict):
            track_meta = track_dict["metadata"].get("openscissors", {})
        children = track_dict.get("children", [])
        if not isinstance(children, list):
            raise ValueError("OTIO Track children must be a list")
        cursor = 0
        clips = []
        pending_transition = None
        for child in children:
            if not isinstance(child, dict):
                raise ValueError("OTIO track child must be an object")
            schema = str(child.get("OTIO_SCHEMA", ""))
            if schema.startswith("Transition."):
                in_offset = _otio_time_seconds(
                    child.get("in_offset", _otio_rational_time(0.0, float(fps))),
                    "transition in_offset",
                )
                out_offset = _otio_time_seconds(
                    child.get("out_offset", _otio_rational_time(0.0, float(fps))),
                    "transition out_offset",
                )
                meta = {}
                if isinstance(child.get("metadata"), dict):
                    meta = child["metadata"].get("openscissors", {})
                frames = int(meta.get("frames", _round_half_up((in_offset + out_offset) * fps)))
                if frames <= 0:
                    frames = max(1, _round_half_up((in_offset + out_offset) * fps))
                if pending_transition is not None:
                    raise ValueError("OTIO transition must precede a clip")
                pending_transition = {
                    "kind": meta.get("kind", "dissolve"),
                    "frames": frames,
                    "ease": meta.get("ease", "linear"),
                    "blend": meta.get("blend", "display"),
                    "color": meta.get("color", "#000000"),
                    "direction": meta.get("direction", "left-to-right"),
                    "feather": meta.get("feather", 0),
                    "motion_blur": meta.get("motion_blur", 0),
                }
                continue
            if schema.startswith("Gap."):
                source_range = child.get("source_range")
                if not isinstance(source_range, dict):
                    raise ValueError("OTIO Gap requires a source_range")
                frames, _ = _otio_frames_from_time_range(source_range, fps)
                cursor += max(0, frames)
                if pending_transition is not None:
                    raise ValueError("OTIO transition cannot precede a Gap")
                continue
            if not schema.startswith("Clip."):
                raise ValueError(f"Unsupported OTIO track item schema: {schema}")
            meta = {}
            if isinstance(child.get("metadata"), dict):
                meta = child["metadata"].get("openscissors", {})
            source_range = child.get("source_range")
            if not isinstance(source_range, dict):
                raise ValueError("OTIO Clip requires a source_range")
            duration_frames, range_start_seconds = _otio_frames_from_time_range(
                source_range, fps
            )
            if duration_frames <= 0:
                raise ValueError("OTIO Clip duration must be positive")
            if meta.get("source_in") is not None:
                source_in = _fraction(meta["source_in"], "clip source_in")
            else:
                source_in = range_start_seconds
            rate = Fraction(1)
            end_rate = None
            if meta.get("rate") is not None:
                rate = _fraction(meta["rate"], "clip rate")
            elif meta.get("end_rate") is not None:
                end_rate = _fraction(meta["end_rate"], "clip end_rate")
            if meta.get("end_rate") is not None:
                end_rate = _fraction(meta["end_rate"], "clip end_rate")
            effects = child.get("effects", [])
            if (meta.get("rate") is None and isinstance(effects, list)):
                for effect in effects:
                    if isinstance(effect, dict) and str(
                        effect.get("OTIO_SCHEMA", "")
                    ).startswith("LinearTimeWarp."):
                        scalar = effect.get("time_scalar")
                        if scalar is not None:
                            rate = _rate_fraction(
                                float(scalar) if isinstance(scalar, int) else scalar,
                                fallback=Fraction(1),
                            )
                        effect_meta = {}
                        if isinstance(effect.get("metadata"), dict):
                            effect_meta = effect["metadata"].get("openscissors", {})
                        if effect_meta.get("rate") is not None:
                            rate = _fraction(effect_meta["rate"], "clip rate")
                        if effect_meta.get("end_rate") is not None:
                            end_rate = _fraction(effect_meta["end_rate"], "clip end_rate")
                        break
            asset_id = asset_for_reference(child.get("media_reference"), kind)
            asset = asset_data[asset_id]
            asset["needed"] = max(
                asset["needed"],
                source_in
                + duration_frames * max(abs(rate), abs(end_rate or rate)) / fps,
            )
            clip_name = child.get("name") or f"clip_{len(used_clips) + 1}"
            clip_id = (
                clip_name
                if _ID_RE.fullmatch(str(clip_name)) and clip_name not in used_clips
                else _sanitize_id(clip_name, f"clip_{len(used_clips) + 1}", used_clips)
            )
            used_clips.add(clip_id)
            clip_span = FrameRange(start=cursor, end=cursor + duration_frames)
            transition_obj = None
            if pending_transition is not None:
                if not clips or clips[-1].span.end != clip_span.start:
                    raise ValueError("OTIO transition requires adjacent clips")
                transition_obj = Transition(**pending_transition)
                pending_transition = None
            anchor = None
            anchor_meta = meta.get("anchor")
            if isinstance(anchor_meta, dict) and anchor_meta.get("target"):
                from .model import Anchor

                anchor = Anchor(
                    target=str(anchor_meta["target"]),
                    offset=int(anchor_meta.get("offset", 0)),
                )
            clips.append(
                Clip(
                    id=clip_id,
                    asset=asset_id,
                    span=clip_span,
                    source_in=source_in,
                    rate=rate,
                    end_rate=end_rate,
                    interpolation=meta.get("interpolation", "nearest"),
                    enabled=bool(meta.get("enabled", True)),
                    anchor=anchor,
                    transition=transition_obj,
                )
            )
            cursor = clip_span.end
            for marker in child.get("markers", []) or []:
                if isinstance(marker, dict):
                    collected_markers.append(marker)
        if pending_transition is not None:
            raise ValueError("OTIO transition must be followed by a clip")
        locked = bool(track_meta.get("locked", False))
        muted = bool(track_meta.get("muted", False))
        duck_by = track_meta.get("duck_by")
        tracks.append(
            Track(
                id=track_id,
                kind=kind,
                locked=locked,
                muted=muted,
                duck_by=duck_by,
                clips=tuple(clips),
            )
        )
    markers: list[Marker] = []
    used_markers: set[str] = set()
    candidates = stack.get("markers", []) or []
    if not candidates:
        for track_dict in track_children:
            candidates.extend(track_dict.get("markers", []) or [])
    if not candidates:
        candidates = collected_markers
    for marker in candidates:
        if not isinstance(marker, dict):
            continue
        meta = {}
        if isinstance(marker.get("metadata"), dict):
            meta = marker["metadata"].get("openscissors", {})
        marked_range = marker.get("marked_range") or marker.get("source_range")
        if not isinstance(marked_range, dict):
            raise ValueError("OTIO Marker requires marked_range")
        start_seconds = _otio_time_seconds(
            marked_range.get("start_time"), "marker start_time"
        )
        at_value = start_seconds * fps
        if at_value.denominator != 1:
            warnings.append("OTIO marker start was rounded to a frame boundary")
        at = max(0, _round_half_up(at_value))
        marker_id = meta.get("id") or marker.get("name") or f"marker_{len(markers) + 1}"
        marker_id = _sanitize_id(marker_id, f"marker_{len(markers) + 1}", used_markers)
        text = meta.get("text")
        if text is None:
            text = marker.get("name", "")
        markers.append(
            Marker(
                id=marker_id,
                kind=meta.get("kind", "event"),
                at=at,
                text=str(text),
            )
        )
    assets = []
    for asset_id in sorted(asset_data):
        info = asset_data[asset_id]
        if info.get("definition") is not None:
            definition = dict(info["definition"])
            definition["id"] = asset_id
            definition["kind"] = info.get("kind", definition.get("kind", "media"))
            if definition.get("path") != info["path"] and not definition.get("path"):
                definition["path"] = info["path"]
            assets.append(Asset.model_validate(definition))
            continue
        duration = info["duration"]
        if duration is None:
            duration = info["needed"]
        if duration is None or duration <= 0:
            duration = Fraction(1)
        if info["needed"] > duration:
            duration = info["needed"]
        streams = set(info["streams"]) or {"video", "audio"}
        if info.get("kind") == "image":
            assets.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    path=info["path"],
                    info=MediaInfo(fps=fps, fingerprint=info.get("fingerprint")),
                )
            )
        else:
            assets.append(
                Asset(
                    id=asset_id,
                    path=info["path"],
                    duration=duration,
                    streams=tuple(name for name in ("video", "audio") if name in streams),
                    info=MediaInfo(fps=fps, fingerprint=info.get("fingerprint")),
                )
            )
    project = Project(
        assets=tuple(assets),
        sequences=[
            Sequence(
                id=sequence_id,
                fps=fps,
                sample_rate=seq_sample_rate,
                width=seq_width,
                height=seq_height,
                background=seq_background,
                tracks=tuple(tracks),
                markers=tuple(markers),
            )
        ],
    )
    extension_report = {"present": extension_payload is not None, "applied": False, "stale": False}
    if extension_payload is not None:
        base_digest = _sha256_text(_otio_canonical(stripped))
        if extension_payload.get("base_digest") == base_digest:
            project = _project_from_extension(extension_payload)
            extension_report["applied"] = True
        else:
            extension_report["stale"] = True
            warnings.append(
                "OpenScissors extension digest did not match the edited OTIO document; native timeline used"
            )
    report_seq = (
        project.sequence(sequence)
        if any(item.id == sequence for item in project.sequences)
        else project.sequences[0]
    )
    report = {
        "format": "otio",
        "version": FORMAT_VERSION["otio"],
        "fps": str(fps),
        "sequence": report_seq.id,
        "tracks": len(report_seq.tracks),
        "clips": sum(len(track.clips) for track in report_seq.tracks),
        "markers": len(report_seq.markers),
        "extension": extension_report,
        "warnings": warnings,
        "losses": [],
        "loss_count": 0,
    }
    if raw_content is not None:
        report["content_bytes"] = len(raw_content.encode("utf8"))
    return project, report


# ---------------------------------------------------------------------------
# Dispatcher and files


def _normalize_format(fmt: str) -> str:
    value = str(fmt).lower().strip()
    aliases = {
        "cmx3600": "edl",
        "edl": "edl",
        "fcpxml": "fcpxml",
        "otio": "otio",
        "opentimelineio": "otio",
    }
    if value not in aliases:
        raise ValueError("Unsupported interchange format. Use edl, fcpxml or otio")
    return aliases[value]


def export_interchange(
    project: Project,
    fmt: str,
    sequence: str = "main",
    *,
    window: FrameRange | None = None,
    include_extensions: bool = True,
    name: str | None = None,
) -> dict:
    kind = _normalize_format(fmt)
    if kind == "edl":
        return export_edl(
            project,
            sequence,
            window=window,
            include_extensions=include_extensions,
        )
    if kind == "fcpxml":
        return export_fcpxml(
            project,
            sequence,
            window=window,
            include_extensions=include_extensions,
            name=name,
        )
    return export_otio(
        project,
        sequence,
        window=window,
        include_extensions=include_extensions,
    )


def import_interchange(
    content: str | dict,
    fmt: str,
    *,
    sequence: str = "main",
    fps: Fraction | str | int | None = None,
    sample_rate: int = 48000,
    width: int = 1920,
    height: int = 1080,
    background: Color = "#000000",
) -> tuple[Project, dict]:
    kind = _normalize_format(fmt)
    if kind == "edl":
        return import_edl(
            content,
            sequence=sequence,
            fps=fps,
            sample_rate=sample_rate,
            width=width,
            height=height,
            background=background,
        )
    if kind == "fcpxml":
        return import_fcpxml(
            content,
            sequence=sequence,
            sample_rate=sample_rate,
            background=background,
        )
    return import_otio(
        content,
        sequence=sequence,
        sample_rate=sample_rate,
        background=background,
    )


def write_interchange(
    project: Project,
    fmt: str,
    output: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
    include_extensions: bool = True,
    loss_output: Path | str | None = None,
    name: str | None = None,
    overwrite: bool = False,
) -> dict:
    result = export_interchange(
        project,
        fmt,
        sequence,
        window=window,
        include_extensions=include_extensions,
        name=name,
    )
    output = Path(output)
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w" if overwrite else "x", encoding="utf8") as handle:
        handle.write(result["content"])
    if loss_output is not None:
        loss_path = Path(loss_output)
        if loss_path.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {loss_path}")
        loss_path.parent.mkdir(parents=True, exist_ok=True)
        loss_report = {
            **result["loss_report"],
            "sequence": sequence,
            "revision": project.revision,
            "source_output": str(output),
        }
        with loss_path.open("w" if overwrite else "x", encoding="utf8") as handle:
            handle.write(json.dumps(loss_report, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    result.pop("content", None)
    result["output"] = str(output)
    if loss_output is not None:
        result["loss_output"] = str(loss_output)
    return result


def round_trip(
    project: Project,
    fmt: str,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
    include_extensions: bool = True,
) -> dict:
    """Export then import and compare ordinary timeline records."""
    exported = export_interchange(
        project,
        fmt,
        sequence,
        window=window,
        include_extensions=include_extensions,
    )
    imported, import_report = import_interchange(
        exported["content"], fmt, sequence=sequence
    )
    if window is not None:
        expected_seq = _window_sequence(_build_view(project, sequence, window))
    else:
        expected_seq = project.sequence(sequence)
    new_seq = imported.sequence(sequence) if any(
        item.id == sequence for item in imported.sequences
    ) else imported.sequences[0]
    differences = []
    if len(expected_seq.tracks) != len(new_seq.tracks):
        differences.append(
            {"field": "tracks", "original": len(expected_seq.tracks), "imported": len(new_seq.tracks)}
        )
    if len(expected_seq.markers) != len(new_seq.markers):
        differences.append(
            {"field": "markers", "original": len(expected_seq.markers), "imported": len(new_seq.markers)}
        )
    if len(expected_seq.cues) != len(new_seq.cues):
        differences.append(
            {"field": "cues", "original": len(expected_seq.cues), "imported": len(new_seq.cues)}
        )
    if not differences and include_extensions:
        if project.assets != imported.assets:
            differences.append({"field": "assets"})
        if expected_seq != new_seq:
            differences.append({"field": "sequence"})
    return {
        "format": _normalize_format(fmt),
        "equal": not differences,
        "differences": differences,
        "export": {
            key: exported[key]
            for key in (
                "format",
                "version",
                "sequence",
                "revision",
                "window",
                "losses",
                "loss_count",
                "loss_counts",
                "loss_report",
            )
        },
        "import": import_report,
    }


def add_commands(commands) -> None:
    cli = commands.add_parser(
        "interchange", help="Export or import EDL, FCPXML and OpenTimelineIO JSON"
    )
    sub = cli.add_subparsers(dest="interchange_action", required=True)
    export = sub.add_parser("export", help="Export a sequence and write a loss report")
    export.add_argument("format", choices=["edl", "fcpxml", "otio"])
    export.add_argument("output", type=Path)
    export.add_argument("--sequence", default="main")
    export.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    export.add_argument("--loss-report", type=Path)
    export.add_argument("--name")
    export.add_argument(
        "--no-extensions",
        action="store_true",
        help="Write standard-only target documents without OpenScissors metadata",
    )
    export.add_argument("--overwrite", action="store_true")
    load = sub.add_parser("import", help="Import a target document as a new project document")
    load.add_argument("format", choices=["edl", "fcpxml", "otio"])
    load.add_argument("source", type=Path)
    load.add_argument("output", type=Path)
    load.add_argument("--sequence", default="main")
    load.add_argument("--fps")
    load.add_argument("--overwrite", action="store_true")
    check = sub.add_parser("roundtrip", help="Export, import and compare ordinary records")
    check.add_argument("format", choices=["edl", "fcpxml", "otio"])
    check.add_argument("--sequence", default="main")
    check.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    check.add_argument("--no-extensions", action="store_true")


def execute(store, args) -> dict:
    action = getattr(args, "interchange_action", None) or getattr(args, "action", None)
    project = store.load()
    if action == "export":
        window = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            window = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        return write_interchange(
            project,
            args.format,
            args.output,
            sequence=args.sequence,
            window=window,
            include_extensions=not getattr(args, "no_extensions", False),
            loss_output=getattr(args, "loss_report", None),
            name=getattr(args, "name", None),
            overwrite=args.overwrite,
        )
    if action == "import":
        text = args.source.read_text(encoding="utf8")
        imported, report = import_interchange(
            text,
            args.format,
            sequence=args.sequence,
            fps=args.fps,
        )
        output = Path(args.output)
        if output.exists() and not args.overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        document = Document(current=imported)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w" if args.overwrite else "x", encoding="utf8") as handle:
            handle.write(document.model_dump_json(indent=2) + "\n")
        return {"output": str(output), **report}
    if action == "roundtrip":
        window = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            window = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        return round_trip(
            project,
            args.format,
            sequence=args.sequence,
            window=window,
            include_extensions=not getattr(args, "no_extensions", False),
        )
    raise ValueError(f"Unknown interchange action: {action}")
