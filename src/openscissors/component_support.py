"""Shared planning helpers for bundled component builders.

Nothing here executes while reading manifests or describing components. The
module is imported only when a builder or schema is explicitly requested.
"""

import math
import re
import shutil
import subprocess
import unicodedata
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path

import numpy as np

from .captions import Cue, Style
from .components import InspectionHint, handle_availability
from .edit import (
    AddTrack,
    Crossfade,
    Place,
    Register,
    Remove,
    UpdateAsset,
)
from .effects import CardText, Key, Transition
from .layers import rasterize
from .model import Asset, Clip, OwnedField, Track
from .timing import FrameRange
from .video import Reader, source_frame


def sanitize_id(text: str, fallback: str = "item") -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(text)).strip("-.")
    if not value or not (value[0].isalnum() or value[0] == "_"):
        value = f"{fallback}-{value}" if value else fallback
    return value



def fade_opacity_keys(length: int, fade: int) -> list[Key]:
    """Build distinct opacity fade-in/hold/fade-out keys for card graphics."""
    if fade <= 0:
        return []
    last = length - 1
    if fade == 1:
        keys = [
            Key(channel="opacity", frame=0, value=0.0, ease="out"),
            Key(
                channel="opacity",
                frame=1,
                value=1.0,
                ease="linear" if last - 1 > 1 else "in",
            ),
        ]
        if last - 1 > 1:
            keys.append(
                Key(channel="opacity", frame=last - 1, value=1.0, ease="in")
            )
        keys.append(Key(channel="opacity", frame=last, value=0.0, ease="linear"))
        return keys
    return [
        Key(channel="opacity", frame=0, value=0.0, ease="out"),
        Key(channel="opacity", frame=fade, value=1.0, ease="linear"),
        Key(channel="opacity", frame=length - fade, value=1.0, ease="in"),
        Key(channel="opacity", frame=last, value=0.0, ease="linear"),
    ]

def parse_seconds(value, label: str) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{label} must be seconds as a number or rational string")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} must be finite")
        return Fraction(str(value))
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"Invalid {label}: {value}") from exc


def parse_region(value, label: str) -> tuple[float, float, float, float]:
    if isinstance(value, dict):
        raw = [
            value.get("x"),
            value.get("y"),
            value.get("w", value.get("width")),
            value.get("h", value.get("height")),
        ]
    elif isinstance(value, (list, tuple)) and len(value) == 4:
        raw = list(value)
    else:
        raise ValueError(f"{label} must be a normalized [x, y, width, height] region")
    try:
        x, y, w, h = (float(item) for item in raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must contain numeric coordinates") from None
    if not all(math.isfinite(item) for item in (x, y, w, h)):
        raise ValueError(f"{label} coordinates must be finite")
    if not (
        0.0 <= x < 1.0
        and 0.0 <= y < 1.0
        and 0.0 < w <= 1.0
        and 0.0 < h <= 1.0
    ):
        raise ValueError(f"{label} coordinates must lie inside normalized bounds")
    if x + w > 1.0 + 1e-9 or y + h > 1.0 + 1e-9:
        raise ValueError(f"{label} must stay within the frame")
    return (round(x, 6), round(y, 6), round(w, 6), round(h, 6))


def clip_duration(project, seq, clip) -> Fraction | None:
    if clip.nested:
        child = project.sequence(clip.asset)
        return Fraction(child.duration_frames) / child.fps
    asset = project.asset(clip.asset)
    if asset.kind != "media" or asset.duration is None:
        return None
    return asset.duration


def source_span(clip: Clip, fps: Fraction) -> tuple[Fraction, Fraction]:
    left = clip.map_time(clip.span.start, fps)
    right = clip.map_time(clip.span.end, fps)
    return left, right


def window_overlap(span: FrameRange, window: FrameRange | None) -> FrameRange | None:
    return span if window is None else span.intersect(window)


def resolve_clips_for_ref(ctx, ref: str, label: str, *, kind: str | None = "video"):
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"{label} must be a clip, track or asset ID")
    seq = ctx.sequence
    matches = []
    for track in seq.tracks:
        if kind is not None and track.kind != kind:
            continue
        if track.id == ref:
            matches.extend((track, clip) for clip in track.clips)
            continue
        for clip in track.clips:
            if clip.id == ref:
                matches.append((track, clip))
    if matches:
        return matches
    asset_matches = [
        (track, clip)
        for track in seq.tracks
        if kind is None or track.kind == kind
        for clip in track.clips
        if clip.asset == ref
    ]
    if asset_matches:
        return asset_matches
    raise ValueError(f"Unknown {label} clip, track or asset: {ref}")


def single_clip(
    ctx,
    *,
    roles: tuple[str, ...] = (),
    input_key: str | None = None,
    label: str = "clip",
    kind: str | None = "video",
):
    for role in roles:
        if role in ctx.selection.roles:
            pairs = resolve_clips_for_ref(
                ctx, ctx.selection.roles[role], f"{label} role {role}", kind=kind
            )
            if len(pairs) != 1:
                raise ValueError(
                    f"{label} role {role} must resolve to exactly one clip; found {len(pairs)}"
                )
            return pairs[0]
    if input_key is not None and input_key in ctx.inputs:
        raw = ctx.inputs[input_key]
        if not isinstance(raw, str):
            raise ValueError(f"inputs.{input_key} must be a clip, track or asset ID string")
        pairs = resolve_clips_for_ref(ctx, raw, f"inputs.{input_key}", kind=kind)
        if len(pairs) != 1:
            raise ValueError(
                f"inputs.{input_key} must resolve to exactly one clip; found {len(pairs)}"
            )
        return pairs[0]
    pairs = ctx.clips(kind=kind)
    if len(pairs) != 1:
        raise ValueError(
            f"This component requires exactly one selected {label}; found {len(pairs)}. "
            "Select a clip or provide the documented role/input."
        )
    return pairs[0]


def decode_clip_frames(ctx, clip: Clip, frames):
    """Yield RGB uint8 frames for a media or native clip at timeline frames."""
    project = ctx.project
    seq = ctx.sequence
    if clip.nested:
        raise ValueError("Frame analysis does not decode nested sequences")
    asset = project.asset(clip.asset)
    if asset.kind != "media":
        image = rasterize(asset, seq.width, seq.height, ctx.root)[:, :, :3]
        for _ in frames:
            yield np.asarray(image).copy()
        return
    path = (Path(ctx.root) / asset.path).resolve(strict=True)
    with ExitStack() as stack:
        reader = Reader(stack, path)
        for n in frames:
            image = source_frame(reader, clip, seq, n)
            rotation = asset.info.rotation
            if rotation:
                image = np.rot90(image, rotation // 90).copy()
            yield np.asarray(image[:, :, :3]).copy()


def sample_frames(window: FrameRange, count: int) -> list[int]:
    length = window.length
    if length <= count:
        return list(range(window.start, window.end))
    if count == 1:
        return [window.start + (length - 1) // 2]
    picks = [
        window.start + round(index * (length - 1) / (count - 1))
        for index in range(count)
    ]
    return sorted(set(picks))


_AUDIO_CACHE: dict[tuple[str, int, int, int], np.ndarray] = {}


def decode_asset_audio(ctx, asset: Asset, rate: int = 16000) -> np.ndarray:
    if asset.kind != "media" or "audio" not in asset.streams:
        raise ValueError(f"Asset {asset.id} has no recorded audio stream")
    path = (Path(ctx.root) / asset.path).resolve(strict=True)
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns, rate)
    cached = _AUDIO_CACHE.get(key)
    if cached is not None:
        return cached
    if not shutil.which("ffmpeg"):
        raise ValueError("ffmpeg is required to decode audio for this component")
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(rate),
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace")[-1000:].strip()
        raise ValueError(f"Audio decode failed for {asset.id}: {detail}")
    samples = np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)
    if not samples.size:
        raise ValueError(f"Audio stream is empty for {asset.id}")
    _AUDIO_CACHE[key] = samples
    return samples


def clip_audio_segment(
    ctx, clip: Clip, samples: np.ndarray, rate: int, window: FrameRange | None = None
):
    """Extract timeline-oriented mono samples for a clip source window."""
    seq = ctx.sequence
    span = window_overlap(clip.span, window)
    if span is None:
        return samples[:0]
    first = clip.map_time(span.start, seq.fps)
    last = clip.map_time(span.end, seq.fps)
    reverse = last < first
    low, high = sorted((first, last))
    start = max(0, round(low * rate))
    end = min(len(samples), round(high * rate))
    if end <= start:
        return samples[:0]
    segment = samples[start:end]
    if reverse:
        segment = segment[::-1]
    expected = max(
        1, round(Fraction(span.length, seq.fps) * rate)
    )
    if abs(len(segment) - expected) <= 2:
        return segment
    positions = np.linspace(0, len(segment) - 1, expected)
    return np.interp(positions, np.arange(len(segment)), segment)


def rms_db(block: np.ndarray) -> float:
    if not len(block):
        return -120.0
    rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)))
    if rms <= 1e-9:
        return -120.0
    return 20.0 * math.log10(rms)


def _own_paths_for_model(ctx, prefix: str, keys) -> list[OwnedField]:
    return [ctx.own(f"{prefix}/{key}", ctx.current(f"{prefix}/{key}")) for key in keys]


def own_asset(ctx, asset: Asset) -> list[OwnedField]:
    return _own_paths_for_model(ctx, f"assets/{asset.id}", Asset.model_fields)


def own_clip(ctx, track_id: str, clip: Clip) -> list[OwnedField]:
    prefix = f"sequences/{ctx.sequence.id}/tracks/{track_id}/clips/{clip.id}"
    return _own_paths_for_model(ctx, prefix, Clip.model_fields)


def own_track(ctx, track_id: str, track: Track | None = None) -> list[OwnedField]:
    prefix = f"sequences/{ctx.sequence.id}/tracks/{track_id}"
    keys = [key for key in Track.model_fields if key != "clips"]
    if track is None:
        return [ctx.own(f"{prefix}/{key}", None) for key in keys]
    dumped = track.model_dump(mode="json")
    return [ctx.own(f"{prefix}/{key}", dumped[key]) for key in keys]


def own_cue(ctx, cue: Cue) -> list[OwnedField]:
    prefix = f"sequences/{ctx.sequence.id}/cues/{cue.id}"
    dumped = cue.model_dump(mode="json")
    return [ctx.own(f"{prefix}/{key}", dumped[key]) for key in Cue.model_fields]


def own_style(ctx, style: Style) -> list[OwnedField]:
    prefix = f"sequences/{ctx.sequence.id}/styles/{style.name}"
    dumped = style.model_dump(mode="json")
    return [ctx.own(f"{prefix}/{key}", dumped[key]) for key in Style.model_fields]


def owned_cue_ids(ctx) -> set[str]:
    ids: set[str] = set()
    if ctx.existing is None:
        return ids
    raw = (ctx.existing.metadata or {}).get("cue_ids")
    if isinstance(raw, list):
        ids.update(str(item) for item in raw if isinstance(item, str))
    for owned in ctx.existing.fields:
        tokens = owned.path.split("/")
        if (
            len(tokens) >= 5
            and tokens[0] == "sequences"
            and tokens[1] == ctx.sequence.id
            and tokens[2] == "cues"
        ):
            ids.add(tokens[3])
    return ids


def owned_style_names(ctx) -> set[str]:
    names: set[str] = set()
    if ctx.existing is None:
        return names
    raw = (ctx.existing.metadata or {}).get("style_names")
    if isinstance(raw, list):
        names.update(str(item) for item in raw if isinstance(item, str))
    for owned in ctx.existing.fields:
        tokens = owned.path.split("/")
        if (
            len(tokens) >= 5
            and tokens[0] == "sequences"
            and tokens[1] == ctx.sequence.id
            and tokens[2] == "styles"
        ):
            names.add(tokens[3])
    return names


def ensure_overlay_track(
    ctx,
    *,
    existing_track: str | None = None,
    existing_track_created: bool = False,
    role_names: tuple[str, ...] = ("overlay", "graphics", "titles"),
    default_track: str = "Graphics",
):
    seq = ctx.sequence
    tracks = {track.id: track for track in seq.tracks}

    def is_owned(track_id: str) -> bool:
        if ctx.existing is None:
            return False
        prefix = f"sequences/{seq.id}/tracks/{track_id}/"
        return any(item.path.startswith(prefix) for item in ctx.existing.fields)

    def existing_result(track_id: str):
        track = tracks.get(track_id)
        if track is None:
            return None
        if track.kind != "video":
            raise ValueError(f"Overlay track {track_id} must be a video track")
        created = is_owned(track_id)
        return (
            track_id,
            created,
            [],
            own_track(ctx, track_id, track) if created else [],
        )

    if existing_track:
        found = existing_result(existing_track)
        if found is not None:
            return found
        if existing_track_created:
            return (
                existing_track,
                True,
                [AddTrack(sequence=seq.id, track=existing_track, kind="video")],
                own_track(ctx, existing_track),
            )
        raise ValueError(
            f"Target track {existing_track} no longer exists; detach the component first"
        )
    for role in role_names:
        if role not in ctx.selection.roles:
            continue
        ref = ctx.selection.roles[role]
        target = ref
        if target not in tracks:
            for track in seq.tracks:
                if any(clip.id == ref for clip in track.clips):
                    target = track.id
                    break
        found = existing_result(target)
        if found is None:
            raise ValueError(f"Overlay role {role} references unknown track: {target}")
        return found
    base = sanitize_id(default_track, "overlay")
    candidate = base
    suffix = 2
    while candidate in tracks:
        existing = tracks[candidate]
        if existing.kind != "video":
            raise ValueError(
                f"Default overlay track name {candidate} is already an audio track"
            )
        if not existing.clips and not is_owned(candidate):
            return candidate, False, [], []
        if is_owned(candidate):
            return existing_result(candidate)
        candidate = f"{base}{suffix}"
        suffix += 1
    return (
        candidate,
        True,
        [AddTrack(sequence=seq.id, track=candidate, kind="video")],
        own_track(ctx, candidate),
    )


def plan_overlay_clips(
    ctx,
    track_id: str,
    clips: list[Clip],
    *,
    old_clip_ids: tuple[str, ...] | list[str] = (),
) -> tuple[list, list[OwnedField]]:
    seq = ctx.sequence
    if not clips:
        raise ValueError("An overlay plan requires at least one clip")
    new_ids = [clip.id for clip in clips]
    if len(set(new_ids)) != len(new_ids):
        raise ValueError("Overlay clip IDs must be unique")
    operations = []
    remove_ids: set[str] = set()
    wanted_remove = list(dict.fromkeys([*old_clip_ids, *new_ids]))
    for clip_id in wanted_remove:
        for track in seq.tracks:
            match = next((clip for clip in track.clips if clip.id == clip_id), None)
            if match is None:
                continue
            if track.id != track_id:
                raise ValueError(
                    f"Clip ID {clip_id} already exists on track {track.id}; choose another instance or detach first"
                )
            if clip_id not in remove_ids:
                remove_ids.add(clip_id)
                operations.append(
                    Remove(sequence=seq.id, track=track_id, clip_id=clip_id)
                )
    track = next((item for item in seq.tracks if item.id == track_id), None)
    remaining = [] if track is None else [
        clip for clip in track.clips if clip.id not in remove_ids
    ]
    all_new = sorted(clips, key=lambda clip: clip.span.start)
    for index, left in enumerate(all_new):
        for right in all_new[index + 1 :]:
            if left.span.start < right.span.end and right.span.start < left.span.end:
                raise ValueError(
                    f"Generated overlay clips {left.id} and {right.id} overlap"
                )
        for other in remaining:
            if left.span.start < other.span.end and other.span.start < left.span.end:
                raise ValueError(
                    f"Generated overlay clip {left.id} overlaps existing clip {other.id} on track {track_id}"
                )
    for clip in clips:
        operations.append(Place(sequence=seq.id, track=track_id, clip=clip))
    generated = []
    for clip in clips:
        generated.extend(own_clip(ctx, track_id, clip))
    return operations, generated


def asset_register_ops(
    ctx, assets: list[Asset]
) -> tuple[list, list[OwnedField]]:
    ids = [asset.id for asset in assets]
    if len(set(ids)) != len(ids):
        raise ValueError("Generated asset IDs must be unique")
    owned = ctx.existing_paths() if ctx.existing is not None else set()
    operations = []
    generated = []
    for asset in assets:
        prefix = f"assets/{asset.id}/"
        exists = ctx.current(f"assets/{asset.id}") is not None
        if exists:
            if not any(path.startswith(prefix) for path in owned):
                raise ValueError(
                    f"Generated asset ID already exists: {asset.id}. Detach the other component or choose another instance ID."
                )
            operations.append(UpdateAsset(asset=asset))
        else:
            operations.append(Register(asset=asset))
        generated.extend(own_asset(ctx, asset))
    return operations, generated


def font_file_token(ctx, *names: str) -> str | None:
    for name in ("type.font_file", *names):
        value = ctx.token(name, None)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise ValueError(f"Token {name} must be a project-relative font file path")
        root = Path(ctx.root).resolve()
        path = (root / value).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"Token {name} must name an existing font file inside the project")
        return value
    return None


def _wrap_weight(text: str) -> float:
    total = 0.0
    for ch in text:
        weight = unicodedata.east_asian_width(ch)
        if weight in ("W", "F"):
            total += 1.0
        elif ch in "ilI.,'`|! ":
            total += 0.28
        elif ch in "mwMW@":
            total += 0.88
        elif ch.isupper():
            total += 0.68
        else:
            total += 0.55
    return total


def wrap_card_text(
    ctx,
    text: str,
    *,
    box_width: float,
    padding: float,
    size: float,
) -> str:
    min_dim = min(ctx.sequence.width, ctx.sequence.height)
    available = box_width * ctx.sequence.width - 2.0 * padding * min_dim
    font_pixels = max(1.0, size * min_dim)
    capacity = max(1.0, available / (font_pixels * 0.55))
    lines = []
    for paragraph in str(text).split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        tokens = re.findall(r"\s+|[⺀-鿿豈-﫿＀-￯]|[^\s⺀-鿿豈-﫿＀-￯]+", paragraph)
        current = ""
        for token in tokens:
            if token.isspace():
                if current:
                    current += " "
                continue
            trial = current + token
            if _wrap_weight(trial) <= capacity or not current:
                if _wrap_weight(trial) <= capacity:
                    current = trial
                    continue
                # A single token is wider than the line: split by characters.
                piece = ""
                for ch in token:
                    if piece and _wrap_weight(piece + ch) > capacity:
                        lines.append(piece)
                        piece = ch
                    else:
                        piece += ch
                current = piece
                continue
            lines.append(current.rstrip())
            current = token
        if current.strip():
            lines.append(current.rstrip())
    return "\n".join(lines) if lines else ""


def add_card_lines(
    ctx,
    card_lines: list[tuple[str, dict]],
    *,
    box: tuple[float, float, float, float],
    padding: float,
    font_file: str | None = None,
) -> tuple[CardText, ...]:
    lines = []
    for raw, options in card_lines:
        if not raw:
            continue
        size = float(options.get("size", 0.06))
        wrapped = wrap_card_text(
            ctx, raw, box_width=box[2], padding=padding, size=size
        )
        lines.append(
            CardText(
                text=wrapped,
                size=size,
                color=options.get("color", "#FFFFFF"),
                weight=options.get("weight", "regular"),
                align=options.get("align", "left"),
                leading=options.get("leading", 1.2),
                font_file=options.get("font_file", font_file),
            )
        )
    return tuple(lines)


def token_text(ctx, name: str, default: str, *aliases: str) -> str:
    value = ctx.token(name, default, *aliases)
    if not isinstance(value, str):
        raise ValueError(f"Token {name} must be a string")
    return value


def token_number(
    ctx,
    name: str,
    default: float,
    low: float,
    high: float,
    *,
    integer: bool = False,
    aliases: tuple[str, ...] = (),
) -> float | int:
    value = ctx.token(name, default, *aliases)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Token {name} must be a number")
    if not math.isfinite(float(value)) or not low <= float(value) <= high:
        raise ValueError(f"Token {name} must lie between {low} and {high}")
    if integer:
        if int(value) != value:
            raise ValueError(f"Token {name} must be an integer")
        return int(value)
    return float(value)


def token_bool(ctx, name: str, default: bool, *aliases: str) -> bool:
    value = ctx.token(name, default, *aliases)
    if not isinstance(value, bool):
        raise ValueError(f"Token {name} must be a boolean")
    return value


def caption_style_from_tokens(
    ctx,
    name: str,
    *,
    role: str = "primary",
    alignment: int = 2,
    margin: int = 28,
    margin_x: int = 0,
    size: int = 48,
    box: bool = False,
) -> Style:
    color = token_text(
        ctx, f"caption.{role}_color", "#FFFFFF", "brand.primary", "color.caption"
    )
    font = token_text(
        ctx,
        f"caption.{role}_font",
        "DejaVu Sans",
        "type.caption_font",
        "type.font",
    )
    outline_color = token_text(
        ctx, "caption.outline_color", "#000000", "brand.background"
    )
    if role == "secondary":
        color = token_text(
            ctx,
            "caption.secondary_color",
            color,
            "brand.secondary",
        )
        font = token_text(
            ctx,
            "caption.secondary_font",
            font,
            "type.secondary_caption_font",
        )
    size_value = int(
        token_number(
            ctx,
            f"caption.{role}_size",
            size,
            1,
            2048,
            integer=True,
        )
    )
    margin_value = int(
        token_number(
            ctx,
            f"caption.{role}_margin",
            margin,
            4,
            10000,
            integer=True,
        )
    )
    bold = token_bool(ctx, f"caption.{role}_bold", False)
    outline = float(
        token_number(ctx, "caption.outline_width", 2.0, 0.0, 30.0)
    )
    shadow = float(token_number(ctx, "caption.shadow", 0.0, 0.0, 100.0))
    shadow_color = token_text(ctx, "caption.shadow_color", "#00000080")
    style = Style(
        name=name,
        font=font,
        size=size_value,
        color=color,
        bold=bold,
        outline_color=outline_color,
        shadow=shadow,
        shadow_color=shadow_color,
        alignment=alignment,
        margin=margin_value,
        margin_x=margin_x,
        outline=outline,
        box=box,
    )
    return style


def ensure_unique_style_name(requested: str, existing_names: set[str], owned: set[str]) -> str:
    if requested not in existing_names or requested in owned:
        return requested
    raise ValueError(
        f"Caption style {requested} already exists and is not owned by this component; "
        "choose another style name or existing instance"
    )


def cue_style_names(ctx) -> set[str]:
    seq = ctx.sequence
    names = {style.name for style in seq.styles}
    for owned in ctx.existing.fields if ctx.existing is not None else ():
        tokens = owned.path.split("/")
        if (
            len(tokens) >= 5
            and tokens[0] == "sequences"
            and tokens[1] == seq.id
            and tokens[2] == "styles"
        ):
            names.add(tokens[3])
    return names


def cut_transition_plan(
    ctx,
    *,
    kind: str,
    frames: int,
    ease="linear",
    blend: str = "display",
    direction: str = "left-to-right",
    color: str = "#000000",
    feather: float = 0.0,
    motion_blur: float = 0.0,
    allow_shorter: bool = True,
):
    seq = ctx.sequence
    tracks = [track for track in ctx.tracks() if track.kind == "video"]
    if not tracks:
        raise ValueError(f"{ctx.manifest.id} requires at least one selected video track")
    selected_pairs = ctx.clips(kind="video", tracks=tracks)
    cuts = []
    if ctx.selection.clips:
        seen: set[tuple[str, str]] = set()
        for track, clip in selected_pairs:
            clips = list(track.clips)
            index = next(i for i, item in enumerate(clips) if item.id == clip.id)
            incoming = None
            if index > 0 and clips[index - 1].span.end == clip.span.start:
                incoming = clips[index]
            elif index + 1 < len(clips) and clip.span.end == clips[index + 1].span.start:
                incoming = clips[index + 1]
            else:
                raise ValueError(f"Selected clip {clip.id} has no adjacent cut")
            key = (track.id, incoming.id)
            if key in seen:
                continue
            seen.add(key)
            cuts.append((track, incoming))
    else:
        for track in tracks:
            clips = list(track.clips)
            for prev, incoming in zip(clips, clips[1:], strict=False):
                if prev.span.end != incoming.span.start:
                    continue
                cut = incoming.span.start
                if ctx.window is not None and not (ctx.window.start < cut < ctx.window.end):
                    continue
                cuts.append((track, incoming))
    operations = []
    generated = []
    affected = []
    hints = []
    metadata_cuts = []
    requested = frames
    if requested < 1:
        raise ValueError(f"{ctx.manifest.id} requires at least one transition frame")

    def feasible(count, left_limit, right_limit, before, after):
        left = count // 2
        right = count - left
        return (
            left <= left_limit
            and right <= right_limit
            and left <= before
            and right <= after
        )

    for track, incoming in cuts:
        clips = list(track.clips)
        index = next(i for i, item in enumerate(clips) if item.id == incoming.id)
        prev = clips[index - 1]
        cut = incoming.span.start
        outgoing_avail = handle_availability(
            ctx.project, seq, prev, limit=max(requested, 1)
        )
        incoming_avail = handle_availability(
            ctx.project, seq, incoming, limit=max(requested, 1)
        )
        prev_transition_end = prev.span.start
        if prev.transition is not None:
            prev_transition_end = max(
                prev_transition_end,
                prev.span.start
                + prev.transition.frames
                - prev.transition.frames // 2,
            )
        left_limit = cut - max(prev.span.start, prev_transition_end)
        right_limit = incoming.span.end - cut
        before = incoming_avail["before"]
        after = outgoing_avail["after"]
        if prev.transition is not None and prev.transition.frames:
            left_limit = max(0, left_limit)
        best = None
        for count in range(requested, 0, -1):
            if feasible(count, left_limit, right_limit, before, after):
                best = count
                break
        if best is None:
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"No transition fits cut {incoming.id} on {track.id}; "
                        "source handles or clip durations are exhausted."
                    ),
                    commands=("query handles", "inspect peek"),
                    fallback=True,
                    details={
                        "track": track.id,
                        "clip": incoming.id,
                        "requested_frames": requested,
                        "available_before": before,
                        "available_after": after,
                        "suggested_frames": 0,
                    },
                )
            )
            metadata_cuts.append(
                {
                    "track": track.id,
                    "incoming": incoming.id,
                    "outgoing": prev.id,
                    "cut": cut,
                    "requested_frames": requested,
                    "applied_frames": 0,
                    "window": None,
                    "handles": {"before": before, "after": after},
                    "fallback": True,
                }
            )
            continue
        if best != requested:
            if not allow_shorter:
                hints.append(
                    InspectionHint(
                        kind="fallback",
                        reason=(
                            f"Cut {incoming.id} has handles for {best} frames, shorter than "
                            f"requested {requested} frames; run update with frames={best}."
                        ),
                        commands=("query handles",),
                        fallback=True,
                        details={
                            "track": track.id,
                            "clip": incoming.id,
                            "requested_frames": requested,
                            "suggested_frames": best,
                            "available_before": before,
                            "available_after": after,
                        },
                    )
                )
                metadata_cuts.append(
                    {
                        "track": track.id,
                        "incoming": incoming.id,
                        "outgoing": prev.id,
                        "cut": cut,
                        "requested_frames": requested,
                        "applied_frames": 0,
                        "window": None,
                        "handles": {"before": before, "after": after},
                        "fallback": True,
                    }
                )
                continue
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Only {best} frames of real overlap fit cut {incoming.id}; "
                        f"applying the shorter transition instead of {requested}."
                    ),
                    commands=("query handles", "inspect peel"),
                    fallback=True,
                    details={
                        "track": track.id,
                        "clip": incoming.id,
                        "requested_frames": requested,
                        "suggested_frames": best,
                        "available_before": before,
                        "available_after": after,
                    },
                )
            )
        left = best // 2
        right = best - left
        window = FrameRange(start=cut - left, end=cut + right)
        blocked = None
        for protection in seq.protected:
            if protection.tracks and track.id not in protection.tracks:
                continue
            if protection.span.intersect(window) is not None:
                blocked = protection.id
                break
        if blocked is not None:
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Skipped cut {incoming.id} because protected range {blocked} overlaps "
                        "the transition window."
                    ),
                    commands=("inspect plan",),
                    fallback=True,
                    details={"track": track.id, "clip": incoming.id, "protected": blocked},
                )
            )
            metadata_cuts.append(
                {
                    "track": track.id,
                    "incoming": incoming.id,
                    "outgoing": prev.id,
                    "cut": cut,
                    "requested_frames": requested,
                    "applied_frames": 0,
                    "window": None,
                    "handles": {"before": before, "after": after},
                    "fallback": True,
                }
            )
            continue
        transition = Transition(
            kind=kind,
            frames=best,
            ease=ease,
            blend=blend,
            direction=direction,
            color=color,
            feather=feather,
            motion_blur=motion_blur,
        )
        operations.append(
            Crossfade(
                sequence=seq.id,
                track=track.id,
                clip_id=incoming.id,
                value=transition,
            )
        )
        path = (
            f"sequences/{seq.id}/tracks/{track.id}/clips/{incoming.id}/transition"
        )
        generated.append(ctx.own(path, transition.model_dump(mode="json")))
        affected.append(window)
        metadata_cuts.append(
            {
                "track": track.id,
                "incoming": incoming.id,
                "outgoing": prev.id,
                "cut": cut,
                "requested_frames": requested,
                "applied_frames": best,
                "window": window.model_dump(mode="json"),
                "handles": {"before": before, "after": after},
                "fallback": False,
            }
        )
    if not cuts:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "No adjacent supported cuts matched the selection; select a cut clip, "
                    "narrow the range or check that clips are adjacent on a video track."
                ),
                commands=("query timeline", "inspect plan"),
                fallback=True,
            )
        )
    if affected:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Inspect both sides of each applied transition for continuity, "
                    "motion direction and handle quality."
                ),
                commands=("inspect sheet", "inspect plan"),
                range=FrameRange(
                    start=min(item.start for item in affected),
                    end=max(item.end for item in affected),
                ),
            )
        )
    metadata = {
        "transition_kind": kind,
        "requested_frames": requested,
        "transition_frames": requested,
        "cut_count": len(cuts),
        "applied_count": len(operations),
        "fallback": bool(cuts) and len(operations) != len(cuts),
        "cuts": metadata_cuts,
    }
    return {
        "operations": tuple(operations),
        "generated": tuple(generated),
        "affected": tuple(affected),
        "hints": tuple(hints),
        "metadata": metadata,
    }

def parse_track_points(ctx, clip: Clip, raw, label: str = "inputs.track"):
    """Parse manual clip-local normalized subject/region center keyframes."""
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{label} must be a non-empty list of tracking points")
    points = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{label}[{index}] must be an object")
        allowed = {"frame", "at", "x", "y", "center"}
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise ValueError(f"Unknown {label}[{index}] field: {unknown[0]}")
        if "frame" in item and "at" in item:
            raise ValueError(f"{label}[{index}] cannot set both frame and at")
        frame = item.get("frame", item.get("at"))
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise ValueError(f"{label}[{index}] frame must be an integer")
        if not 0 <= frame < clip.span.length:
            raise ValueError(
                f"{label}[{index}] frame must be clip-local inside 0..{clip.span.length - 1}"
            )
        if frame in seen:
            raise ValueError(f"{label} has duplicate frame {frame}")
        seen.add(frame)
        if "center" in item:
            center = item["center"]
            if "x" in item or "y" in item:
                raise ValueError(f"{label}[{index}] cannot mix center with x/y")
            if not isinstance(center, (list, tuple)) or len(center) != 2:
                raise ValueError(f"{label}[{index}] center must be [x, y]")
            x_value, y_value = center
        else:
            if "x" not in item or "y" not in item:
                raise ValueError(f"{label}[{index}] requires x and y or center [x, y]")
            x_value, y_value = item["x"], item["y"]
        if (
            isinstance(x_value, bool)
            or isinstance(y_value, bool)
            or not isinstance(x_value, (int, float))
            or not isinstance(y_value, (int, float))
        ):
            raise ValueError(f"{label}[{index}] coordinates must be numbers")
        x, y = float(x_value), float(y_value)
        if not all(math.isfinite(value) for value in (x, y)):
            raise ValueError(f"{label}[{index}] coordinates must be finite")
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(f"{label}[{index}] coordinates must be normalized in [0, 1]")
        points.append((frame, x, y))
    points.sort(key=lambda point: point[0])
    return points


def smooth_track_points(points, radius_frames: int):
    if radius_frames <= 0 or len(points) < 3:
        return list(points)
    smoothed = []
    for frame, _x, _y in points:
        total = 0.0
        sum_x = 0.0
        sum_y = 0.0
        for other_frame, other_x, other_y in points:
            distance = abs(other_frame - frame)
            if distance > radius_frames:
                continue
            weight = 1.0 / (1.0 + distance)
            total += weight
            sum_x += other_x * weight
            sum_y += other_y * weight
        smoothed.append((frame, sum_x / total, sum_y / total))
    return smoothed


def track_clip_centers(ctx, track, clip: Clip, region, step: int, weighting: str):
    from .tracking import track_region

    result = track_region(
        ctx.project,
        ctx.root,
        ctx.sequence.id,
        track.id,
        clip.id,
        tuple(region),
        start=clip.span.start,
        end=clip.span.end,
        step=step,
        weighting=weighting,
    )
    operations = result.get("operations") or []
    settings = operations[0].get("settings", {}) if operations else {}
    grouped = {}
    for key in settings.get("keys", []):
        channel = key.get("channel")
        if channel not in ("mask_x", "mask_y"):
            continue
        frame = int(key["frame"])
        grouped.setdefault(frame, {})[channel] = float(key["value"])
    points = sorted(
        (frame, values["mask_x"], values["mask_y"])
        for frame, values in grouped.items()
        if "mask_x" in values and "mask_y" in values
    )
    return points, result


CJK_RANGES = (
    (0x2E80, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFE30, 0xFE4F),
    (0xFF00, 0xFFEF),
    (0x20000, 0x2FA1F),
)


def is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(start <= code <= end for start, end in CJK_RANGES)


def caption_style_with_font(
    ctx,
    name: str,
    *,
    role: str,
    alignment: int,
    margin: int,
    size: int,
    box: bool,
    margin_x: int = 0,
) -> Style:
    style = caption_style_from_tokens(
        ctx,
        name,
        role=role,
        alignment=alignment,
        margin=margin,
        margin_x=margin_x,
        size=size,
        box=box,
    )
    font_file = font_file_token(ctx, f"caption.{role}_font_file")
    if font_file:
        style = Style.model_validate(
            {**style.model_dump(mode="json"), "font_file": font_file}
        )
    return style


def fit_card_lines(
    ctx,
    specs,
    box,
    padding,
    font_file,
    *,
    too_small_message: str,
    overflow_message: str,
):
    seq = ctx.sequence
    min_dim = min(seq.width, seq.height)
    available = box[3] * seq.height - 2.0 * padding * min_dim
    if available <= 0:
        raise ValueError(too_small_message)
    factor = 1.0
    for _ in range(10):
        adjusted = []
        for raw, options in specs:
            sized = dict(options)
            sized["size"] = round(float(options.get("size", 0.06)) * factor, 6)
            adjusted.append((raw, sized))
        lines = add_card_lines(
            ctx, adjusted, box=box, padding=padding, font_file=font_file
        )
        total = sum(
            len(line.text.split("\n")) * line.size * min_dim * line.leading
            for line in lines
        )
        if total <= available + 1e-6:
            return lines, factor
        ratio = available / total
        next_factor = max(0.1, min(factor * 0.92, factor * ratio * 0.98))
        if next_factor >= factor - 1e-4:
            break
        factor = next_factor
    raise ValueError(overflow_message)


def source_aspect(asset: Asset, seq) -> float:
    width, height = asset.info.width, asset.info.height
    if width and height and width > 0 and height > 0:
        if asset.info.rotation % 180 == 90:
            width, height = height, width
        return width / height
    aspect = asset.info.aspect
    if isinstance(aspect, str) and aspect:
        for separator in (":", "/"):
            if separator in aspect:
                left, _, right = aspect.partition(separator)
                try:
                    a, b = float(left), float(right)
                except ValueError:
                    break
                if a > 0 and b > 0:
                    return a / b
    return seq.width / seq.height


def box_quad(box):
    x, y, width, height = box
    return (
        (round(x, 6), round(y, 6)),
        (round(x + width, 6), round(y, 6)),
        (round(x + width, 6), round(y + height, 6)),
        (round(x, 6), round(y + height, 6)),
    )
