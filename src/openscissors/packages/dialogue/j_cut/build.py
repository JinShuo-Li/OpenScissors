"""Move audio cuts earlier than matching video cuts using real source handles."""

from openscissors.components import InspectionHint, Proposal, handle_availability
from openscissors.edit import Trim
from openscissors.model import Clip
from openscissors.timing import FrameRange


def _schedule_trims(seq, track, final_spans, current_clips):
    state = {clip.id: [clip.span.start, clip.span.end] for clip in current_clips}
    order = [clip.id for clip in current_clips]
    targets = {cid: list(span) for cid, span in state.items()}
    for cid, span in final_spans.items():
        if cid not in targets:
            raise ValueError(
                f"Audio clip {cid} referenced by this instance no longer exists; detach it first"
            )
        targets[cid] = [int(span[0]), int(span[1])]
    pending = {cid for cid in targets if targets[cid] != state[cid]}
    operations = []
    changed = []
    while pending:
        progress = False
        for cid in order:
            if cid not in pending:
                continue
            start, end = targets[cid]
            if start < 0 or end <= start:
                raise ValueError(f"Audio cut would collapse clip {cid}")
            if any(
                other != cid
                and start < state[other][1]
                and state[other][0] < end
                for other in state
            ):
                continue
            operations.append(
                Trim(
                    sequence=seq.id,
                    track=track.id,
                    clip_id=cid,
                    span=FrameRange(start=start, end=end),
                )
            )
            state[cid] = [start, end]
            changed.append(cid)
            pending.remove(cid)
            progress = True
        if not progress:
            raise ValueError(
                "Could not move audio cuts to the requested positions without an overlap; "
                "detach the instance and apply again"
            )
    return operations, changed


def _tracks(ctx):
    roles = ctx.selection.roles
    video = None
    audio = None
    for role in ("video", "picture", "main"):
        if role in roles:
            video = ctx.track(roles[role], kind="video")
            break
    for role in ("audio", "sound", "dialogue", "mic"):
        if role in roles:
            audio = ctx.track(roles[role], kind="audio")
            break
    if video is None:
        candidates = ctx.tracks(kind="video")
        if len(candidates) == 1:
            video = candidates[0]
    if audio is None:
        candidates = ctx.tracks(kind="audio")
        if len(candidates) == 1:
            audio = candidates[0]
    if video is None or audio is None:
        raise ValueError(
            "dialogue.j_cut requires one selected video track and one selected audio track "
            "(use roles video/audio or select both tracks)"
        )
    return video, audio


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    video, audio = _tracks(ctx)
    existing_meta = ctx.existing.metadata if ctx.existing is not None else {}
    baseline_raw = existing_meta.get("baseline_clips") if ctx.existing is not None else None
    if isinstance(baseline_raw, list):
        baseline_audio = [Clip.model_validate(item) for item in baseline_raw]
    else:
        baseline_audio = list(audio.clips)
    baseline_meta = [clip.model_dump(mode="json") for clip in baseline_audio]
    cuts = []
    clips = list(video.clips)
    for prev, incoming in zip(clips, clips[1:], strict=False):
        if prev.span.end != incoming.span.start:
            continue
        cut = incoming.span.start
        if ctx.window is not None and not (ctx.window.start < cut < ctx.window.end):
            continue
        cuts.append((prev, incoming, cut))
    if not cuts:
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=(
                InspectionHint(
                    kind="fallback",
                    reason="No adjacent video cuts were found inside the selection for the J-cut.",
                    commands=("query timeline", "inspect plan"),
                    fallback=True,
                ),
            ),
            metadata={
                "cut_count": 0,
                "applied_count": 0,
                "fallback": False,
                "cuts": [],
                "track": audio.id,
                "video_track": video.id,
                "baseline_clips": baseline_meta,
            },
        )
    current_clips = list(audio.clips)
    final_spans = {
        clip.id: [clip.span.start, clip.span.end] for clip in baseline_audio
    }
    applied = []
    hints = []
    skipped = 0
    request = params.frames
    for prev_video, next_video, cut in cuts:
        index = next(
            (
                i
                for i, clip in enumerate(baseline_audio)
                if clip.span.end == cut
            ),
            None,
        )
        if index is None or index + 1 >= len(baseline_audio) or baseline_audio[index + 1].span.start != cut:
            skipped += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=f"No matching adjacent audio cut exists at frame {cut} on {audio.id}; skipped.",
                    commands=("query timeline", "inspect plan"),
                    fallback=True,
                    details={"cut": cut, "video_track": video.id, "audio_track": audio.id},
                )
            )
            continue
        outgoing = baseline_audio[index]
        incoming = baseline_audio[index + 1]
        available = handle_availability(ctx.project, seq, incoming, limit=request)["before"]
        best = min(request, available, cut, max(0, outgoing.span.length - 1))
        if best < 1:
            skipped += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Incoming audio clip {incoming.id} has no usable pre-roll handle at "
                        f"cut {cut}; extend its source or choose another cut."
                    ),
                    commands=("query handles", "inspect plan"),
                    fallback=True,
                    details={"cut": cut, "clip": incoming.id, "available_before": available},
                )
            )
            continue
        if best < request and not params.allow_shorter:
            skipped += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Only {best} frames of pre-roll handle exist for {incoming.id}; "
                        f"requested {request}. Run update with frames={best} or enable allow_shorter."
                    ),
                    commands=("query handles",),
                    fallback=True,
                    details={"cut": cut, "clip": incoming.id, "suggested_frames": best},
                )
            )
            continue
        window = FrameRange(start=cut - best, end=cut)
        blocked = None
        for protection in seq.protected:
            if protection.tracks and audio.id not in protection.tracks:
                continue
            if protection.span.intersect(window):
                blocked = protection.id
                break
        if blocked:
            skipped += 1
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=f"Skipped J-cut at frame {cut}: protected range {blocked} overlaps the audio lead.",
                    commands=("inspect plan",),
                    fallback=True,
                    details={"cut": cut, "protected": blocked},
                )
            )
            continue
        if best < request:
            hints.append(
                InspectionHint(
                    kind="fallback",
                    reason=(
                        f"Applied a {best}-frame J-cut instead of {request} because source handles "
                        f"are shorter at cut {cut}."
                    ),
                    commands=("query handles", "inspect listen"),
                    fallback=True,
                    details={"cut": cut, "suggested_frames": best},
                )
            )
        final_spans[outgoing.id][1] = cut - best
        final_spans[incoming.id][0] = cut - best
        applied.append(
            {
                "cut": cut,
                "outgoing": outgoing.id,
                "incoming": incoming.id,
                "frames": best,
                "audio_window": window.model_dump(mode="json"),
                "video_outgoing": prev_video.id,
                "video_incoming": next_video.id,
            }
        )
    if not applied:
        return Proposal(
            operations=(),
            generated=(),
            tasks=(),
            affected=(),
            hints=tuple(hints),
            metadata={
                "cut_count": len(cuts),
                "applied_count": 0,
                "skipped": skipped,
                "fallback": True,
                "cuts": [],
                "track": audio.id,
                "video_track": video.id,
                "baseline_clips": baseline_meta,
            },
        )
    operations, changed_ids = _schedule_trims(
        seq, audio, final_spans, current_clips
    )
    generated = []
    for clip_id in changed_ids:
        base = f"sequences/{seq.id}/tracks/{audio.id}/clips/{clip_id}"
        generated.extend(
            ctx.own(f"{base}/{key}", None) for key in Clip.model_fields
        )
    affected = [FrameRange(start=item["audio_window"]["start"], end=item["audio_window"]["end"]) for item in applied]
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Listen across each new audio lead for clean prelap and confirm picture cuts "
                "still land as intended; the outgoing video track is untouched."
            ),
            commands=("inspect listen", "inspect peek", "inspect plan"),
            range=FrameRange(start=min(item.start for item in affected), end=max(item.end for item in affected)),
        )
    )
    metadata = {
        "cut_count": len(cuts),
        "applied_count": len(applied),
        "skipped": skipped,
        "fallback": len(applied) != len(cuts),
        "cuts": applied,
        "track": audio.id,
        "video_track": video.id,
        "frames": params.frames,
        "requested_frames": params.frames,
        "applied_frames": [item["frames"] for item in applied],
        "changed_clips": changed_ids,
        "baseline_clips": baseline_meta,
    }
    return Proposal(
        operations=tuple(operations),
        generated=tuple(generated),
        tasks=(),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
