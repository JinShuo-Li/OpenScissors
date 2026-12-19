"""Create timed readout card clips from an explicit frame/value or frame/text series."""

import math
import re
from string import Formatter

from openscissors.component_support import (
    add_card_lines,
    asset_register_ops,
    ensure_overlay_track,
    font_file_token,
    parse_region,
    plan_overlay_clips,
    sanitize_id,
    token_text,
)
from openscissors.components import InspectionHint, Proposal
from openscissors.effects import Card, Picture
from openscissors.model import Asset, Clip
from openscissors.timing import FrameRange

ENTRY_FIELDS = {
    "frame",
    "at",
    "value",
    "text",
    "label",
    "prefix",
    "suffix",
    "unit",
    "decimals",
    "template",
}
OPTION_FIELDS = {"label", "prefix", "suffix", "unit", "decimals", "template"}
TEMPLATE_FIELDS = ("label", "value", "unit", "prefix", "suffix")


def _parse_frame(value, label):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer timeline frame")
    if value < 0:
        raise ValueError(f"{label} must not be negative")
    return value


def _parse_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number or text string")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    return value


def _parse_entry(data, label, *, frame=None):
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be an object")
    allowed = ENTRY_FIELDS if frame is None else ENTRY_FIELDS - {"frame", "at"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"Unknown {label} field: {unknown[0]}")
    if frame is None:
        has_frame = "frame" in data
        has_at = "at" in data
        if has_frame and has_at:
            raise ValueError(f"{label} cannot set both frame and at")
        if not has_frame and not has_at:
            raise ValueError(f"{label} requires frame or at")
        frame = _parse_frame(
            data.get("frame", data.get("at")), f"{label}.frame"
        )
    else:
        if "frame" in data or "at" in data:
            raise ValueError(f"{label} must not repeat frame or at")
    has_value = "value" in data
    has_text = "text" in data
    if has_value and has_text:
        raise ValueError(f"{label} cannot set both value and text")
    if not has_value and not has_text:
        raise ValueError(f"{label} requires value or text")
    entry = {"frame": frame}
    if has_value:
        entry["value"] = _parse_number(data["value"], f"{label}.value")
    else:
        if not isinstance(data["text"], str):
            raise ValueError(f"{label}.text must be a string")
        entry["text"] = data["text"]
    for key in ("label", "prefix", "suffix", "unit", "template"):
        if key in data:
            if not isinstance(data[key], str):
                raise ValueError(f"{label}.{key} must be a string")
            entry[key] = data[key]
    if "decimals" in data:
        decimals = data["decimals"]
        if (
            isinstance(decimals, bool)
            or not isinstance(decimals, int)
            or not 0 <= decimals <= 6
        ):
            raise ValueError(f"{label}.decimals must be an integer from 0 to 6")
        entry["decimals"] = decimals
    return entry


def _entry_from_payload(frame, payload, label):
    if isinstance(payload, dict):
        if "frame" in payload or "at" in payload:
            raise ValueError(f"{label} must not repeat frame or at")
        return _parse_entry(payload, label, frame=frame)
    if isinstance(payload, str):
        return _parse_entry({"text": payload}, label, frame=frame)
    return _parse_entry({"value": payload}, label, frame=frame)


def _parse_series_raw(raw):
    if isinstance(raw, list):
        if not raw:
            return []
        entries = []
        previous = None
        for index, item in enumerate(raw):
            label = f"inputs.series[{index}]"
            if isinstance(item, dict):
                entry = _parse_entry(item, label)
            elif isinstance(item, (list, tuple)):
                if len(item) != 2:
                    raise ValueError(
                        f"{label} shorthand must be a [frame, value_or_text] pair"
                    )
                frame = _parse_frame(item[0], f"{label}[0]")
                entry = _entry_from_payload(frame, item[1], label)
            else:
                raise ValueError(f"{label} must be an object or [frame, value_or_text] pair")
            if previous is not None and entry["frame"] <= previous:
                raise ValueError(
                    "inputs.series frames must be strictly increasing; "
                    f"frame {entry['frame']} follows {previous}"
                )
            previous = entry["frame"]
            entries.append(entry)
        return entries
    if isinstance(raw, dict):
        if not raw:
            return []
        items = []
        seen = {}
        for key, payload in raw.items():
            label = f"inputs.series[{key!r}]"
            if isinstance(key, bool):
                raise ValueError(f"{label} frame key must be a non-negative integer")
            if isinstance(key, int):
                frame = _parse_frame(key, f"inputs.series key {key!r}")
            elif isinstance(key, str):
                if not re.fullmatch(r"[0-9]+", key):
                    raise ValueError(
                        f"{label} frame key must be a non-negative integer string"
                    )
                frame = int(key)
            else:
                raise ValueError(f"{label} frame key must be a non-negative integer string")
            if frame in seen:
                raise ValueError(
                    "inputs.series frames must be strictly increasing; "
                    f"duplicate frame {frame}"
                )
            seen[frame] = key
            items.append((frame, _entry_from_payload(frame, payload, label)))
        items.sort(key=lambda pair: pair[0])
        return [entry for _frame, entry in items]
    raise ValueError("inputs.series must be a list of entries or a frame-keyed object")


def _format_readout(entry, params):
    label = entry.get("label", params.label)
    prefix = entry.get("prefix", params.prefix)
    suffix = entry.get("suffix", params.suffix)
    unit = entry.get("unit", params.unit)
    decimals = entry.get("decimals", params.decimals)
    template = entry.get("template", params.template)
    if "text" in entry:
        value = entry["text"]
    else:
        number = entry["value"]
        precision = int(decimals)
        value = f"{number:.{precision}f}"
    context = {
        "label": label,
        "value": value,
        "unit": unit,
        "prefix": prefix,
        "suffix": suffix,
    }
    if template:
        try:
            parsed = list(Formatter().parse(template))
        except ValueError as exc:
            raise ValueError(f"Readout template is invalid: {exc}") from None
        for _literal, field_name, _spec, _conversion in parsed:
            if field_name is None:
                continue
            if field_name not in TEMPLATE_FIELDS:
                raise ValueError(
                    f"Readout template references unknown field {{{field_name}}}; supported "
                    "fields are label, value, unit, prefix and suffix"
                )
        try:
            rendered = template.format_map(context)
        except (ValueError, KeyError, IndexError) as exc:
            raise ValueError(f"Readout template could not be formatted: {exc}") from None
    else:
        rendered = f"{prefix}{label}{value}{unit}{suffix}"
    if not rendered.strip():
        raise ValueError(
            f"data_overlay readout at frame {entry['frame']} rendered empty text; "
            "provide value/text or template content"
        )
    return rendered


def _load_series(ctx, metadata):
    if "series" in ctx.inputs:
        raw = ctx.inputs["series"]
        source = "inputs"
    elif ctx.existing is not None and isinstance(metadata.get("series"), list):
        raw = metadata["series"]
        source = "existing-instance"
    else:
        return [], "none"
    if raw is None:
        raise ValueError("inputs.series must be a list of entries or a frame-keyed object")
    return _parse_series_raw(raw), source


def _normalized_box(raw):
    bx, by, bw, bh = parse_region(raw, "box")
    if bx + bw > 1.0:
        bw = round(1.0 - bx, 6)
    if by + bh > 1.0:
        bh = round(1.0 - by, 6)
    if bw <= 0 or bh <= 0:
        raise ValueError("Readout card box must have positive width and height inside the frame")
    return (bx, by, bw, bh)


def _unique_clip_id(ctx, base, allowed_old, used):
    forbidden = set(used)
    for track in ctx.sequence.tracks:
        for clip in track.clips:
            if clip.id not in allowed_old:
                forbidden.add(clip.id)
    candidate = base
    index = 2
    while candidate in forbidden:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def _fallback(ctx, params, entries, source, *, missing_series):
    hints = (
        InspectionHint(
            kind="fallback",
            reason=(
                "No inputs.series values were available; no readout cards were created. Provide "
                "a frame/value or frame/text list or map."
                if missing_series
                else "inputs.series is empty; no readout cards were created. Provide at least "
                "one frame/value or frame/text entry."
            ),
            commands=("query timeline",),
            fallback=True,
            details={"series_source": source},
        ),
    )
    metadata = {
        "series": entries,
        "series_source": source,
        "event_count": 0,
        "readout_count": 0,
        "readouts": [],
        "clip_ids": [],
        "assets": [],
        "asset_count": 0,
        "track": None,
        "track_created": False,
        "hold_frames": params.hold_frames,
        "decimals": params.decimals,
        "template": params.template,
        "fallback": True,
        "missing_series": missing_series,
        "empty_series": not missing_series,
    }
    return Proposal(
        operations=(),
        generated=(),
        tasks=(),
        affected=(),
        hints=hints,
        metadata=metadata,
    )


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    metadata_in = ctx.existing.metadata if ctx.existing is not None else {}
    entries, series_source = _load_series(ctx, metadata_in)
    if not entries:
        missing = series_source == "none" or (
            series_source == "existing-instance"
            and bool(metadata_in.get("missing_series"))
        )
        return _fallback(ctx, params, entries, series_source, missing_series=missing)

    texts = [_format_readout(entry, params) for entry in entries]
    box = _normalized_box(params.box)
    if params.hold_frames:
        last_end = entries[-1]["frame"] + params.hold_frames
    else:
        timeline_end = ctx.window.end if ctx.window is not None else seq.duration_frames
        last_end = max(timeline_end, entries[-1]["frame"] + 1)
    spans = []
    for index, entry in enumerate(entries):
        start = entry["frame"]
        end = entries[index + 1]["frame"] if index + 1 < len(entries) else last_end
        if end <= start:
            raise ValueError(
                f"data_overlay produced a non-positive readout span at frame {start}; "
                "provide increasing frames or a positive hold_frames"
            )
        spans.append(FrameRange(start=start, end=end))

    font_file = font_file_token(ctx, "data.font_file")
    text_color = token_text(
        ctx,
        "data.text_color",
        params.text_color,
        "brand.primary",
        "caption.primary_color",
        "color.text",
    )
    fill = token_text(
        ctx,
        "data.fill",
        params.fill,
        "brand.background",
        "color.background",
        "caption.outline_color",
    )
    border = token_text(
        ctx,
        "data.border",
        params.border,
        "brand.secondary",
        "caption.secondary_color",
    )
    stem = sanitize_id(ctx.instance_id, "readout")
    card_index = {}
    assets = []
    asset_ids = []
    for text in texts:
        if text not in card_index:
            card_id = sanitize_id(f"{stem}-card-{len(assets) + 1}", "readout")
            lines = add_card_lines(
                ctx,
                [
                    (
                        text,
                        {
                            "size": params.font_size,
                            "color": text_color,
                            "weight": params.weight,
                            "align": params.align,
                            "leading": params.leading,
                        },
                    )
                ],
                box=box,
                padding=params.padding,
                font_file=font_file,
            )
            card = Card(
                box=box,
                radius=params.radius,
                fill=fill,
                border=border,
                border_width=params.border_width,
                padding=params.padding,
                lines=lines,
            )
            card_index[text] = len(assets)
            assets.append(Asset(id=card_id, kind="card", card=card))
        asset_ids.append(assets[card_index[text]].id)

    old_clip_ids = metadata_in.get("clip_ids")
    old_clip_ids = (
        [item for item in old_clip_ids if isinstance(item, str)]
        if isinstance(old_clip_ids, list)
        else []
    )
    allowed_old = set(old_clip_ids)
    used_ids = set()
    clips = []
    for index, (span, asset_id) in enumerate(zip(spans, asset_ids, strict=True)):
        clip_id = _unique_clip_id(
            ctx, f"{stem}-clip-{index + 1}", allowed_old, used_ids
        )
        used_ids.add(clip_id)
        clips.append(
            Clip(
                id=clip_id,
                asset=asset_id,
                span=span,
                picture=Picture(),
            )
        )

    asset_ops, asset_owned = asset_register_ops(ctx, assets)
    stored_track = (
        metadata_in.get("track")
        if ctx.existing is not None and isinstance(metadata_in.get("track"), str)
        else None
    )
    track_id, track_created, track_ops, track_owned = ensure_overlay_track(
        ctx,
        existing_track=stored_track,
        existing_track_created=bool(metadata_in.get("track_created", False)),
        role_names=("data", "readout", "overlay", "graphics", "titles"),
        default_track="DataOverlay",
    )
    clip_ops, clip_owned = plan_overlay_clips(
        ctx, track_id, clips, old_clip_ids=old_clip_ids
    )
    readouts = [
        {
            "frame": spans[index].start,
            "end": spans[index].end,
            "display": texts[index],
            "asset": asset_ids[index],
            "clip": clips[index].id,
        }
        for index in range(len(clips))
    ]
    affected = tuple(spans)
    hints = (
        InspectionHint(
            kind="inspect",
            reason=(
                "Peek at each readout boundary to confirm displayed values, rounding, units and "
                "card legibility; every readout is an ordinary card asset and editable clip."
            ),
            commands=("inspect peek", "inspect sheet", "inspect plan"),
            range=FrameRange(start=spans[0].start, end=spans[-1].end),
        ),
    )
    metadata = {
        "series": entries,
        "series_source": series_source,
        "event_count": len(entries),
        "readout_count": len(readouts),
        "readouts": readouts,
        "clip_ids": [clip.id for clip in clips],
        "assets": [asset.id for asset in assets],
        "asset_count": len(assets),
        "track": track_id,
        "track_created": track_created,
        "hold_frames": params.hold_frames,
        "decimals": params.decimals,
        "template": params.template,
        "fallback": False,
        "missing_series": False,
        "empty_series": False,
    }
    return Proposal(
        operations=tuple(asset_ops + track_ops + clip_ops),
        generated=tuple(asset_owned + track_owned + clip_owned),
        tasks=(),
        affected=affected,
        hints=hints,
        metadata=metadata,
    )
