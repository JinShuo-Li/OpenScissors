"""Roll video cuts to reachable action peaks using handles and motion energy."""


import numpy as np

from openscissors.component_support import decode_clip_frames
from openscissors.components import InspectionHint, Proposal, handle_availability
from openscissors.edit import Adjust
from openscissors.model import Clip
from openscissors.timing import FrameRange


def _parse_actions(ctx):
    for key in ("actions", "action_frames", "peaks"):
        if key not in ctx.inputs:
            continue
        raw = ctx.inputs[key]
        if not isinstance(raw, list):
            raise ValueError(f"inputs.{key} must be a list of timeline frames or {{at}} objects")
        frames = []
        for index, item in enumerate(raw):
            if isinstance(item, dict):
                allowed = {"at", "frame"}
                unknown = sorted(set(item) - allowed)
                if unknown:
                    raise ValueError(f"Unknown inputs.{key}[{index}] field: {unknown[0]}")
                if "at" in item and "frame" in item:
                    raise ValueError(f"inputs.{key}[{index}] cannot set both at and frame")
                value = item.get("at", item.get("frame"))
            else:
                value = item
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"inputs.{key}[{index}] must be an integer timeline frame")
            if value < 0:
                raise ValueError(f"inputs.{key}[{index}] must not be negative")
            frames.append(value)
        return sorted(set(frames))
    if ctx.existing is not None:
        stored = (ctx.existing.metadata or {}).get("action_peaks")
        if isinstance(stored, list):
            return [int(item) for item in stored]
    return None


def _diff(a, b):
    return float(np.mean(np.abs(a.astype(np.float32) - b.astype(np.float32))) / 255.0)


def _motion_choice(ctx, cut, outgoing, incoming, min_delta, max_delta):
    out_positions = list(range(cut + min_delta - 2, cut + max_delta))
    out_positions = [n for n in out_positions if n >= outgoing.span.start]
    in_positions = list(range(cut + min_delta, cut + max_delta + 2))
    out_frames = {
        n: frame
        for n, frame in zip(
            out_positions,
            decode_clip_frames(ctx, outgoing, out_positions),
            strict=True,
        )
    }
    in_frames = {
        n: frame
        for n, frame in zip(
            in_positions,
            decode_clip_frames(ctx, incoming, in_positions),
            strict=True,
        )
    }
    scores = []
    for delta in range(min_delta, max_delta + 1):
        position = cut + delta
        e_out = (
            _diff(out_frames[position - 2], out_frames[position - 1])
            if position - 2 in out_frames and position - 1 in out_frames
            else 0.0
        )
        e_in = (
            _diff(in_frames[position], in_frames[position + 1])
            if position in in_frames and position + 1 in in_frames
            else 0.0
        )
        cross = (
            _diff(out_frames[position - 1], in_frames[position])
            if position - 1 in out_frames and position in in_frames
            else 0.0
        )
        score = e_out + e_in - abs(cross - 0.5 * (e_out + e_in)) + 0.25 * cross
        scores.append((delta, score, e_out, e_in, cross))
    if not scores:
        return None
    best = max(scores, key=lambda item: (item[1], -abs(item[0]), -item[0]))
    mean = sum(item[1] for item in scores) / len(scores)
    confidence = 0.0
    if best[1] > 1e-12:
        confidence = max(0.0, min(1.0, (best[1] - mean) / (best[1] + abs(mean) + 1e-9)))
    return {
        "delta": best[0],
        "score": round(best[1], 6),
        "confidence": round(confidence, 4),
        "e_out": round(best[2], 6),
        "e_in": round(best[3], 6),
        "cross": round(best[4], 6),
    }


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    tracks = [track for track in ctx.tracks() if track.kind == "video"]
    if not tracks:
        raise ValueError("rhythm.action_match requires at least one selected video track")
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    stored_tracks = existing_meta.get("baseline_tracks") if ctx.existing is not None else None
    if not isinstance(stored_tracks, dict):
        stored_tracks = {}
    actions = _parse_actions(ctx)
    operations = []
    generated_paths = {}
    hints = []
    matched_entries = []
    cut_records = []
    baseline_tracks_out = dict(stored_tracks)
    action_meta = actions if actions is not None else (existing_meta.get("action_peaks") if isinstance(existing_meta.get("action_peaks"), list) else None)
    if actions is not None:
        action_meta = actions
    elif stored_tracks:
        stored_actions = existing_meta.get("action_peaks")
        action_meta = stored_actions if isinstance(stored_actions, list) else None
    total_cuts = 0
    matched_count = 0
    for track in tracks:
        raw_baseline = stored_tracks.get(track.id)
        if isinstance(raw_baseline, list):
            baseline_clips = [Clip.model_validate(item) for item in raw_baseline]
        else:
            baseline_clips = list(track.clips)
            baseline_tracks_out[track.id] = [
                clip.model_dump(mode="json") for clip in baseline_clips
            ]
        current_clips = list(track.clips)
        current_by_id = {clip.id: clip for clip in current_clips}
        selected_ids = set(ctx.selection.clips) if ctx.selection.clips else set()
        cuts = [
            (prev, incoming)
            for prev, incoming in zip(baseline_clips, baseline_clips[1:], strict=False)
            if prev.span.end == incoming.span.start
            and (not selected_ids or incoming.id in selected_ids or prev.id in selected_ids)
            and (
                ctx.window is None
                or ctx.window.start < incoming.span.start < ctx.window.end
            )
        ]
        for outgoing_base, incoming_base in cuts:
            total_cuts += 1
            cut = incoming_base.span.start
            record = {
                "track": track.id,
                "outgoing": outgoing_base.id,
                "incoming": incoming_base.id,
                "cut": cut,
                "delta": 0,
                "target_cut": cut,
                "move_frames": 0,
                "applied": False,
                "source": "actions" if action_meta is not None else "motion",
            }
            outgoing_now = current_by_id.get(outgoing_base.id)
            incoming_now = current_by_id.get(incoming_base.id)
            if outgoing_now is None or incoming_now is None:
                record["fallback_reason"] = "clip_missing"
                cut_records.append(record)
                hints.append(
                    InspectionHint(
                        kind="fallback",
                        reason=f"Skipped cut {incoming_base.id} on {track.id}: clip no longer exists; detach the instance first.",
                        commands=("query timeline",),
                        fallback=True,
                    )
                )
                continue
            current_cut = incoming_now.span.start
            if outgoing_now.span.end != current_cut:
                raise ValueError(
                    f"Clipped cut {outgoing_base.id}/{incoming_base.id} on {track.id} is no longer adjacent"
                )
            out_len = outgoing_base.span.length
            in_len = incoming_base.span.length
            out_after = handle_availability(
                ctx.project, seq, outgoing_base, limit=max(params.search_frames, 1)
            )["after"]
            in_before = handle_availability(
                ctx.project, seq, incoming_base, limit=max(params.search_frames, 1)
            )["before"]
            min_delta = -min(params.search_frames, in_before, out_len - 1)
            max_delta = min(params.search_frames, out_after, in_len - 1)
            min_delta = max(min_delta, -cut)
            if min_delta > max_delta:
                record["fallback_reason"] = "no_roll_range"
                cut_records.append(record)
                hints.append(
                    InspectionHint(
                        kind="fallback",
                        reason=f"No legal roll range exists for cut {incoming_base.id}.",
                        commands=("query handles",),
                        fallback=True,
                    )
                )
                continue
            chosen = None
            if action_meta is not None:
                best = None
                for peak in action_meta:
                    delta = peak - cut
                    if min_delta <= delta <= max_delta:
                        key = (abs(delta), delta)
                        if best is None or key < best[0]:
                            best = (key, delta)
                if best is not None:
                    delta = best[1]
                    chosen = {
                        "delta": delta,
                        "score": 1.0,
                        "confidence": 1.0,
                        "action_distance": 0,
                    }
                if chosen is None:
                    record["fallback_reason"] = "no_action_peak"
                    cut_records.append(record)
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=(
                                f"No requested action peak falls inside the reachable cut window "
                                f"{cut + min_delta}..{cut + max_delta} for {incoming_base.id}."
                            ),
                            commands=("query handles", "inspect plan"),
                            fallback=True,
                            details={"cut": cut, "min_delta": min_delta, "max_delta": max_delta},
                        )
                    )
                    continue
            else:
                chosen = _motion_choice(
                    ctx,
                    cut,
                    outgoing_base,
                    incoming_base,
                    min_delta,
                    max_delta,
                )
                if chosen is None or chosen["score"] < params.min_motion:
                    record["fallback_reason"] = "low_motion"
                    cut_records.append(record)
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=(
                                f"Skipped cut {incoming_base.id}: motion around the cut is below "
                                f"min_motion ({params.min_motion}). Supply action peaks or raise the search range."
                            ),
                            commands=("inspect sheet", "query handles"),
                            fallback=True,
                            details={"cut": cut, "min_motion": params.min_motion},
                        )
                    )
                    continue
            delta = chosen["delta"]
            target_cut = cut + delta
            move = target_cut - current_cut
            record.update(
                {
                    "delta": delta,
                    "target_cut": target_cut,
                    "move_frames": move,
                    "score": chosen.get("score"),
                    "confidence": chosen.get("confidence"),
                }
            )
            if move != 0:
                if track.locked:
                    record["fallback_reason"] = "locked_track"
                    cut_records.append(record)
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=f"Skipped cut {incoming_base.id}: track {track.id} is locked.",
                            commands=("inspect plan",),
                            fallback=True,
                        )
                    )
                    continue
                if outgoing_now.transition is not None or incoming_now.transition is not None:
                    record["fallback_reason"] = "transition_attached"
                    cut_records.append(record)
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=(
                                f"Skipped cut {incoming_base.id}: a transition is attached; "
                                "remove or detach the transition before rolling."
                            ),
                            commands=("inspect plan",),
                            fallback=True,
                        )
                    )
                    continue
                shift = FrameRange(start=min(cut, target_cut), end=max(cut, target_cut))
                blocked = None
                for protection in seq.protected:
                    if protection.tracks and track.id not in protection.tracks:
                        continue
                    if protection.span.intersect(shift) is not None:
                        blocked = protection.id
                        break
                if blocked is not None:
                    record["fallback_reason"] = "protected"
                    cut_records.append(record)
                    hints.append(
                        InspectionHint(
                            kind="fallback",
                            reason=(
                                f"Skipped cut {incoming_base.id}: protected range {blocked} "
                                "overlaps the requested roll."
                            ),
                            commands=("inspect plan",),
                            fallback=True,
                            details={"cut": cut, "protected": blocked},
                        )
                    )
                    continue
                operations.append(
                    Adjust(
                        op="roll",
                        sequence=seq.id,
                        track=track.id,
                        clip_id=outgoing_now.id,
                        frames=move,
                    )
                )
                record["applied"] = True
                for clip_id in (outgoing_now.id, incoming_now.id):
                    generated_paths[(track.id, clip_id)] = None
            else:
                record["aligned"] = True
            matched_count += 1
            matched_entries.append(
                {
                    "track": track.id,
                    "outgoing": outgoing_base.id,
                    "incoming": incoming_base.id,
                    "cut": cut,
                    "target_cut": target_cut,
                    "delta": delta,
                    "move_frames": move,
                    "applied": record["applied"],
                }
            )
            cut_records.append(record)
    generated = []
    owned_fields = (
        "span",
        "source_in",
        "rate",
        "end_rate",
        "anchor",
        "transition",
        "picture/keys",
    )
    for track_id, clip_id in generated_paths:
        prefix = f"sequences/{seq.id}/tracks/{track_id}/clips/{clip_id}"
        generated.extend(ctx.own(f"{prefix}/{field}", None) for field in owned_fields)
    if total_cuts == 0:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "No adjacent video cuts were found inside the selection; select a cut "
                    "clip or widen the timeline range."
                ),
                commands=("query timeline", "inspect plan"),
                fallback=True,
            )
        )
    elif matched_count:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Inspect the rolled cuts frame by frame and listen to the audio to confirm "
                    "the action peak and continuity land on the intended seam."
                ),
                commands=("inspect sheet", "inspect peek", "inspect plan"),
            )
        )
    affected = []
    for item in matched_entries:
        if item["applied"]:
            affected.append(
                FrameRange(
                    start=max(0, min(item["cut"], item["target_cut"]) - 1),
                    end=max(item["cut"], item["target_cut"]) + 2,
                )
            )
    metadata = {
        "cut_count": total_cuts,
        "matched_count": matched_count,
        "applied_count": len(operations),
        "fallback": bool(total_cuts) and matched_count != total_cuts,
        "cuts": cut_records,
        "matched_cuts": matched_entries,
        "action_peaks": action_meta,
        "source": "actions" if action_meta is not None else "motion",
        "search_frames": params.search_frames,
        "baseline_tracks": baseline_tracks_out,
    }
    # A zero-length affected list is fine; keep Proposal validation happy.
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
