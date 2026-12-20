"""Report which spans changed between two snapshots and what a preview costs."""

from pathlib import Path

from .model import Project
from .preview import (
    ENGINE_VERSION,
    FACTORS,
    PRIMARY_KINDS,
    FrameCache,
    audio_dependencies,
    compare_dependencies,
    region_dependencies,
    reuse_plan,
    sequence_dependencies,
    subtitle_dependencies,
    video_dependencies,
)
from .timing import FrameRange


def _merge(spans: list[dict]) -> list[dict]:
    merged = []
    for span in sorted(spans, key=lambda item: (item["start"], item["end"])):
        if merged and span["start"] <= merged[-1]["end"]:
            merged[-1]["end"] = max(merged[-1]["end"], span["end"])
        else:
            merged.append({"start": span["start"], "end": span["end"]})
    for span in merged:
        span["frames"] = span["end"] - span["start"]
    return merged


def _clip(span: FrameRange, window: FrameRange) -> FrameRange | None:
    return span.intersect(window)


def _cue_changes(before_seq, after_seq, window: FrameRange) -> dict:
    styles_changed = [s.model_dump(mode="json") for s in before_seq.styles] != [
        s.model_dump(mode="json") for s in after_seq.styles
    ]
    before = [(cue.model_dump_json(), cue) for cue in before_seq.cues]
    after = [(cue.model_dump_json(), cue) for cue in after_seq.cues]
    before_keys = {key for key, _ in before}
    after_keys = {key for key, _ in after}
    entries = []
    spans = []
    for key, cue in before:
        if key not in after_keys:
            span = _clip(cue.span, window)
            if span is not None:
                entries.append(
                    {"change": "removed", "span": span.model_dump(), "text": cue.text}
                )
                spans.append({"start": span.start, "end": span.end})
    for key, cue in after:
        if key not in before_keys:
            span = _clip(cue.span, window)
            if span is not None:
                entries.append(
                    {"change": "added", "span": span.model_dump(), "text": cue.text}
                )
                spans.append({"start": span.start, "end": span.end})
    if styles_changed:
        seen = set()
        for cue in (*before_seq.cues, *after_seq.cues):
            span = _clip(cue.span, window)
            if span is None:
                continue
            marker = (span.start, span.end)
            if marker in seen:
                continue
            seen.add(marker)
            entries.append(
                {"change": "style", "span": span.model_dump(), "text": cue.text}
            )
            spans.append({"start": span.start, "end": span.end})
    merged = _merge(spans)
    frames = sum(span["frames"] for span in merged)
    return {
        "changed": bool(entries),
        "styles_changed": styles_changed,
        "added": sum(entry["change"] == "added" for entry in entries),
        "removed": sum(entry["change"] == "removed" for entry in entries),
        "entries": entries,
        "changed_spans": merged,
        "changed_frames": frames,
    }


def _missing_message(item: dict) -> str:
    parts = [str(item.get("kind", "dependency"))]
    for key in ("asset", "path", "owner", "clip", "reason", "error"):
        if item.get(key) is not None:
            parts.append(f"{key}={item[key]}")
    return "missing dependency: " + " ".join(parts)


def _compact_dependencies(report: dict) -> dict:
    return {
        "digest": report["digest"],
        "engine_version": report["engine_version"],
        "window": report["window"],
        "kinds": {
            kind: {
                "key": report["kinds"][kind]["key"],
                "items": len(report["kinds"][kind]["items"]),
                "applies": report["kinds"][kind]["applies"],
            }
            for kind in PRIMARY_KINDS
        },
        "factors": report["factors"],
        "missing_assets": report["missing_assets"],
    }


def _segment_items(segments_plan: dict, sequence: str) -> tuple[list[dict], list[dict]]:
    before_items = []
    after_items = []
    for entry in segments_plan["segments"]:
        span = entry["span"]
        item_id = f"segment:{entry['index']}:{span['start']}-{span['end']}"
        after_items.append(
            {
                "id": item_id,
                "kind": "encoded_segments",
                "span": span,
                "native": entry["native"],
                "key": entry["key_after"],
                "sequence": sequence,
            }
        )
        if entry.get("key_before") is not None:
            before_items.append(
                {
                    "id": item_id,
                    "kind": "encoded_segments",
                    "span": span,
                    "native": entry["native"],
                    "key": entry["key_before"],
                    "sequence": sequence,
                }
            )
    return before_items, after_items


def change_report(
    before: Project,
    after: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
) -> dict:
    """Compare classified dependencies and report preview and delivery reuse."""
    root = Path(root)
    before_seq = before.sequence(sequence)
    after_seq = after.sequence(sequence)
    if not after_seq.duration_frames:
        raise ValueError("Cannot plan an empty sequence")
    resolved = (
        FrameRange.model_validate(window)
        if window is not None
        else FrameRange(start=0, end=after_seq.duration_frames)
    )
    if resolved.end > after_seq.duration_frames:
        raise ValueError("Window exceeds sequence duration")
    if resolved.start < 0:
        raise ValueError("Window must start at or after frame zero")
    step = max(1, round(after_seq.fps * 2))
    frame_cache = FrameCache(root)
    regions = []
    changed = []
    hit_regions = hit_frames = miss_regions = miss_frames = 0
    hit_bytes = 0
    for start in range(resolved.start // step * step, resolved.end, step):
        region = FrameRange(
            start=max(start, resolved.start), end=min(start + step, resolved.end)
        )
        deps_before = region_dependencies(
            before, before_seq, region, root, preview=True
        )
        deps_after = region_dependencies(
            after, after_seq, region, root, preview=True
        )
        before_digest = deps_before["digest"]
        after_digest = deps_after["digest"]
        differs = before_digest != after_digest
        lookup = frame_cache.lookup(after_digest)
        cached = bool(lookup["cached"])
        size = lookup["zip_bytes"] if cached else 0
        if cached:
            hit_regions += 1
            hit_frames += region.length
            hit_bytes += size
        else:
            miss_regions += 1
            miss_frames += region.length
        if differs:
            changed.append({"start": region.start, "end": region.end})
        diff = compare_dependencies(deps_before, deps_after)
        missing_here = deps_after.get("missing_assets", [])
        reasons = []
        if differs:
            reasons.extend(
                {"code": "dependency_changed", "message": text}
                for text in diff["explanation"]
            )
        elif not cached:
            if lookup["reason"] != "missing":
                reasons.append(
                    {"code": lookup["reason"], "message": lookup["message"]}
                )
            else:
                reasons.append(
                    {
                        "code": "cold_cache",
                        "message": "unchanged frame region is not in the preview cache",
                    }
                )
        for item in missing_here:
            reasons.append(
                {"code": "missing_asset", "message": _missing_message(item)}
            )
        if cached:
            if lookup["reason"] == "legacy_hit":
                code = "legacy_cache_hit"
                message = "frame region reused from cache without dependency metadata"
            else:
                code = "cache_hit"
                message = "frame region reused from content-addressed cache"
        elif lookup["reason"] != "missing":
            code = lookup["reason"]
            message = lookup["message"]
        elif missing_here:
            code = "missing_asset"
            message = (
                f"frame region has {len(missing_here)} missing dependency item(s); "
                "render required"
            )
        elif differs:
            changed_text = ", ".join(diff["changed_kinds"] or diff["changed_factors"])
            code = "dependency_changed"
            message = (
                f"frame region content changed ({changed_text}); render required"
            )
        else:
            code = "cold_cache"
            message = "frame region unchanged but not cached; render required"
        region_items = {
            kind: {
                "added": diff["changes"][kind]["added"],
                "removed": diff["changes"][kind]["removed"],
                "modified": diff["changes"][kind]["modified"],
            }
            for kind in PRIMARY_KINDS
            if diff["changes"][kind]["changed"]
        }
        regions.append(
            {
                "start": region.start,
                "end": region.end,
                "length": region.length,
                "changed": differs,
                "digest_before": before_digest,
                "digest_after": after_digest,
                "cached": cached,
                "cache_reason": lookup["reason"],
                "explanation": {
                    "code": code,
                    "message": message,
                    "changed_kinds": diff["changed_kinds"],
                    "changed_factors": diff["changed_factors"],
                    "reasons": reasons,
                    "missing_assets": missing_here,
                    "cache": {
                        "reason": lookup["reason"],
                        "message": lookup["message"],
                    },
                    "dependencies": {
                        "before_key": before_digest,
                        "after_key": after_digest,
                        "changed_kinds": diff["changed_kinds"],
                        "changed_factors": diff["changed_factors"],
                        "items": region_items,
                    },
                },
            }
        )
    changed_spans = _merge(changed)
    changed_frames = sum(span["frames"] for span in changed_spans)

    captions = _cue_changes(before_seq, after_seq, resolved)
    video_before = video_dependencies(
        before, before_seq, root, window=resolved, preview=True
    )
    video_after = video_dependencies(
        after, after_seq, root, window=resolved, preview=True
    )
    audio_before = audio_dependencies(
        before, before_seq, root, window=resolved, preview=False
    )
    audio_after = audio_dependencies(
        after, after_seq, root, window=resolved, preview=False
    )
    subs_before = subtitle_dependencies(
        before, before_seq, root, window=resolved
    )
    subs_after = subtitle_dependencies(after, after_seq, root, window=resolved)
    video_diff = compare_dependencies(video_before, video_after)
    audio_diff = compare_dependencies(audio_before, audio_after)
    subs_diff = compare_dependencies(subs_before, subs_after)
    audio_changed = bool(
        audio_before["digest"] != audio_after["digest"]
        or audio_diff["changed_kinds"]
        or audio_diff["changed_factors"]
    )
    audio_frames = resolved.length if audio_changed else 0
    audio_samples = (
        after_seq.sample_at(resolved.end) - after_seq.sample_at(resolved.start)
        if audio_changed
        else 0
    )
    subtitles_changed = bool(captions["changed"] or subs_diff["digest"]["changed"])
    caption_spans = captions["changed_spans"]
    if subtitles_changed and not captions["changed"]:
        extra = []
        for cue in (*before_seq.cues, *after_seq.cues):
            span = _clip(cue.span, resolved)
            if span is not None:
                extra.append({"start": span.start, "end": span.end})
        caption_spans = _merge(extra)
    visual = _merge(
        [
            *changed_spans,
            *[
                {"start": span["start"], "end": span["end"]}
                for span in caption_spans
            ],
        ]
    )
    visual_frames = sum(span["frames"] for span in visual)
    total = resolved.length

    segments_plan = reuse_plan(
        before,
        after,
        root,
        sequence=sequence,
        window=resolved,
    )
    before_segment_items, after_segment_items = _segment_items(
        segments_plan, sequence
    )
    deps_before = sequence_dependencies(
        before,
        sequence,
        root,
        window=resolved,
        preview=True,
        segment_keys=before_segment_items,
    )
    deps_after = sequence_dependencies(
        after,
        sequence,
        root,
        window=resolved,
        preview=True,
        segment_keys=after_segment_items,
    )
    dep_diff = compare_dependencies(deps_before, deps_after)

    if changed_frames == 0:
        picture_decision = "reuse"
        picture_explanation = (
            "picture regions unchanged; cached preview frames and prior picture "
            "render can be reused"
        )
    elif changed_frames < total:
        picture_decision = "partial"
        picture_explanation = (
            f"{changed_frames} of {total} picture frames changed; render only "
            "changed regions"
        )
    else:
        picture_decision = "render"
        picture_explanation = (
            f"all {total} picture frames changed; re-render picture"
        )
    if subtitles_changed and not changed_frames:
        picture_explanation += (
            "; caption overlay changed separately without touching source picture"
        )
    audio_decision = "reencode" if audio_changed else "reuse"
    if audio_changed:
        audio_kinds = audio_diff["changed_kinds"] or ["audio_inputs"]
        audio_explanation = (
            "audio re-encoded on the continuous clock: "
            + ", ".join(audio_kinds)
            + " changed"
        )
    else:
        audio_explanation = (
            "score/audio inputs unchanged; existing continuous mix can be reused"
        )
    subtitle_decision = "reencode" if subtitles_changed else "reuse"
    if subtitles_changed:
        subtitle_parts = []
        if captions["added"] or captions["removed"] or captions["styles_changed"]:
            if captions["added"]:
                subtitle_parts.append(f"{captions['added']} cue(s) added")
            if captions["removed"]:
                subtitle_parts.append(f"{captions['removed']} cue(s) removed")
            if captions["styles_changed"]:
                subtitle_parts.append("caption styles changed")
        elif subs_diff["changed_kinds"] or subs_diff["changed_factors"]:
            subtitle_parts.append(
                "subtitle dependencies changed: "
                + ", ".join(
                    subs_diff["changed_kinds"] or subs_diff["changed_factors"]
                )
            )
        if not subtitle_parts:
            subtitle_parts.append(
                "subtitle dependencies changed: "
                + ", ".join(
                    subs_diff["changed_kinds"] or subs_diff["changed_factors"]
                )
            )
        subtitle_explanation = "subtitles re-encoded: " + "; ".join(subtitle_parts)
    else:
        subtitle_explanation = "subtitles unchanged; existing caption layer can be reused"
    segment_summary = segments_plan["summary"]
    no_op = not bool(changed_frames or subtitles_changed or audio_changed)
    classes = {kind: kind in dep_diff["changed_kinds"] for kind in PRIMARY_KINDS}
    for factor in ("render_settings", "fonts", "time_mappings"):
        classes[factor] = factor in dep_diff["changed_factors"]
    reuse = {
        "no_op": no_op,
        "picture": {
            "decision": picture_decision,
            "reused_frames": total - changed_frames,
            "rendered_frames": changed_frames,
            "changed_spans": changed_spans,
            "changed_kinds": video_diff["changed_kinds"],
            "changed_factors": video_diff["changed_factors"],
            "explanation": picture_explanation,
        },
        "audio": {
            "decision": audio_decision,
            "reencode_frames": audio_frames,
            "reencode_samples": audio_samples,
            "changed_kinds": audio_diff["changed_kinds"],
            "changed_factors": audio_diff["changed_factors"],
            "explanation": audio_explanation,
        },
        "subtitles": {
            "decision": subtitle_decision,
            "changed": subtitles_changed,
            "changed_spans": caption_spans,
            "changed_kinds": subs_diff["changed_kinds"],
            "changed_factors": subs_diff["changed_factors"],
            "explanation": subtitle_explanation,
        },
        "segments": segment_summary,
        "classes": classes,
        "classes_explanation": dep_diff["explanation"],
        "explanation": [
            picture_explanation,
            audio_explanation,
            subtitle_explanation,
            segment_summary["explanation"],
            *dep_diff["explanation"],
        ],
    }
    dependencies_report = {
        "engine_version": ENGINE_VERSION,
        "before": _compact_dependencies(deps_before),
        "after": _compact_dependencies(deps_after),
        "changed": dep_diff["digest"]["changed"],
        "changed_kinds": dep_diff["changed_kinds"],
        "unchanged_kinds": dep_diff["unchanged_kinds"],
        "changed_factors": dep_diff["changed_factors"],
        "changes": {
            kind: {
                "changed": dep_diff["changes"][kind]["changed"],
                "added": dep_diff["changes"][kind]["added"],
                "removed": dep_diff["changes"][kind]["removed"],
                "modified": dep_diff["changes"][kind]["modified"],
            }
            for kind in PRIMARY_KINDS
        },
        "classes": {kind: dep_diff["changes"][kind]["changed"] for kind in PRIMARY_KINDS},
        "factor_classes": {
            factor: dep_diff["factor_changes"][factor]["changed"]
            for factor in FACTORS
        },
        "factor_changes": dep_diff["factor_changes"],
        "scopes": {
            "video": {
                "before": deps_before["scopes"]["video"]["digest"],
                "after": deps_after["scopes"]["video"]["digest"],
                "changed": video_diff["digest"]["changed"],
                "changed_kinds": video_diff["changed_kinds"],
                "changed_factors": video_diff["changed_factors"],
            },
            "audio": {
                "before": deps_before["scopes"]["audio"]["digest"],
                "after": deps_after["scopes"]["audio"]["digest"],
                "changed": audio_diff["digest"]["changed"],
                "changed_kinds": audio_diff["changed_kinds"],
                "changed_factors": audio_diff["changed_factors"],
            },
            "subtitles": {
                "before": deps_before["scopes"]["subtitles"]["digest"],
                "after": deps_after["scopes"]["subtitles"]["digest"],
                "changed": subs_diff["digest"]["changed"],
                "changed_kinds": subs_diff["changed_kinds"],
                "changed_factors": subs_diff["changed_factors"],
            },
        },
        "explanation": dep_diff["explanation"],
        "missing_assets": dep_diff["missing_assets"],
    }
    scenario = "no-op"
    if not no_op:
        if subtitles_changed and changed_frames == 0 and not audio_changed:
            scenario = "subtitles-only"
        elif audio_changed and changed_frames == 0 and not subtitles_changed:
            scenario = "audio-only"
        elif changed_frames and not audio_changed and not subtitles_changed:
            scenario = "picture-only"
        else:
            scenario = "mixed"
    return {
        "sequence": sequence,
        "window": {
            "start": resolved.start,
            "end": resolved.end,
            "frames": total,
            "seconds": float(total / after_seq.fps),
        },
        "fps": str(after_seq.fps),
        "step": step,
        "scenario": scenario,
        "regions": regions,
        "video": {
            "changed_spans": changed_spans,
            "changed_frames": changed_frames,
            "reuse": reuse["picture"],
            "explanation": picture_explanation,
            "cache": {
                "hit_regions": hit_regions,
                "miss_regions": miss_regions,
                "hit_frames": hit_frames,
                "miss_frames": miss_frames,
                "hit_bytes": hit_bytes,
            },
        },
        "captions": captions,
        "audio": {
            "changed": audio_changed,
            "reencode_frames": audio_frames,
            "reencode_samples": audio_samples,
        },
        "delivery": {
            "frames": total,
            "visual_changed_spans": visual,
            "visual_changed_frames": visual_frames,
            "visual_unchanged_frames": total - visual_frames,
            "requires_encode": bool(
                changed_frames or subtitles_changed or audio_changed
            ),
        },
        "dependencies": dependencies_report,
        "reuse": reuse,
        "segments": segments_plan,
        "changed": bool(changed_frames or subtitles_changed or audio_changed),
    }
