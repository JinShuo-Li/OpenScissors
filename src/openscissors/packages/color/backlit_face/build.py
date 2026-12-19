"""Measure backlight on one clip and lift a dark subject with a local grade mask."""

import math

import numpy as np

from openscissors.component_support import (
    decode_clip_frames,
    parse_region,
    sample_frames,
    single_clip,
)
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Visual
from openscissors.effects import Grade, Mask

_EPS = 1e-9


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _parse_analysis(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError(
            "inputs.analysis must be an object with subject_luma and background_luma"
        )
    allowed = {"subject_luma", "background_luma", "subject_region"}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"Unknown inputs.analysis field: {unknown[0]}")
    parsed = {}
    for key in ("subject_luma", "background_luma"):
        if key not in value:
            raise ValueError(f"inputs.analysis requires {key}")
        raw = value[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"inputs.analysis.{key} must be a number between 0 and 1")
        number = float(raw)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise ValueError(f"inputs.analysis.{key} must be a finite value between 0 and 1")
        parsed[key] = round(number, 6)
    if "subject_region" in value:
        parsed["subject_region"] = parse_region(
            value["subject_region"], "inputs.analysis.subject_region"
        )
    return parsed


def _analysis_record(parsed: dict) -> dict:
    record = {
        "subject_luma": parsed["subject_luma"],
        "background_luma": parsed["background_luma"],
    }
    if "subject_region" in parsed:
        record["subject_region"] = list(parsed["subject_region"])
    return record


def _luma_stats(images, region, background_margin: float):
    if not images:
        raise ValueError("No frames were decoded for backlit face analysis")
    first = np.asarray(images[0])
    if first.ndim != 3 or first.shape[2] < 3:
        raise ValueError("Decoded frames for backlit face analysis must be RGB images")
    height, width = first.shape[:2]
    x, y, w, h = region
    left = min(width - 1, max(0, int(math.floor(x * width))))
    top = min(height - 1, max(0, int(math.floor(y * height))))
    right = min(width, max(left + 1, int(math.ceil((x + w) * width))))
    bottom = min(height, max(top + 1, int(math.ceil((y + h) * height))))
    ex0 = _clamp(x - background_margin, 0.0, 1.0)
    ey0 = _clamp(y - background_margin, 0.0, 1.0)
    ex1 = _clamp(x + w + background_margin, 0.0, 1.0)
    ey1 = _clamp(y + h + background_margin, 0.0, 1.0)
    bleft = min(width, max(0, int(math.floor(ex0 * width))))
    btop = min(height, max(0, int(math.floor(ey0 * height))))
    bright = min(width, max(0, int(math.ceil(ex1 * width))))
    bbottom = min(height, max(0, int(math.ceil(ey1 * height))))
    background_mask = np.ones((height, width), dtype=bool)
    if bleft < bright and btop < bbottom:
        background_mask[btop:bbottom, bleft:bright] = False
    if not background_mask.any():
        raise ValueError(
            "subject_box plus background_margin leaves no background pixels; "
            "reduce background_margin or shrink subject_box"
        )
    subject_sum = 0.0
    background_sum = 0.0
    subject_pixels = 0
    background_pixels = 0
    for image in images:
        frame = np.asarray(image)
        if frame.shape[:2] != (height, width):
            raise ValueError("Decoded frame dimensions changed during backlit analysis")
        rgb = frame[:, :, :3].astype(np.float64)
        luma = (
            rgb[:, :, 0] * 0.299 + rgb[:, :, 1] * 0.587 + rgb[:, :, 2] * 0.114
        ) / 255.0
        subject = luma[top:bottom, left:right]
        background = luma[background_mask]
        subject_sum += float(subject.sum())
        background_sum += float(background.sum())
        subject_pixels += int(subject.size)
        background_pixels += int(background.size)
    if subject_pixels == 0 or background_pixels == 0:
        raise ValueError("Backlit analysis found no subject or background pixels")
    return {
        "subject_luma": round(subject_sum / subject_pixels, 6),
        "background_luma": round(background_sum / background_pixels, 6),
        "subject_pixels": subject_pixels,
        "background_pixels": background_pixels,
        "frame_width": int(width),
        "frame_height": int(height),
    }


def _measure(ctx, clip, temporal, region, params):
    asset = ctx.project.asset(clip.asset)
    if clip.nested:
        raise ValueError(
            "color.backlit_face does not decode nested sequences; use an ordinary video clip"
        )
    frames = sample_frames(temporal, params.sample_frames)
    transform = {
        "asset": asset.id,
        "space": "sRGB display-encoded 8-bit full range",
        "transfer": "sRGB",
        "processing": "raw clip decode before picture grade",
    }
    if asset.kind == "media":
        transform.update(
            {
                "kind": "media",
                "path": asset.path,
                "rotation": int(asset.info.rotation),
            }
        )
        try:
            images = list(decode_clip_frames(ctx, clip, frames))
        except Exception as exc:
            return None, frames, transform, f"{type(exc).__name__}: {exc}"
    else:
        images = list(decode_clip_frames(ctx, clip, frames))
        transform.update({"kind": asset.kind, "rotation": 0})
    luma = _luma_stats(images, region, params.background_margin)
    transform.update(
        {
            "width": luma["frame_width"],
            "height": luma["frame_height"],
        }
    )
    stats = {
        "subject_luma": luma["subject_luma"],
        "background_luma": luma["background_luma"],
        "subject_pixels": luma["subject_pixels"],
        "background_pixels": luma["background_pixels"],
        "sampled_frames": len(frames),
    }
    return stats, frames, transform, None


def _mask_for_region(region, crop, feather: float):
    x, y, w, h = region
    left, top, right, bottom = (float(value) for value in crop)
    if (left, top, right, bottom) != (0.0, 0.0, 1.0, 1.0):
        ix0 = max(x, left)
        iy0 = max(y, top)
        ix1 = min(x + w, right)
        iy1 = min(y + h, bottom)
        if ix1 - ix0 <= _EPS or iy1 - iy0 <= _EPS:
            return None
        x = (ix0 - left) / (right - left)
        y = (iy0 - top) / (bottom - top)
        w = (ix1 - ix0) / (right - left)
        h = (iy1 - iy0) / (bottom - top)
    center_x = round(_clamp(x + w / 2.0, 0.0, 1.0), 6)
    center_y = round(_clamp(y + h / 2.0, 0.0, 1.0), 6)
    mask_width = round(_clamp(w, 0.0, 1.0), 6)
    mask_height = round(_clamp(h, 0.0, 1.0), 6)
    if mask_width <= 0.0 or mask_height <= 0.0:
        return None
    return Mask(
        shape="ellipse",
        x=center_x,
        y=center_y,
        width=mask_width,
        height=mask_height,
        feather=feather,
        invert=False,
        action="grade",
    )


def _metadata(
    entry: dict,
    params,
    *,
    region_source: str,
    analysis_input,
    region_input,
) -> dict:
    stats = entry["stats"]
    return {
        "target_count": 1,
        "applied_count": 1 if entry["applied"] else 0,
        "skipped_count": 0 if entry["applied"] else 1,
        "clip_ids": [entry["clip"]],
        "method": entry["method"],
        "measurement": entry["measurement"],
        "fallback": entry["fallback"],
        "mask_created": entry["mask_created"],
        "stats": stats,
        "correction": entry["correction"],
        "subject_region": list(entry["region"]),
        "subject_region_source": region_source,
        "provided_analysis_input": analysis_input,
        "subject_region_input": region_input,
        "reason": entry["reason"],
        "fallback_reason": entry["fallback_reason"],
        "error": entry["error"],
        "input_transform_space": (
            "provided normalized encoded luma"
            if entry["measurement"] == "provided_analysis"
            else "sRGB display-encoded 8-bit full range"
        ),
        "settings": {
            "target_gap_fraction": params.target_gap_fraction,
            "correction_strength": params.correction_strength,
            "gamma_weight": params.gamma_weight,
            "max_exposure_stops": params.max_exposure_stops,
            "min_backlight": params.min_backlight,
            "feather": params.feather,
            "background_margin": params.background_margin,
            "sample_frames": params.sample_frames,
        },
        "targets": [entry],
    }


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    track, clip = single_clip(
        ctx,
        roles=("subject", "face", "target", "clip"),
        input_key="clip",
        label="video clip",
        kind="video",
    )
    if ctx.window is not None:
        temporal = clip.span.intersect(ctx.window)
        if temporal is None:
            raise ValueError(
                f"Selected clip {clip.id} does not overlap the selection.range"
            )
    else:
        temporal = clip.span
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    inputs = ctx.inputs

    has_analysis_key = "analysis" in inputs
    if has_analysis_key:
        raw_analysis = inputs["analysis"]
        if raw_analysis is None:
            analysis = None
        else:
            analysis = _parse_analysis(raw_analysis)
    else:
        stored_analysis = existing_meta.get("provided_analysis_input")
        if stored_analysis is not None:
            analysis = _parse_analysis(stored_analysis)
        else:
            analysis = None
    analysis_input = _analysis_record(analysis) if analysis is not None else None

    if "subject_region" in inputs and "region" in inputs:
        raise ValueError("Provide inputs.subject_region or inputs.region, not both")
    explicit_region_present = False
    explicit_region_key = None
    explicit_region = None
    if "subject_region" in inputs:
        explicit_region_present = True
        explicit_region_key = "subject_region"
        raw_region = inputs["subject_region"]
    elif "region" in inputs:
        explicit_region_present = True
        explicit_region_key = "region"
        raw_region = inputs["region"]
    else:
        raw_region = None
    if explicit_region_present and raw_region is not None:
        explicit_region = parse_region(raw_region, f"inputs.{explicit_region_key}")

    region_input = None
    if explicit_region_present and explicit_region is not None:
        region = explicit_region
        region_source = f"inputs.{explicit_region_key}"
        region_input = list(region)
    elif explicit_region_present and explicit_region is None:
        if analysis is not None and "subject_region" in analysis:
            region = analysis["subject_region"]
            region_source = "analysis.subject_region"
        else:
            region = tuple(round(float(value), 6) for value in params.subject_box)
            region_source = "params.subject_box"
    elif isinstance(existing_meta.get("subject_region_input"), list):
        region = parse_region(
            existing_meta["subject_region_input"], "stored subject_region"
        )
        region_source = "stored_input"
        region_input = list(region)
    elif analysis is not None and "subject_region" in analysis:
        region = analysis["subject_region"]
        region_source = "analysis.subject_region"
    else:
        region = tuple(round(float(value), 6) for value in params.subject_box)
        region_source = "params.subject_box"

    clip_prefix = f"sequences/{seq.id}/tracks/{track.id}/clips/{clip.id}"
    picture_prefix = clip_prefix + "/picture"
    grade_prefix = picture_prefix + "/grade"
    mask_path = picture_prefix + "/mask"

    entry = {
        "clip": clip.id,
        "track": track.id,
        "asset": clip.asset,
        "temporal_range": temporal.model_dump(mode="json"),
        "region": list(region),
        "region_source": region_source,
        "frames": [],
        "measurement": "provided_analysis" if analysis is not None else "sampled_frames",
        "input_transform": {},
        "stats": {
            "subject_luma": None,
            "background_luma": None,
            "gap": None,
            "desired_luma": None,
            "ratio": None,
        },
        "method": "none",
        "applied": False,
        "fallback": True,
        "fallback_reason": None,
        "reason": None,
        "error": None,
        "correction": None,
        "mask": None,
        "mask_created": False,
        "final": None,
    }

    def skip_proposal(*, reason: str, message: str, tasks=(), details=None):
        entry["method"] = "none"
        entry["applied"] = False
        entry["fallback"] = True
        entry["reason"] = reason
        metadata = _metadata(
            entry,
            params,
            region_source=region_source,
            analysis_input=analysis_input,
            region_input=region_input,
        )
        hint_details = {
            "clip": clip.id,
            "reason": reason,
            "stats": entry["stats"],
            "region": list(region),
        }
        if details:
            hint_details.update(details)
        hint = InspectionHint(
            kind="fallback",
            reason=message,
            commands=("inspect plan", "inspect scopes", "inspect peek"),
            fallback=True,
            range=clip.span,
            details=hint_details,
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=tuple(tasks),
            affected=(),
            hints=(hint,),
            metadata=metadata,
        )

    if analysis is not None:
        entry["measurement"] = "provided_analysis"
        entry["input_transform"] = {
            "asset": clip.asset,
            "kind": "provided_analysis",
            "space": "normalized encoded luma (0..1)",
            "transfer": "sRGB",
            "processing": "explicit inputs.analysis values; no frame decode",
        }
        entry["stats"].update(
            {
                "subject_luma": analysis["subject_luma"],
                "background_luma": analysis["background_luma"],
            }
        )
    else:
        stats, frames, transform, error = _measure(
            ctx, clip, temporal, region, params
        )
        entry["frames"] = list(frames)
        entry["input_transform"] = transform
        if error is not None:
            entry["error"] = error
            task = TaskRequest(
                kind="analysis",
                asset=clip.asset,
                stream="video",
                provider="raw-frame-statistics",
                description=(
                    "Measure subject and background luma for backlit face correction "
                    "once the clip media can be decoded."
                ),
            )
            return skip_proposal(
                reason="media_unavailable",
                message=(
                    f"Could not decode frames for clip {clip.id} ({error}); relink the "
                    "media or supply inputs.analysis with subject_luma and background_luma."
                ),
                tasks=(task,),
                details={"asset": clip.asset, "error": error},
            )
        entry["stats"].update(stats)

    subject_luma = float(entry["stats"]["subject_luma"])
    background_luma = float(entry["stats"]["background_luma"])
    gap = round(background_luma - subject_luma, 6)
    entry["stats"]["gap"] = gap
    if gap + _EPS < params.min_backlight or gap <= 0.0:
        return skip_proposal(
            reason="no_backlight",
            message=(
                f"Clip {clip.id} is not backlit: background luma {background_luma:.3f} "
                f"minus subject luma {subject_luma:.3f} is {gap:.3f}, below "
                f"min_backlight {params.min_backlight:.3f}. No correction applied."
            ),
        )
    if subject_luma <= 1e-6:
        return skip_proposal(
            reason="subject_too_dark",
            message=(
                f"Subject region on clip {clip.id} is black or clipped; choose a "
                "brighter subject_box or supply analysis for the face region."
            ),
        )
    desired = round(
        _clamp(
            subject_luma + gap * params.target_gap_fraction,
            0.0,
            0.98,
        ),
        6,
    )
    if desired <= subject_luma + _EPS:
        return skip_proposal(
            reason="no_correction",
            message=(
                f"Backlit measurement on clip {clip.id} produces no positive lift; "
                "increase target_gap_fraction."
            ),
        )
    ratio = desired / subject_luma
    raw_stops = math.log2(ratio) * params.correction_strength
    stops = min(raw_stops, params.max_exposure_stops)
    stops_clamped = stops < raw_stops - _EPS
    gamma_steps = stops * params.gamma_weight
    exposure_steps = stops - gamma_steps
    gamma_factor = 2.0 ** gamma_steps
    entry["stats"]["desired_luma"] = desired
    entry["stats"]["ratio"] = round(ratio, 6)

    raw_exposure = ctx.original(grade_prefix + "/exposure", None)
    base_exposure = float(
        clip.picture.grade.exposure if raw_exposure is None else raw_exposure
    )
    raw_gamma = ctx.original(grade_prefix + "/gamma", None)
    if raw_gamma is None:
        raw_gamma = list(clip.picture.grade.gamma)
    if not isinstance(raw_gamma, (list, tuple)) or len(raw_gamma) != 3:
        raise ValueError(
            f"Stored grade gamma on clip {clip.id} is malformed; detach the instance first"
        )
    base_gamma = tuple(float(value) for value in raw_gamma)
    if not all(math.isfinite(value) and value > 0 for value in base_gamma):
        raise ValueError(f"Stored grade gamma on clip {clip.id} must be finite and positive")

    unclamped_exposure = base_exposure + exposure_steps
    bounded_exposure = _clamp(unclamped_exposure, -16.0, 16.0)
    exposure_clamped = abs(bounded_exposure - unclamped_exposure) > _EPS
    new_exposure = round(bounded_exposure, 6)
    new_gamma_values = []
    gamma_clamped = False
    for channel in base_gamma:
        value = channel * gamma_factor
        limited = _clamp(value, 0.05, 8.0)
        if abs(limited - value) > _EPS:
            gamma_clamped = True
        new_gamma_values.append(round(limited, 6))
    new_gamma = tuple(new_gamma_values)
    exposure_changed = abs(new_exposure - base_exposure) > _EPS
    gamma_changed = any(
        abs(new_value - base_value) > _EPS
        for new_value, base_value in zip(new_gamma, base_gamma, strict=False)
    )
    correction = {
        "exposure_stops": round(exposure_steps, 6),
        "gamma_steps": round(gamma_steps, 6),
        "total_stops": round(stops, 6),
        "raw_stops": round(raw_stops, 6),
        "stops_clamped": stops_clamped,
        "gamma_factor": round(gamma_factor, 6),
        "base_exposure": round(base_exposure, 6),
        "base_gamma": [round(value, 6) for value in base_gamma],
        "exposure": new_exposure,
        "gamma": list(new_gamma),
        "exposure_clamped": exposure_clamped,
        "gamma_clamped": gamma_clamped,
    }
    entry["correction"] = correction
    if not exposure_changed and not gamma_changed:
        return skip_proposal(
            reason="clamped",
            message=(
                f"Backlit correction on clip {clip.id} hit exposure or gamma limits "
                "without changing the grade; reduce strength or reset the base grade."
            ),
        )

    existing_fields = ctx.existing.fields if ctx.existing is not None else ()
    mask_field = next((item for item in existing_fields if item.path == mask_path), None)
    current_mask = clip.picture.mask
    current_mask_doc = (
        current_mask.model_dump(mode="json") if current_mask is not None else None
    )
    owned_mask_current = mask_field is not None and current_mask_doc == mask_field.value
    mask_was_owned = mask_field is not None

    create_mask = False
    mask = None
    method = "local_mask"
    fallback_reason = None
    reason = None
    if current_mask is None:
        if mask_was_owned and not owned_mask_current:
            method = "global_existing_grade"
            fallback_reason = "mask_removed_override"
            reason = None
        else:
            has_grade_activity = clip.picture.grade != Grade() or any(
                key.channel in ("exposure", "saturation") for key in clip.picture.keys
            )
            if has_grade_activity:
                method = "global_existing_grade"
                fallback_reason = "existing_grade_preserved"
            else:
                candidate_mask = _mask_for_region(
                    region, clip.picture.crop, params.feather
                )
                if candidate_mask is None:
                    method = "global_existing_grade"
                    fallback_reason = "subject_outside_crop"
                else:
                    create_mask = True
                    mask = candidate_mask
    elif owned_mask_current:
        candidate_mask = _mask_for_region(region, clip.picture.crop, params.feather)
        if candidate_mask is None:
            method = "global_existing_grade"
            fallback_reason = "subject_outside_crop"
        else:
            create_mask = True
            mask = candidate_mask
    elif current_mask.action in ("clip", "blur"):
        method = "global_existing_mask"
        fallback_reason = "existing_mask_preserved"
    else:
        if mask_was_owned:
            method = "existing_grade_mask"
            fallback_reason = "mask_override"
        else:
            reason = "existing_grade_mask_conflict"
            message = (
                f"Clip {clip.id} already has a grade-action mask not owned by this "
                "component; remove it or detach the existing instance, or use a neutral "
                "clip so a local backlit mask can be added without altering existing "
                "mask rules."
            )
            return skip_proposal(reason=reason, message=message)

    new_grade = clip.picture.grade.model_copy(
        update={"exposure": new_exposure, "gamma": new_gamma}
    )
    picture_updates = {"grade": new_grade}
    if create_mask:
        picture_updates["mask"] = mask
    picture = clip.picture.model_copy(update=picture_updates)
    operation = Visual(
        sequence=seq.id,
        track=track.id,
        clip_id=clip.id,
        settings=picture,
    )
    generated = []
    if exposure_changed:
        generated.append(ctx.own(grade_prefix + "/exposure", new_exposure))
    if gamma_changed:
        generated.append(ctx.own(grade_prefix + "/gamma", list(new_gamma)))
    if create_mask:
        generated.append(ctx.own(mask_path, mask.model_dump(mode="json")))

    entry["method"] = method
    entry["applied"] = True
    entry["fallback"] = fallback_reason is not None
    entry["fallback_reason"] = fallback_reason
    entry["reason"] = reason
    entry["mask"] = mask.model_dump(mode="json") if create_mask else None
    entry["mask_created"] = create_mask
    entry["final"] = {
        "exposure": new_exposure,
        "gamma": list(new_gamma),
        "mask": mask.model_dump(mode="json") if create_mask else None,
    }

    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Compare the subject and background before and after the lift; check "
                "mask placement and feather, and tune gamma/exposure ownership per "
                "field if the face looks uneven."
            ),
            commands=("inspect compare", "inspect scopes", "inspect sheet", "inspect peek"),
            range=clip.span,
            details={
                "clip": clip.id,
                "method": method,
                "region": list(region),
                "mask_created": create_mask,
                "correction": correction,
            },
        )
    ]
    if fallback_reason is not None:
        if method == "global_existing_mask":
            message = (
                "Existing clip/blur mask rules were preserved; backlit exposure and "
                "gamma correction was applied across the clip instead of creating a "
                "local grade mask."
            )
            commands = ("inspect scopes", "inspect sheet", "inspect plan")
        elif method == "existing_grade_mask":
            message = (
                "A manually overridden grade mask was preserved; the correction was "
                "applied through that existing mask instead of replacing it."
            )
            commands = ("inspect peek", "inspect plan")
        elif fallback_reason == "subject_outside_crop":
            message = (
                "The subject_box does not overlap the visible crop, so no local mask "
                "could be placed; the correction was applied globally to preserve the "
                "existing crop and pixel fields."
            )
            commands = ("inspect peek", "inspect plan")
        elif fallback_reason == "mask_removed_override":
            message = (
                "The previously generated mask was manually removed; the removal was "
                "preserved and the correction was applied globally."
            )
            commands = ("inspect peek", "inspect plan")
        else:
            message = (
                "Existing global grade or exposure-key semantics were preserved; the "
                "backlit correction was applied globally instead of adding a new local "
                "mask that would change the rest of the clip."
            )
            commands = ("inspect scopes", "inspect sheet", "inspect plan")
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=message,
                commands=commands,
                fallback=True,
                range=clip.span,
                details={
                    "clip": clip.id,
                    "method": method,
                    "fallback_reason": fallback_reason,
                    "region": list(region),
                },
            )
        )
    metadata = _metadata(
        entry,
        params,
        region_source=region_source,
        analysis_input=analysis_input,
        region_input=region_input,
    )
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=(clip.span,),
        hints=tuple(hints),
        metadata=metadata,
    )
