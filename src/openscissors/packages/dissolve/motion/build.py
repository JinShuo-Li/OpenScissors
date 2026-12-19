"""Place editable dissolve transitions only where real source handles exist."""

from openscissors.components import InspectionHint, Proposal, handle_availability
from openscissors.edit import Crossfade
from openscissors.effects import Transition
from openscissors.timing import FrameRange


def _feasible(frames, left_limit, right_limit, before, after):
    left = frames // 2
    right = frames - left
    if left > left_limit or right > right_limit:
        return False
    if left > before or right > after:
        return False
    return True


def _transition_window(cut, frames):
    left = frames // 2
    right = frames - left
    return FrameRange(start=cut - left, end=cut + right)


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    tracks = [track for track in ctx.tracks() if track.kind == "video"]
    if not tracks:
        raise ValueError("dissolve.motion requires at least one selected video track")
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
    requested = params.frames
    if requested < 1:
        raise ValueError("dissolve.motion requires at least one frame")
    for track, incoming in cuts:
        clips = list(track.clips)
        index = next(i for i, item in enumerate(clips) if item.id == incoming.id)
        prev = clips[index - 1]
        cut = incoming.span.start
        outgoing_avail = handle_availability(ctx.project, seq, prev, limit=max(requested, 1))
        incoming_avail = handle_availability(ctx.project, seq, incoming, limit=max(requested, 1))
        prev_transition_end = prev.span.start
        if prev.transition is not None:
            prev_transition_end = max(
                prev_transition_end,
                prev.span.start + prev.transition.frames - prev.transition.frames // 2,
            )
        left_limit = cut - max(prev.span.start, prev_transition_end)
        right_limit = incoming.span.end - cut
        before = incoming_avail["before"]
        after = outgoing_avail["after"]
        if prev.transition is not None and prev.transition.frames:
            left_limit = max(0, left_limit)
        best = None
        for frames in range(requested, 0, -1):
            if _feasible(frames, left_limit, right_limit, before, after):
                best = frames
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
            if not params.allow_shorter:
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
        window = _transition_window(cut, best)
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
            kind="dissolve",
            frames=best,
            ease=params.ease,
            blend=params.blend,
            feather=params.feather,
        )
        operations.append(
            Crossfade(
                sequence=seq.id,
                track=track.id,
                clip_id=incoming.id,
                value=transition,
            )
        )
        path = f"sequences/{seq.id}/tracks/{track.id}/clips/{incoming.id}/transition"
        generated.append(ctx.own(path, transition.model_dump(mode="json")))
        affected.append(window)
        hints.append(
            InspectionHint(
                kind="inspect",
                reason=(
                    "Inspect both sides of the cut for doubled subjects, frozen handles or "
                    "unexpected motion; the master microphone audio remains continuous."
                ),
                commands=("inspect plan", "inspect sheet", "inspect peek"),
                range=window,
                details={"track": track.id, "incoming": incoming.id, "cut": cut},
            )
        )
        metadata_cuts.append(
            {
                "track": track.id,
                "incoming": incoming.id,
                "outgoing": prev.id,
                "cut": cut,
                "requested_frames": requested,
                "applied_frames": best,
                "window": {"start": window.start, "end": window.end},
                "handles": {"before": before, "after": after},
                "fallback": best != requested,
            }
        )
    if not cuts:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason="No adjacent cuts were found in the selected video tracks.",
                commands=("query handles",),
                fallback=True,
            )
        )
    metadata = {
        "cuts": metadata_cuts,
        "cut_count": len(cuts),
        "applied_cut_count": sum(1 for item in metadata_cuts if item["applied_frames"]),
        "transition_frames": sum(item["applied_frames"] for item in metadata_cuts),
        "cut_frames": [item["cut"] for item in metadata_cuts],
        "master_audio_continuous": True,
        "blend": params.blend,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
