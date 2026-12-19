"""Build editable sample-timed gain keys for music ducking."""

from fractions import Fraction

from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Mixdown
from openscissors.sound import GainKey, Mix, duck_envelope, merge_gain_envelopes
from openscissors.timing import FrameRange


def _seconds(frame_start, frame_end, fps):
    return Fraction(frame_start) / fps, Fraction(frame_end) / fps


def _merge_regions(regions, max_gap=Fraction(0)):
    ordered = sorted(regions)
    merged = []
    for start, end in ordered:
        if merged and start - merged[-1][1] <= max_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _speech_regions(ctx, voice, music):
    params = ctx.params
    fps = ctx.sequence.fps
    if ctx.edit.speech_seconds:
        return (
            [(Fraction(start), Fraction(end)) for start, end in ctx.edit.speech_seconds],
            [],
            [],
            False,
        )
    report = ctx.observations(("speech", "word"), track_ids=[voice.id])
    rows = report["occurrences"]
    speech = [row for row in rows if row["kind"] == "speech"]
    words = [row for row in rows if row["kind"] == "word"]
    chosen = speech or words
    regions = []
    for row in chosen:
        if row["end"] is None:
            continue
        start, end = _seconds(row["start"], row["end"], fps)
        if end > start:
            regions.append((start, end))
    sources = [row["source"] for row in chosen]
    if not regions:
        for clip in voice.clips:
            if not clip.enabled:
                continue
            lo = max(clip.span.start, ctx.window.start if ctx.window else clip.span.start)
            hi = min(clip.span.end, ctx.window.end if ctx.window else clip.span.end)
            if lo < hi:
                regions.append((Fraction(lo) / fps, Fraction(hi) / fps))
        return regions, sources, report["stale"], True
    # Consecutive words are grouped into utterances; speech spans bridge tiny VAD gaps.
    gap = Fraction(params.hold_ms, 1000) if chosen is words else Fraction(1, 20)
    return _merge_regions(regions, gap), sources, report["stale"], False


def build(ctx):
    params = ctx.params
    voice = ctx.track_for_role("voice", "mic", "dialogue", "speech", kind="audio", required=False)
    music = ctx.track_for_role("music", "score", "bed", "background", kind="audio", required=False)
    audio = ctx.tracks(kind="audio")
    if voice is None and music is None:
        if len(audio) < 2:
            raise ValueError("audio.duck needs distinct voice and music audio tracks")
        voice, music = audio[0], audio[1]
    if voice is None:
        voice = next((track for track in audio if track.id != music.id), None)
        if voice is None:
            raise ValueError("audio.duck needs a distinct voice track")
    if music is None:
        music = next((track for track in audio if track.id != voice.id), None)
        if music is None:
            raise ValueError("audio.duck needs a distinct music track")
    if voice.id == music.id:
        raise ValueError("audio.duck needs distinct voice and music tracks")

    regions, sources, stale, fallback = _speech_regions(ctx, voice, music)
    duration = ctx.duration_seconds if ctx.sequence.duration_frames else None
    lead = params.lookahead_ms if params.lookahead_ms is not None else params.lead_ms
    envelope = duck_envelope(
        regions,
        lead_ms=lead,
        attack_ms=params.attack_ms,
        reduction_db=params.reduction_db,
        hold_ms=params.hold_ms,
        release_ms=params.release_ms,
        duration=duration,
        sample_rate=ctx.sequence.sample_rate,
    )
    path = f"sequences/{ctx.sequence.id}/tracks/{music.id}/mix/gain_keys"
    base_raw = ctx.original(path, []) or []
    base_keys = [GainKey.model_validate(item) for item in base_raw]
    combined = merge_gain_envelopes(base_keys, envelope.keys, ctx.sequence.sample_rate)
    new_mix = Mix.model_validate(
        {
            **music.mix.model_dump(mode="json"),
            "gain_keys": [key.model_dump(mode="json") for key in combined],
        }
    )
    operation = Mixdown(
        sequence=ctx.sequence.id,
        track=music.id,
        settings=new_mix,
        muted=music.muted,
        duck_by=music.duck_by,
    )

    affected = []
    if combined:
        fps = ctx.sequence.fps
        total = ctx.sequence.duration_frames
        start = max(0, min(total - 1 if total else 0, round(combined[0].at * fps)))
        end = max(start + 1, min(total if total else start + 1, round(combined[-1].at * fps)))
        if ctx.window:
            start = max(start, ctx.window.start)
            end = min(end, ctx.window.end)
        if end > start:
            affected.append(FrameRange(start=start, end=end))

    hints = []
    if fallback:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason="Speech observations were unavailable; the voice clip span was used as a conservative fallback.",
                commands=("observe query --timeline --kind speech",),
                fallback=True,
                details={"voice_track": voice.id, "regions": len(regions)},
            )
        )
    if envelope.missing_lead_in:
        hints.append(
            InspectionHint(
                kind="audio",
                reason="Speech starts inside the available lead-in window; the envelope was clamped at timeline zero.",
                commands=("inspect measure",),
                fallback=True,
                details={"missing_lead_in": True},
            )
        )
    if envelope.end_clamped:
        hints.append(
            InspectionHint(
                kind="audio",
                reason="Speech extends to the media end; the release is clamped at the timeline boundary.",
                commands=("inspect measure",),
            )
        )
    hints.append(
        InspectionHint(
            kind="alternative",
            reason="For live sidechain compression instead of baked gain keys, set the music track duck_by to the voice track.",
            commands=("inspect listen --solo " + music.id,),
            details={"duck_by": voice.id, "sidechain_reduction_db": params.reduction_db},
        )
    )
    if combined:
        hints.append(
            InspectionHint(
                kind="inspect",
                reason="Listen to the music bus in solo to check word endings and pumping.",
                commands=("inspect listen --solo " + music.id, "inspect measure"),
                range=affected[0] if affected else None,
            )
        )

    tasks = []
    if fallback:
        voice_assets = sorted({clip.asset for clip in voice.clips if clip.enabled})
        for asset in voice_assets:
            tasks.append(
                TaskRequest(
                    kind="analysis",
                    asset=asset,
                    stream="audio",
                    provider="vad",
                    description="Detect speech regions for ducking.",
                )
            )

    generated = [
        ctx.own(
            path,
            [key.model_dump(mode="json") for key in combined],
        )
    ]
    metadata = {
        "voice_track": voice.id,
        "music_track": music.id,
        "music_gain_keys": len(combined),
        "first_gain_db": combined[0].gain_db if combined else None,
        "ducked_gain_db": min((key.gain_db for key in combined), default=None),
        "speech_regions": [[str(a), str(b)] for a, b in regions],
        "sample_boundaries": list(envelope.boundaries),
        "missing_lead_in": envelope.missing_lead_in,
        "start_clamped": envelope.start_clamped,
        "end_clamped": envelope.end_clamped,
        "base_keys": len(base_keys),
        "fallback": fallback,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
