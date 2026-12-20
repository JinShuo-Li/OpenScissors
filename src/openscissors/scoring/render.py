"""Scoring render plans, offline rendering, stems and delivery manifests."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from .audio_io import (
    read_audio_file,
    sha256_bytes,
    sha256_file,
    write_audio_file,
)
from .clock import MusicalClock
from .instruments import (
    InstrumentEnvironment,
    InstrumentIndex,
    resolve_instruments,
)
from .midi import export_midi
from .mixer import MixResult, compute_pdc, mix_session
from .models import (
    BusSpec,
    Diagnostic,
    FrozenReference,
    HeldNote,
    InstrumentResolution,
    MixSession,
    Performance,
    RenderEvent,
    RenderPlan,
    RenderReport,
    Score,
    SeekState,
    StemPlan,
    Substitution,
    WorkerPlan,
    performance_digest,
    score_digest,
    validate_package_name,
)
from .musicxml import export_musicxml
from .performance import dynamic_velocity
from .synth import (
    DEFAULT_SAMPLE_RATE,
    synthesize_events,
    tuning_offset_cents,
)

__all__ = [
    "RenderResult",
    "build_render_plan",
    "default_mix_session",
    "default_stems",
    "export_delivery",
    "freeze_audio",
    "freeze_track_audio",
    "render_plan_audio",
    "render_plan_summary",
    "seek_state_at",
    "verify_frozen_reference",
]

_KIND_ORDER = {"note_off": 0, "pedal": 1, "control": 2, "bend": 3, "note_on": 4}
_TYPE_ORDER = {"frozen": 3, "fallback": 2, "engine": 1}


def default_mix_session(
    voice_ids: Sequence[str],
    *,
    session_id: str = "score-session",
    name: str = "Score mix",
    sequence: str = "main",
) -> MixSession:
    """Master bus plus one centered track bus per score voice."""
    buses: list[BusSpec] = [
        BusSpec(id="master", name="Master", kind="master", parent=None),
    ]
    for voice_id in voice_ids:
        buses.append(
            BusSpec(
                id=f"track-{voice_id}",
                name=voice_id,
                kind="track",
                parent="master",
                voice=voice_id,
            )
        )
    return MixSession(
        id=session_id,
        name=name,
        sequence=sequence,
        master="master",
        buses=tuple(buses),
    )


def default_stems(session: MixSession) -> tuple[StemPlan, ...]:
    returns = [bus for bus in session.buses if bus.kind == "return"]
    wet_bus = returns[0].id if returns else session.master
    return (
        StemPlan(
            id="stem-master",
            name="Master",
            kind="master",
            bus=session.master,
            description="Stereo master after master inserts and fader.",
        ),
        StemPlan(
            id="stem-dry",
            name="Dry",
            kind="dry",
            bus=session.master,
            description="Track paths and sends bypassing return processing.",
        ),
        StemPlan(
            id="stem-wet",
            name="Wet",
            kind="wet",
            bus=wet_bus,
            description="Return buses counted once, aligned with dry and master.",
        ),
    )


def _track_bus_for_voice(session: MixSession, voice_id: str) -> BusSpec | None:
    for bus in session.buses:
        if bus.kind == "track" and bus.voice == voice_id:
            return bus
    return None


def verify_frozen_reference(reference: FrozenReference) -> tuple[bool, str]:
    """Verify a frozen file exists and matches the declared checksum."""
    path = Path(reference.path)
    if not path.is_file():
        return False, f"Frozen file not found: {path}"
    digest = sha256_file(path)
    if digest != reference.checksum:
        return False, (
            f"Frozen checksum mismatch for {path}: expected {reference.checksum}, "
            f"found {digest}"
        )
    return True, "ok"


def freeze_audio(
    path: str | Path,
    audio: np.ndarray,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    format: str | None = None,
    kind: str = "stem",
    bus: str | None = None,
    instrument: str | None = None,
    note: str = "",
) -> FrozenReference:
    """Encode audio and return a verified frozen reference record."""
    target = Path(path)
    fmt = (format or target.suffix.lstrip(".") or "wav").lower()
    digest, _size = write_audio_file(target, audio, format=fmt, sample_rate=sample_rate)
    return FrozenReference(
        kind=kind,  # type: ignore[arg-type]
        path=str(target),
        checksum=digest,
        sample_rate=sample_rate,
        channels=2,
        format=fmt,
        instrument=instrument,  # type: ignore[arg-type]
        bus=bus,  # type: ignore[arg-type]
        note=note,
    )


def freeze_track_audio(
    path: str | Path,
    audio: np.ndarray,
    *,
    bus: str,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    format: str | None = None,
    instrument: str | None = None,
    note: str = "Playable frozen track stem.",
) -> FrozenReference:
    return freeze_audio(
        path,
        audio,
        sample_rate=sample_rate,
        format=format,
        kind="stem",
        bus=bus,
        instrument=instrument,
        note=note,
    )


def _performance_tuning(performance: Performance, voice_id: str):
    """Pick the latest applicable tuning (voice-specific before global)."""
    applicable = [
        tuning
        for tuning in performance.tunings
        if tuning.voice in (None, voice_id)
    ]
    if not applicable:
        return None
    voice_matches = [tuning for tuning in applicable if tuning.voice == voice_id]
    return voice_matches[-1] if voice_matches else applicable[-1]


def _instruction_mapping(
    resolution: InstrumentResolution,
    instruction: str,
) -> dict[str, object]:
    for item in resolution.instruction_map:
        if item.get("instruction") == instruction:
            return dict(item)
    return {
        "instruction": instruction,
        "available": False,
        "resolved_articulation": "sustain",
        "substituted": True,
        "substitute_for": instruction,
        "controls": {},
        "message": f"Unknown musical instruction {instruction}; using sustain",
    }


def _number(value: object, default: float = 1.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


@dataclass
class RenderResult:
    plan: RenderPlan
    mix: MixResult
    master: np.ndarray
    dry_stem: np.ndarray
    wet_stem: np.ndarray
    stats: dict[str, object]
    diagnostics: tuple[Diagnostic, ...] = ()
    frozen_used: tuple[str, ...] = ()

    @property
    def sample_rate(self) -> int:
        return self.plan.sample_rate

    @property
    def frames(self) -> int:
        return int(self.master.shape[0])

    def summary(self) -> dict[str, object]:
        return render_plan_summary(self)


def _event_diagnostics(
    diagnostics: list[Diagnostic],
    seen: set[tuple[str, str]],
    *,
    level: str,
    code: str,
    message: str,
    object_id: str = "",
    voice: str | None = None,
    instrument: str | None = None,
    details: dict[str, str] | None = None,
) -> None:
    key = (code, object_id or voice or "")
    if key in seen:
        return
    seen.add(key)
    diagnostics.append(
        Diagnostic(
            level=level,  # type: ignore[arg-type]
            code=code,
            message=message,
            object=object_id,
            voice=voice,  # type: ignore[arg-type]
            instrument=instrument,  # type: ignore[arg-type]
            details=details or {},
        )
    )


def _session_tails(session: MixSession, sample_rate: int) -> tuple[int, int]:
    reverb_tail = 0
    delay_tail = 0
    for bus in session.buses:
        for insert in bus.inserts:
            if not insert.enabled:
                continue
            if insert.kind == "reverb":
                tail = int(round(insert.rt60_s * sample_rate)) + int(
                    round(insert.pre_delay_ms / 1000.0 * sample_rate)
                )
                reverb_tail = max(reverb_tail, tail)
            elif insert.kind == "delay":
                delay_samples = max(1, int(round(insert.delay_ms / 1000.0 * sample_rate)))
                if insert.feedback > 0:
                    taps = min(
                        256,
                        int(math.ceil(math.log(0.01) / math.log(insert.feedback))),
                    )
                else:
                    taps = 1
                delay_tail = max(delay_tail, delay_samples * max(1, taps))
    return reverb_tail, delay_tail


def _voice_events(
    *,
    score: Score,
    performance: Performance,
    expansion_notes: Sequence,
    clock: MusicalClock,
    resolutions: Mapping[str, InstrumentResolution],
    end_sample: int,
    diagnostics: list[Diagnostic],
    seen: set[tuple[str, str]],
) -> list[tuple[RenderEvent, int]]:
    """Build unsorted event records with internal tie-breaking sequence."""
    perf_map = performance.note_map()
    raw: list[tuple[RenderEvent, int]] = []
    sequence = 0
    voices_by_id = {voice.id: voice for voice in score.voices}
    for note in expansion_notes:
        if note.is_rest or note.pitch is None:
            continue
        resolution = resolutions.get(note.voice)
        if resolution is None:
            continue
        perf_note = perf_map.get(note.source_note_id) or perf_map.get(note.id)
        timing_offset = perf_note.timing_offset if perf_note is not None else Fraction(0)
        onset_pos = note.onset + timing_offset
        if onset_pos < 0:
            _event_diagnostics(
                diagnostics,
                seen,
                level="warning",
                code="timing.negative-onset",
                message=(
                    f"Negative timing offset clamped to zero for note {note.source_note_id} "
                    f"in voice {note.voice}."
                ),
                object_id=f"{note.voice}:{note.source_note_id}",
                voice=note.voice,
            )
            onset_pos = Fraction(0)
        duration_ratio = perf_note.duration_ratio if perf_note is not None else 1.0
        base_duration = note.duration * Fraction(duration_ratio).limit_denominator(
            1_000_000
        )
        velocity = (
            perf_note.velocity
            if perf_note is not None and perf_note.velocity is not None
            else (
                note.velocity
                if note.velocity is not None
                else dynamic_velocity(score, note.voice, note.onset)
            )
        )
        requested: list[str] = []
        for articulation in note.articulations:
            if articulation not in requested:
                requested.append(articulation)
        if perf_note is not None:
            for articulation in perf_note.articulations:
                if articulation not in requested:
                    requested.append(articulation)
        instruction = requested[-1] if requested else "sustain"
        mapping = _instruction_mapping(resolution, instruction)
        resolved_articulation = str(mapping.get("resolved_articulation") or "sustain")
        controls = mapping.get("controls")
        control_map = controls if isinstance(controls, dict) else {}
        substituted = bool(mapping.get("substituted", not mapping.get("available", True)))
        if substituted:
            _event_diagnostics(
                diagnostics,
                seen,
                level="info",
                code="articulation.substituted",
                message=str(
                    mapping.get(
                        "message",
                        f"{instruction} is unavailable on {resolution.instrument}; "
                        f"using {resolved_articulation}",
                    )
                ),
                object_id=f"{note.voice}:{instruction}",
                voice=note.voice,
                instrument=resolution.instrument,
                details={
                    "instruction": instruction,
                    "resolved": resolved_articulation,
                },
            )
        duration_scale = _number(control_map.get("duration_scale", 1.0), 1.0)
        velocity_scale = _number(control_map.get("velocity_scale", 1.0), 1.0)
        overlap = _number(control_map.get("overlap_ratio", 0.0), 0.0)
        factor = max(duration_scale, 1.0 + overlap if overlap > 0 else duration_scale)
        if factor <= 0:
            factor = 1.0
        end_pos = onset_pos + base_duration * Fraction(factor).limit_denominator(
            1_000_000
        )
        if end_pos <= onset_pos:
            end_pos = onset_pos + Fraction(1, 1000)
        on_sample = clock.position_sample(onset_pos)
        off_sample = clock.position_sample(end_pos)
        if off_sample <= on_sample:
            off_sample = on_sample + 1
        if on_sample >= end_sample:
            continue
        scaled_velocity = int(round(float(velocity) * velocity_scale))
        scaled_velocity = max(1, min(127, scaled_velocity))
        manual = bool(
            note.manual
            or (perf_note is not None and perf_note.is_manual())
            or performance.is_hand_played(note.voice, note.onset)
        )
        vibrato_cents = None
        vibrato_rate = None
        vibrato_delay = 0.0
        if perf_note is not None and perf_note.vibrato is not None:
            vibrato_cents = perf_note.vibrato.depth_cents
            vibrato_rate = perf_note.vibrato.rate_hz
            vibrato_delay = float(perf_note.vibrato.delay)
        applied_tuning = _performance_tuning(performance, note.voice)
        tuning_cents = None
        if applied_tuning is not None:
            target = tuning_offset_cents(applied_tuning, note.pitch.midi)
            base = tuning_offset_cents(resolution.tuning, note.pitch.midi)
            tuning_cents = target - base
        note_on = RenderEvent(
            id=f"pending-{sequence + 1}",
            kind="note_on",
            voice=note.voice,
            at_sample=on_sample,
            source_position=onset_pos,
            note_id=note.id,
            source_note_id=note.source_note_id,
            midi=note.pitch.midi,
            velocity=scaled_velocity,
            articulation=resolved_articulation,
            substituted_from=instruction if substituted else None,
            manual_override=manual,
            vibrato_cents=vibrato_cents,
            vibrato_rate_hz=vibrato_rate,
            vibrato_delay_seconds=vibrato_delay,
            tuning_cents=tuning_cents,
        )
        sequence += 1
        raw.append((note_on, sequence))
        note_off = RenderEvent(
            id=f"pending-{sequence + 1}",
            kind="note_off",
            voice=note.voice,
            at_sample=min(off_sample, end_sample + 1),
            source_position=end_pos,
            note_id=note.id,
            source_note_id=note.source_note_id,
            midi=note.pitch.midi,
            articulation=resolved_articulation,
            substituted_from=instruction if substituted else None,
            manual_override=manual,
        )
        sequence += 1
        raw.append((note_off, sequence))

    # Performance controllers, with a score-dynamics fallback when absent.
    per_voice_controllers: dict[str, list[Any]] = {}
    for controller in performance.controllers:
        targets = (
            [controller.voice]
            if controller.voice is not None
            else [voice.id for voice in score.voices]
        )
        for voice_id in targets:
            if voice_id in voices_by_id:
                per_voice_controllers.setdefault(voice_id, []).append(controller)
    for voice in score.voices:
        controllers = per_voice_controllers.get(voice.id)
        if not controllers and score.dynamics:
            dynamics = sorted(
                (
                    dynamic
                    for dynamic in score.dynamics
                    if dynamic.voice in (None, voice.id)
                ),
                key=lambda item: (item.at, item.id),
            )
            if dynamics:
                fallback: list[Any] = []
                from .models import ControllerEvent

                for index, dynamic in enumerate(dynamics):
                    fallback.append(
                        ControllerEvent(
                            id=f"fallback-{voice.id}-{index}",
                            at=dynamic.at,
                            controller=11,
                            value=round(dynamic.level * 127.0, 3),
                            voice=voice.id,
                            label=f"dynamic:{dynamic.marking}",
                        )
                    )
                    if dynamic.shape in ("crescendo", "diminuendo") and dynamic.end is not None:
                        if dynamic.shape == "crescendo":
                            target = min(1.0, dynamic.level + 0.18)
                        else:
                            target = max(0.0, dynamic.level - 0.18)
                        fallback.append(
                            ControllerEvent(
                                id=f"fallback-{voice.id}-{index}-end",
                                at=dynamic.end,
                                controller=11,
                                value=round(target * 127.0, 3),
                                voice=voice.id,
                                label=f"dynamic-hairpin:{dynamic.shape}",
                            )
                        )
                controllers = fallback
        for controller in controllers or []:
            position = max(Fraction(0), controller.at)
            sample = clock.position_sample(position)
            if sample > end_sample:
                continue
            event = RenderEvent(
                id=f"pending-{sequence + 1}",
                kind="control",
                voice=voice.id,
                at_sample=sample,
                source_position=position,
                controller=controller.controller,
                value=float(controller.value),
                manual_override=controller.manual,
            )
            sequence += 1
            raw.append((event, sequence))

    for bend in performance.bends:
        targets = (
            [bend.voice] if bend.voice is not None else [v.id for v in score.voices]
        )
        for voice_id in targets:
            if voice_id not in voices_by_id:
                continue
            start_pos = max(Fraction(0), bend.at)
            end_pos = max(start_pos, start_pos + bend.duration)
            start_sample = clock.position_sample(start_pos)
            end_sample_bend = clock.position_sample(end_pos)
            if start_sample > end_sample:
                continue
            for pos, sample, value in (
                (start_pos, start_sample, float(bend.semitones)),
                (end_pos, end_sample_bend, 0.0),
            ):
                if sample > end_sample:
                    continue
                event = RenderEvent(
                    id=f"pending-{sequence + 1}",
                    kind="bend",
                    voice=voice_id,
                    at_sample=sample,
                    source_position=pos,
                    note_id=bend.note_id,
                    value=value,
                    manual_override=bend.manual,
                )
                sequence += 1
                raw.append((event, sequence))

    for pedal in performance.pedal:
        targets = (
            [pedal.voice] if pedal.voice is not None else [v.id for v in score.voices]
        )
        for voice_id in targets:
            if voice_id not in voices_by_id:
                continue
            position = max(Fraction(0), pedal.at)
            sample = clock.position_sample(position)
            if sample > end_sample:
                continue
            event = RenderEvent(
                id=f"pending-{sequence + 1}",
                kind="pedal",
                voice=voice_id,
                at_sample=sample,
                source_position=position,
                value=127.0 if pedal.down else 0.0,
                manual_override=pedal.manual,
            )
            sequence += 1
            raw.append((event, sequence))
    return raw


def _finalize_events(
    raw: Sequence[tuple[RenderEvent, int]],
    *,
    end_sample: int,
) -> tuple[RenderEvent, ...]:
    kept = [
        (event, sequence)
        for event, sequence in raw
        if event.at_sample <= end_sample
    ]
    kept.sort(
        key=lambda item: (
            item[0].at_sample,
            _KIND_ORDER[item[0].kind],
            item[0].voice,
            item[0].note_id or "",
            item[1],
        )
    )
    result: list[RenderEvent] = []
    for index, (event, _sequence) in enumerate(kept):
        result.append(
            event.model_copy(update={"id": f"ev-{index + 1:06d}"})
        )
    return tuple(result)


def _seek_state(
    *,
    events: Sequence[RenderEvent],
    start_sample: int,
    end_sample: int,
    session: MixSession,
    clock: MusicalClock,
    sample_rate: int,
) -> SeekState:
    reverb_tail, delay_tail = _session_tails(session, sample_rate)
    tail = max(reverb_tail, delay_tail)
    pedal_state: dict[str, bool] = {}
    active: dict[tuple[str, str], RenderEvent] = {}
    pending: dict[tuple[str, str], RenderEvent] = {}
    future_off: dict[tuple[str, str], int] = {}
    future_pedal_up: dict[str, int] = {}
    for event in events:
        if event.kind == "note_off" and event.note_id is not None:
            key = (event.voice, event.note_id)
            if key not in future_off or event.at_sample < future_off[key]:
                future_off[key] = event.at_sample
    # Upcoming pedal releases for sustained notes.
    for event in events:
        if event.kind == "pedal" and event.value == 0 and event.at_sample > start_sample:
            current = future_pedal_up.get(event.voice)
            if current is None or event.at_sample < current:
                future_pedal_up[event.voice] = event.at_sample
    for event in events:
        if event.at_sample > start_sample:
            break
        voice = event.voice
        if event.kind == "pedal":
            down = event.value is not None and event.value > 0
            pedal_state[voice] = down
            if not down:
                for key in list(pending):
                    if key[0] == voice:
                        pending.pop(key, None)
        elif event.kind == "note_on" and event.note_id is not None:
            key = (voice, event.note_id)
            active[key] = event
            pending.pop(key, None)
        elif event.kind == "note_off" and event.note_id is not None:
            key = (voice, event.note_id)
            if key in active:
                if pedal_state.get(voice, False):
                    pending[key] = active.pop(key)
                else:
                    active.pop(key, None)
    held: list[HeldNote] = []
    for (voice, note_id), event in sorted(active.items()):
        midi = event.midi if event.midi is not None else 60
        off = future_off.get((voice, note_id), end_sample)
        release_at = max(event.at_sample, off, start_sample)
        held.append(
            HeldNote(
                voice=voice,
                note_id=note_id,
                midi=midi,
                started_at_sample=event.at_sample,
                release_at_sample=release_at,
                sustained_by_pedal=False,
            )
        )
    for (voice, note_id), event in sorted(pending.items()):
        midi = event.midi if event.midi is not None else 60
        release_at = future_pedal_up.get(voice, max(start_sample, end_sample))
        release_at = max(start_sample, event.at_sample, release_at)
        held.append(
            HeldNote(
                voice=voice,
                note_id=note_id,
                midi=midi,
                started_at_sample=event.at_sample,
                release_at_sample=release_at,
                sustained_by_pedal=True,
            )
        )
    held.sort(key=lambda item: (item.voice, item.note_id))
    try:
        seek_position = clock.position_at_sample(start_sample)
    except ValueError:
        seek_position = Fraction(0)
    return SeekState(
        requested_start_sample=start_sample,
        render_start_sample=start_sample,
        pedal_down=any(pedal_state.values()),
        held_notes=tuple(held),
        tail_samples=tail,
        reverb_tail_samples=reverb_tail,
        delay_tail_samples=delay_tail,
        seek_position=seek_position,
        seek_seconds=Fraction(start_sample, sample_rate),
    )


def seek_state_at(
    plan: RenderPlan,
    sample: int,
    *,
    preroll_samples: int | None = None,
) -> SeekState:
    """Rebuild held-note, pedal and tail state when seeking into ``plan``."""
    if sample < 0:
        raise ValueError("Seek sample must not be negative")
    if sample > plan.cue_length_samples:
        raise ValueError("Seek sample exceeds cue length")
    if preroll_samples is not None and preroll_samples < 0:
        raise ValueError("preroll_samples must not be negative")
    clock = MusicalClock(
        meter=plan.meter,
        tempo=plan.tempo,
        fps=plan.fps,
        sample_rate=plan.sample_rate,
    )
    state = _seek_state(
        events=plan.events,
        start_sample=sample,
        end_sample=max(plan.end_sample, sample),
        session=plan.session,
        clock=clock,
        sample_rate=plan.sample_rate,
    )
    preroll = state.tail_samples if preroll_samples is None else preroll_samples
    return state.model_copy(
        update={"render_start_sample": max(0, sample - preroll)}
    )


def _worker_polyphony(events: Sequence[RenderEvent]) -> int:
    deltas: dict[int, int] = {}
    for event in events:
        if event.kind == "note_on":
            deltas[event.at_sample] = deltas.get(event.at_sample, 0) + 1
        elif event.kind == "note_off":
            deltas[event.at_sample] = deltas.get(event.at_sample, 0) - 1
    active = 0
    peak = 0
    for sample in sorted(deltas):
        active = max(0, active + deltas[sample])
        peak = max(peak, active)
    return max(1, peak)


def build_render_plan(
    score: Score,
    performance: Performance | None = None,
    *,
    plan_id: str = "render-plan",
    clock: MusicalClock | None = None,
    fps: Fraction | int | None = None,
    sample_rate: int | None = None,
    resolution: int | None = None,
    sequence: str = "main",
    start_sample: int | None = None,
    end_sample: int | None = None,
    start_position: Fraction | None = None,
    end_position: Fraction | None = None,
    preroll_samples: int | None = None,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
    session: MixSession | None = None,
    stems: tuple[StemPlan, ...] | None = None,
    frozen_references: Sequence[FrozenReference] = (),
    prefer_frozen: bool = False,
    worker_buffer_size: int = 256,
    include_worker: bool = True,
) -> RenderPlan:
    """Resolve a score/performance pair into a deterministic sample-timed plan."""
    if performance is None:
        performance = Performance(id=f"perf-{score.id}", score_id=score.id)
    if performance.score_id != score.id:
        raise ValueError("Performance score_id must match the score ID")
    if clock is None:
        effective_fps = Fraction(fps) if fps is not None else Fraction(30)
        effective_sr = int(sample_rate) if sample_rate is not None else 48000
        if effective_fps <= 0:
            raise ValueError("fps must be positive")
        clock = MusicalClock(
            meter=score.meter,
            tempo=score.tempo,
            fps=effective_fps,
            sample_rate=effective_sr,
        )
    else:
        updates: dict[str, object] = {}
        if fps is not None:
            updates["fps"] = Fraction(fps)
        if sample_rate is not None:
            updates["sample_rate"] = int(sample_rate)
        if updates:
            clock = clock.model_copy(update=updates)
    sr = clock.sample_rate
    from .models import expand_repeats

    expansion = expand_repeats(score)
    musical_end_sample = clock.position_sample(expansion.length)
    cue_length = musical_end_sample
    if start_position is not None and start_sample is not None:
        raise ValueError("Specify start_position or start_sample, not both")
    if end_position is not None and end_sample is not None:
        raise ValueError("Specify end_position or end_sample, not both")
    if start_position is not None:
        resolved_start = clock.position_sample(start_position)
    else:
        resolved_start = int(start_sample) if start_sample is not None else 0
    if end_position is not None:
        resolved_end = clock.position_sample(end_position)
    elif end_sample is not None:
        resolved_end = int(end_sample)
    else:
        resolved_end = cue_length
    if resolved_start < 0:
        raise ValueError("start_sample must not be negative")
    if resolved_end <= resolved_start:
        raise ValueError("end_sample must be greater than start_sample")
    if resolved_end > cue_length:
        raise ValueError(
            f"end_sample {resolved_end} exceeds cue length {cue_length}"
        )
    if preroll_samples is None:
        preroll_start = 0
    else:
        if preroll_samples < 0:
            raise ValueError("preroll_samples must not be negative")
        preroll_start = max(0, resolved_start - int(preroll_samples))
    resolution_value = int(
        resolution
        if resolution is not None
        else (score.source.ticks_per_quarter or 480)
    )
    resolved = resolve_instruments(score, index=index, environment=environment)
    mix = session if session is not None else default_mix_session(
        [voice.id for voice in score.voices], sequence=sequence
    )
    if stems is None:
        stems = default_stems(mix)

    diagnostics: list[Diagnostic] = list(resolved.diagnostics)
    seen: set[tuple[str, str]] = {
        (item.code, item.object or item.voice or "") for item in diagnostics
    }
    substitutions: list[Substitution] = list(resolved.substitutions)
    resolutions: list[InstrumentResolution] = list(resolved.resolutions)
    frozen_used: list[FrozenReference] = []
    valid_frozen: list[FrozenReference] = []
    for reference in frozen_references:
        ok, reason = verify_frozen_reference(reference)
        if ok:
            valid_frozen.append(reference)
        else:
            _event_diagnostics(
                diagnostics,
                seen,
                level="warning",
                code="frozen.invalid",
                message=reason,
                object_id=reference.path,
            )
    for reference in valid_frozen:
        if reference.kind == "master":
            if prefer_frozen:
                frozen_used.append(reference)
            continue
        for index_no, resolution_item in enumerate(resolutions):
            if resolution_item.source == "frozen":
                continue
            track_bus = _track_bus_for_voice(mix, resolution_item.voice)
            bus_id = track_bus.id if track_bus is not None else None
            matches_bus = reference.bus is not None and reference.bus == bus_id
            matches_instrument = (
                reference.bus is None
                and reference.instrument in (
                    resolution_item.fallback_of,
                    resolution_item.instrument,
                )
            )
            if not (matches_bus or matches_instrument):
                continue
            use_frozen = (
                prefer_frozen
                or resolution_item.source == "fallback"
                or (resolution_item.instrument.startswith("gm.") and resolution_item.source == "fallback")
            )
            if not use_frozen:
                continue
            updated = resolution_item.model_copy(
                update={
                    "source": "frozen",
                    "frozen_reference": reference.checksum,
                    "available": True,
                    "instrument": (
                        reference.instrument
                        if reference.instrument is not None
                        and _looks_like_id(str(reference.instrument))
                        else resolution_item.instrument
                    ),
                }
            )
            resolutions[index_no] = updated
            requested = resolution_item.fallback_of or (
                score.voices[index_no].instrument
                if index_no < len(score.voices)
                else updated.instrument
            )
            substitutions = [
                item
                for item in substitutions
                if item.voice != resolution_item.voice
            ]
            substitutions.append(
                Substitution(
                    voice=resolution_item.voice,
                    requested=str(requested),
                    substitute=reference.checksum,
                    source="frozen",
                    available=True,
                    note=f"Frozen playback stem {reference.path}",
                )
            )
            frozen_used.append(reference)
            _event_diagnostics(
                diagnostics,
                seen,
                level="info",
                code="instrument.frozen-fallback",
                message=(
                    f"Voice {resolution_item.voice} uses frozen audio {reference.path} "
                    "because exact regeneration is unavailable or frozen playback was preferred."
                ),
                object_id=resolution_item.voice,
                voice=resolution_item.voice,
                instrument=resolution_item.instrument,
                details={"path": reference.path, "checksum": reference.checksum},
            )
            break

    resolution_map = {item.voice: item for item in resolutions}
    raw_events = _voice_events(
        score=score,
        performance=performance,
        expansion_notes=expansion.notes,
        clock=clock,
        resolutions=resolution_map,
        end_sample=resolved_end,
        diagnostics=diagnostics,
        seen=seen,
    )
    events = _finalize_events(raw_events, end_sample=resolved_end)
    seek = _seek_state(
        events=events,
        start_sample=resolved_start,
        end_sample=resolved_end,
        session=mix,
        clock=clock,
        sample_rate=sr,
    )
    seek = seek.model_copy(update={"render_start_sample": preroll_start})
    pdc = compute_pdc(mix)
    nondeterministic: list[str] = list(resolved.nondeterministic)
    for bus in mix.buses:
        for insert in bus.inserts:
            if insert.enabled and insert.nondeterministic:
                label = f"plugin:{bus.id}:{insert.id}:{insert.plugin or insert.kind}"
                nondeterministic.append(label)
                _event_diagnostics(
                    diagnostics,
                    seen,
                    level="warning",
                    code="plugin.nondeterministic",
                    message=(
                        f"Insert {insert.id} on bus {bus.id} is labelled nondeterministic; "
                        "keep a frozen stem for exact playback when the plug-in is absent."
                    ),
                    object_id=f"{bus.id}:{insert.id}",
                    details={"plugin": insert.plugin or insert.kind},
                )
    nondeterministic = list(dict.fromkeys(nondeterministic))
    for voice in score.voices:
        if _track_bus_for_voice(mix, voice.id) is None:
            _event_diagnostics(
                diagnostics,
                seen,
                level="warning",
                code="mixer.voice-unrouted",
                message=(
                    f"Voice {voice.id} has no track bus in session {mix.id}; its "
                    "synthesized audio will not reach the master."
                ),
                object_id=voice.id,
                voice=voice.id,
            )
    worker = None
    if include_worker:
        worker = WorkerPlan(
            sample_rate=sr,
            buffer_size=max(16, min(4096, int(worker_buffer_size))),
            lookahead_samples=max(0, int(worker_buffer_size)),
            prebuffer_samples=max(512, int(worker_buffer_size) * 4),
            deterministic=not nondeterministic,
            nondeterministic=tuple(nondeterministic),
            max_polyphony=_worker_polyphony(events),
            instrument_engines=tuple(
                sorted({item.engine for item in resolutions})
            ),
        )
    plan = RenderPlan(
        id=plan_id,
        score_id=score.id,
        performance_id=performance.id,
        score_digest=score_digest(score),
        performance_digest=performance_digest(performance),
        sequence=sequence,
        fps=clock.fps,
        sample_rate=sr,
        resolution=resolution_value,
        tempo=score.tempo,
        meter=score.meter,
        expanded_length=expansion.length,
        cue_length_samples=cue_length,
        start_sample=resolved_start,
        end_sample=resolved_end,
        preroll_start_sample=preroll_start,
        seek=seek,
        instruments=tuple(resolutions),
        events=events,
        session=mix,
        stems=stems,
        bus_timing=pdc.bus_timing,
        compensations=pdc.compensations,
        diagnostics=_dedupe_diagnostics(diagnostics),
        missing_packs=resolved.missing_packs,
        substitutions=tuple(substitutions),
        frozen=tuple(
            {
                (ref.kind, ref.bus or "", ref.checksum): ref
                for ref in frozen_used
            }.values()
        ),
        nondeterministic=tuple(nondeterministic),
        worker=worker,
    )
    return plan


def _looks_like_id(text: str) -> bool:
    import re

    return bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", text))


def _dedupe_diagnostics(items: Sequence[Diagnostic]) -> tuple[Diagnostic, ...]:
    seen: set[tuple[str, str, str, str]] = set()
    result: list[Diagnostic] = []
    for item in items:
        key = (item.code, item.object, item.voice or "", item.instrument or "")
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return tuple(result)


# ---------------------------------------------------------------------------
# Offline rendering
# ---------------------------------------------------------------------------


def _slice_window(
    audio: np.ndarray,
    *,
    start_sample: int,
    end_sample: int,
    sample_rate: int,
) -> np.ndarray:
    frames = end_sample - start_sample
    out = np.zeros((frames, 2), dtype=np.float64)
    copy = min(frames, max(0, audio.shape[0] - start_sample))
    if copy > 0:
        out[:copy] = audio[start_sample : start_sample + copy]
    return out


def _load_frozen_window(
    value: np.ndarray | str | Path,
    *,
    start_sample: int,
    end_sample: int,
    sample_rate: int,
) -> np.ndarray:
    if isinstance(value, (str, Path)):
        full = read_audio_file(value, sample_rate=sample_rate, channels=2)
    else:
        full = np.asarray(value, dtype=np.float64)
        if full.ndim == 1:
            full = np.stack((full, full), axis=1)
        if full.shape[1] == 1:
            full = np.repeat(full, 2, axis=1)
        if full.shape[1] > 2:
            full = full[:, :2]
    return _slice_window(
        full,
        start_sample=start_sample,
        end_sample=end_sample,
        sample_rate=sample_rate,
    )


def render_plan_audio(
    plan: RenderPlan,
    *,
    frozen_audio: Mapping[str, np.ndarray | str | Path] | None = None,
    sources: Mapping[str, np.ndarray | str | Path] | None = None,
    seed: int = 1,
    path_base_dir: str | Path | None = None,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
    external_gain: float = 0.5,
) -> RenderResult:
    """Synthesize and mix a render plan with frozen fallback support.

    When ``environment`` supplies cleared external banks and an adapter,
    resolved SoundFont/SFZ voices render through that actual engine; otherwise
    a warning is recorded and deterministic synthesis is used explicitly.
    """
    if frozen_audio is None:
        frozen_audio = {}
    if sources is None:
        sources = {}
    sr = plan.sample_rate
    frames = plan.end_sample - plan.preroll_start_sample
    resolutions = {item.voice: item for item in plan.instruments}
    events_by_voice: dict[str, list[RenderEvent]] = {}
    for event in plan.events:
        events_by_voice.setdefault(event.voice, []).append(event)
    track_sources: dict[str, np.ndarray | str | Path] = dict(sources)
    synth_stats: dict[str, dict[str, object]] = {}
    external_stats: dict[str, dict[str, object]] = {}
    frozen_used: list[str] = []
    diagnostics: list[Diagnostic] = list(plan.diagnostics)
    master_frozen_ref = next(
        (ref for ref in plan.frozen if ref.kind == "master"), None
    )
    if master_frozen_ref is not None:
        value: np.ndarray | str | Path | None = frozen_audio.get(master_frozen_ref.checksum)
        if value is None:
            value = frozen_audio.get(master_frozen_ref.path)
        if value is None:
            ok, reason = verify_frozen_reference(master_frozen_ref)
            if ok:
                value = master_frozen_ref.path
            else:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="frozen.invalid",
                        message=reason,
                        object=master_frozen_ref.path,
                    )
                )
        if value is not None:
            master = _load_frozen_window(
                value,
                start_sample=plan.preroll_start_sample,
                end_sample=plan.end_sample,
                sample_rate=sr,
            )
            from .mixer import _audio_stats

            stats = {
                "frozen_master": True,
                "frames": frames,
                "sample_rate": sr,
                "peak": _audio_stats(master)["peak"],
                "rms": _audio_stats(master)["rms"],
                "max_polyphony": 0,
                "notes_rendered": 0,
                "voice_steals": 0,
                "synth_elapsed_ms": 0.0,
                "mix_elapsed_ms": 0.0,
                "cold_load_ms": 0.0,
            }
            # Frozen master is already fully mixed and trimmed to the window.
            full_master = master
            offset_start = plan.start_sample - plan.preroll_start_sample
            offset_end = plan.end_sample - plan.preroll_start_sample
            master_trimmed = full_master[offset_start:offset_end].copy()
            dry = master_trimmed.copy()
            wet = np.zeros_like(master_trimmed)
            # Report mix-like metadata for frozen playback.
            from .mixer import MixResult

            pdc = compute_pdc(plan.session)
            mix_result = MixResult(
                sample_rate=sr,
                render_start_sample=plan.preroll_start_sample,
                requested_start_sample=plan.start_sample,
                end_sample=plan.end_sample,
                window_frames=master_trimmed.shape[0],
                full_frames=frames,
                master=master_trimmed,
                premaster=master_trimmed,
                premaster_dry=dry,
                premaster_wet=wet,
                dry_stem=dry,
                wet_stem=wet,
                meters=(),
                pdc=pdc,
                reconstruction={
                    "frozen": True,
                    "before_master_inserts": False,
                    "returns_counted_once": True,
                    "passed": True,
                    "max_abs_error": 0.0,
                    "tolerance": 1e-9,
                },
                diagnostics=(),
                master_latency_samples=0,
            )
            return RenderResult(
                plan=plan,
                mix=mix_result,
                master=master_trimmed,
                dry_stem=dry,
                wet_stem=wet,
                stats=stats,
                diagnostics=_dedupe_diagnostics(diagnostics),
                frozen_used=(master_frozen_ref.path,),
            )

    for bus in plan.session.buses:
        if bus.kind != "track" or bus.voice is None:
            continue
        voice_id = bus.voice
        resolution = resolutions.get(voice_id)
        if resolution is None:
            continue
        frozen_value: np.ndarray | str | Path | None = None
        if resolution.source == "frozen":
            ref = next(
                (
                    item
                    for item in plan.frozen
                    if item.checksum == resolution.frozen_reference
                    or (item.bus is not None and item.bus == bus.id)
                ),
                None,
            )
            if ref is not None:
                for lookup in (
                    ref.checksum,
                    ref.path,
                    voice_id,
                    bus.id,
                    resolution.instrument,
                ):
                    if lookup in frozen_audio:
                        frozen_value = frozen_audio[lookup]
                        break
                if frozen_value is None:
                    ok, reason = verify_frozen_reference(ref)
                    if ok:
                        frozen_value = ref.path
                    else:
                        diagnostics.append(
                            Diagnostic(
                                level="warning",
                                code="frozen.invalid",
                                message=reason,
                                object=ref.path,
                                voice=voice_id,
                            )
                        )
        if frozen_value is None:
            for lookup in (voice_id, bus.id, resolution.instrument):
                if lookup in frozen_audio:
                    frozen_value = frozen_audio[lookup]
                    break
        if frozen_value is not None:
            track_sources[bus.id] = _load_frozen_window(
                frozen_value,
                start_sample=plan.preroll_start_sample,
                end_sample=plan.end_sample,
                sample_rate=sr,
            )
            frozen_used.append(
                frozen_value if isinstance(frozen_value, str) else bus.id
            )
            continue
        voice_events = events_by_voice.get(voice_id, [])
        if resolution.source == "engine" and resolution.engine != "builtin":
            if environment is None:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="instrument.external-render-unavailable",
                        message=(
                            f"Voice {voice_id} resolved to external engine "
                            f"{resolution.engine} ({resolution.instrument}) but no "
                            "instrument environment was supplied for rendering; "
                            "using deterministic built-in synthesis."
                        ),
                        object=bus.id,
                        voice=voice_id,
                        instrument=resolution.instrument,
                        details={"reason": "environment-missing"},
                    )
                )
            else:
                from .external_render import (
                    ExternalRenderError,
                    render_external_voice_audio,
                )

                try:
                    external = render_external_voice_audio(
                        plan,
                        resolution,
                        voice_events,
                        environment=environment,
                        index=index,
                        gain=external_gain,
                    )
                except (ExternalRenderError, OSError, RuntimeError, ValueError) as error:
                    diagnostics.append(
                        Diagnostic(
                            level="warning",
                            code="instrument.external-render-failed",
                            message=(
                                f"External render for voice {voice_id} "
                                f"({resolution.instrument}) failed; using deterministic "
                                f"built-in synthesis: {error}"
                            ),
                            object=bus.id,
                            voice=voice_id,
                            instrument=resolution.instrument,
                            details={"reason": str(error)},
                        )
                    )
                else:
                    track_sources[bus.id] = external.audio
                    stats_record: dict[str, object] = {
                        "external_engine": True,
                        "adapter": external.adapter,
                        "asset_path": external.asset_path,
                        "load_time_ms": external.load_time_ms,
                        "midi_bytes": external.midi_bytes,
                        "wire_bytes": external.wire_bytes,
                        "notes_rendered": external.notes_rendered,
                        "frames": int(external.audio.shape[0]),
                        "peak": float(np.max(np.abs(external.audio)))
                        if external.audio.size
                        else 0.0,
                    }
                    synth_stats[voice_id] = stats_record
                    external_stats[voice_id] = stats_record
                    continue
        started = time.perf_counter()
        audio, voice_stats = synthesize_events(
            voice_events,
            {voice_id: resolution},
            sample_rate=sr,
            start_sample=plan.preroll_start_sample,
            end_sample=plan.end_sample,
            seed=seed,
            max_polyphony=resolution.resource_budget.polyphony,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        voice_stats["synth_elapsed_ms"] = round(elapsed_ms, 3)
        synth_stats[voice_id] = voice_stats
        track_sources[bus.id] = audio
    for reference in plan.frozen:
        if reference.kind == "stem" and reference.bus is not None:
            if reference.bus not in track_sources:
                for lookup in (
                    reference.checksum,
                    reference.path,
                    reference.bus,
                ):
                    if lookup in frozen_audio:
                        track_sources[reference.bus] = _load_frozen_window(
                            frozen_audio[lookup],
                            start_sample=plan.preroll_start_sample,
                            end_sample=plan.end_sample,
                            sample_rate=sr,
                        )
                        frozen_used.append(reference.path)
                        break
                else:
                    ok, reason = verify_frozen_reference(reference)
                    if ok:
                        track_sources[reference.bus] = reference.path
                        frozen_used.append(reference.path)
                    else:
                        diagnostics.append(
                            Diagnostic(
                                level="warning",
                                code="frozen.invalid",
                                message=reason,
                                object=reference.path,
                            )
                        )
    mix_started = time.perf_counter()
    mix = mix_session(
        plan.session,
        track_sources,
        sample_rate=sr,
        start_sample=plan.start_sample,
        end_sample=plan.end_sample,
        preroll_start_sample=plan.preroll_start_sample,
        seed=seed,
        path_base_dir=path_base_dir,
    )
    mix_elapsed_ms = (time.perf_counter() - mix_started) * 1000.0
    total_notes = sum(int(item.get("notes_rendered", 0)) for item in synth_stats.values())
    total_steals = sum(int(item.get("voice_steals", 0)) for item in synth_stats.values())
    total_percussion = sum(
        int(item.get("percussion_rendered", 0)) for item in synth_stats.values()
    )
    max_polyphony = max(
        (int(item.get("max_polyphony", 0)) for item in synth_stats.values()),
        default=0,
    )
    stats: dict[str, object] = {
        "frames": int(mix.master.shape[0]),
        "sample_rate": sr,
        "notes_rendered": total_notes,
        "percussion_rendered": total_percussion,
        "voice_steals": total_steals,
        "max_polyphony": max_polyphony,
        "mix_elapsed_ms": round(mix_elapsed_ms, 3),
        "synth_elapsed_ms": round(
            sum(float(item.get("synth_elapsed_ms", 0.0)) for item in synth_stats.values()),
            3,
        ),
        "synth_voice_stats": synth_stats,
        "external_voices": external_stats,
        "external_load_ms": round(
            sum(float(item.get("load_time_ms", 0.0)) for item in external_stats.values()),
            3,
        ),
        "reconstruction": dict(mix.reconstruction),
        "frozen_used": list(dict.fromkeys(frozen_used)),
    }
    diagnostics.extend(mix.diagnostics)
    return RenderResult(
        plan=plan,
        mix=mix,
        master=mix.master,
        dry_stem=mix.dry_stem,
        wet_stem=mix.wet_stem,
        stats=stats,
        diagnostics=_dedupe_diagnostics(diagnostics),
        frozen_used=tuple(dict.fromkeys(frozen_used)),
    )


def render_plan_summary(result: RenderResult) -> dict[str, object]:
    from .mixer import _audio_stats

    return {
        "plan_id": result.plan.id,
        "sample_rate": result.plan.sample_rate,
        "start_sample": result.plan.start_sample,
        "end_sample": result.plan.end_sample,
        "frames": result.frames,
        "master": _audio_stats(result.master),
        "dry_stem": _audio_stats(result.dry_stem),
        "wet_stem": _audio_stats(result.wet_stem),
        "stats": result.stats,
        "mix": result.mix.summary(),
        "frozen_used": list(result.frozen_used),
        "nondeterministic": list(result.plan.nondeterministic),
        "diagnostics": [
            item.model_dump(mode="json") for item in result.diagnostics
        ],
    }


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


_MANIFEST_TIMING_KEYS = frozenset(
    {
        "synth_elapsed_ms",
        "mix_elapsed_ms",
        "cold_load_ms",
        "load_time_ms",
        "external_load_ms",
        "chunks_ms",
        "serve_ms",
        "total_elapsed_ms",
        "avg_block_ms",
        "max_block_ms",
        "avg_chunk_ms",
        "max_chunk_ms",
        "realtime_factor",
        "deadline_misses",
    }
)


def _manifest_safe(value: Any) -> Any:
    """Drop measured timings so delivery manifests are reproducible."""
    if isinstance(value, dict):
        return {
            key: _manifest_safe(item)
            for key, item in value.items()
            if key not in _MANIFEST_TIMING_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_manifest_safe(item) for item in value]
    return value


def export_delivery(
    result: RenderResult,
    output_dir: str | Path,
    *,
    base_name: str = "cue",
    format: str = "wav",
    score: Score | None = None,
    performance: Performance | None = None,
) -> RenderReport:
    """Write master, aligned dry/wet stems, interchange files and manifest."""
    fmt = format.lower()
    if fmt not in ("wav", "flac"):
        raise ValueError("Delivery format must be 'wav' or 'flac'")
    validate_package_name(base_name, label="Delivery base name")
    plan = result.plan
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    master_name = f"{base_name}.{fmt}"
    dry_name = f"{base_name}.dry.{fmt}"
    wet_name = f"{base_name}.wet.{fmt}"
    master_checksum, _ = write_audio_file(
        out / master_name, result.master, format=fmt, sample_rate=plan.sample_rate
    )
    dry_checksum, _ = write_audio_file(
        out / dry_name, result.dry_stem, format=fmt, sample_rate=plan.sample_rate
    )
    wet_checksum, _ = write_audio_file(
        out / wet_name, result.wet_stem, format=fmt, sample_rate=plan.sample_rate
    )
    from .mixer import _audio_stats

    stem_records = [
        {
            "id": "master",
            "kind": "master",
            "path": master_name,
            "checksum": master_checksum,
            "format": fmt,
            "sample_rate": plan.sample_rate,
            "frames": int(result.master.shape[0]),
            **_audio_stats(result.master),
        },
        {
            "id": "dry",
            "kind": "dry",
            "path": dry_name,
            "checksum": dry_checksum,
            "format": fmt,
            "sample_rate": plan.sample_rate,
            "frames": int(result.dry_stem.shape[0]),
            **_audio_stats(result.dry_stem),
        },
        {
            "id": "wet",
            "kind": "wet",
            "path": wet_name,
            "checksum": wet_checksum,
            "format": fmt,
            "sample_rate": plan.sample_rate,
            "frames": int(result.wet_stem.shape[0]),
            **_audio_stats(result.wet_stem),
        },
    ]
    files: dict[str, Any] = {
        "master": master_name,
        "stems": {"dry": dry_name, "wet": wet_name},
    }
    interchange: dict[str, Any] = {}
    if score is not None:
        midi_bytes, midi_loss = export_midi(score, performance)
        midi_name = f"{base_name}.mid"
        (out / midi_name).write_bytes(midi_bytes)
        includes_data = True
        if includes_data:
            interchange["midi"] = {
                "path": midi_name,
                "checksum": sha256_bytes(midi_bytes),
                "bytes": len(midi_bytes),
                "loss_report": midi_loss.summary(),
            }
        xml_bytes, xml_loss = export_musicxml(score, performance)
        xml_name = f"{base_name}.musicxml"
        (out / xml_name).write_bytes(xml_bytes)
        interchange["musicxml"] = {
            "path": xml_name,
            "checksum": sha256_bytes(xml_bytes),
            "bytes": len(xml_bytes),
            "loss_report": xml_loss.summary(),
        }
        files["midi"] = midi_name
        files["musicxml"] = xml_name
    manifest: dict[str, Any] = {
        "format": "openscissors.scoring.session_manifest/1",
        "name": base_name,
        "plan": plan.model_dump(mode="json"),
        "files": files,
        "stems": stem_records,
        "interchange": interchange,
        "render": {
            "stats": _manifest_safe(result.stats),
            "mix": _manifest_safe(result.mix.summary()),
            "diagnostics": [
                item.model_dump(mode="json") for item in result.diagnostics
            ],
            "frozen_used": list(result.frozen_used),
        },
        "instruments": [
            {
                "voice": item.voice,
                "instrument": item.instrument,
                "version": item.version,
                "checksum": item.checksum,
                "engine": item.engine,
                "source": item.source,
                "available": item.available,
                "permissions": item.permissions.model_dump(mode="json"),
                "frozen_reference": item.frozen_reference,
            }
            for item in plan.instruments
        ],
        "permissions": {
            "score": "original",
            "synthesis": "original",
            "rendered_output": "cleared",
            "instruments": {
                item.voice: item.permissions.model_dump(mode="json")
                for item in plan.instruments
            },
        },
        "substitutions": [item.model_dump(mode="json") for item in plan.substitutions],
        "frozen": [item.model_dump(mode="json") for item in plan.frozen],
        "missing_packs": list(plan.missing_packs),
        "nondeterministic": list(plan.nondeterministic),
    }
    if score is not None:
        manifest["score"] = score.model_dump(mode="json")
        manifest["editable_sources"] = {"score": "embedded", "performance": "embedded"}
    if performance is not None:
        manifest["performance"] = performance.model_dump(mode="json")
    manifest_name = f"{base_name}.session.json"
    manifest_bytes = (
        json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    (out / manifest_name).write_bytes(manifest_bytes)
    from .mixer import _audio_stats

    master_stats = _audio_stats(result.master)
    report = RenderReport(
        plan_id=plan.id,
        master_file=master_name,
        master_format=fmt,  # type: ignore[arg-type]
        checksum=master_checksum,
        sample_rate=plan.sample_rate,
        channels=2,
        start_sample=plan.start_sample,
        end_sample=plan.end_sample,
        frames=int(result.master.shape[0]),
        peak=float(master_stats["peak"]),
        rms=float(master_stats["rms"]),
        stems=tuple(stem_records),
        reconstruction=dict(result.mix.reconstruction),
        instruments=tuple(
            item.model_dump(mode="json") for item in plan.instruments
        ),
        diagnostics=tuple(
            item.model_dump(mode="json") for item in result.diagnostics
        ),
        frozen=tuple(item.model_dump(mode="json") for item in plan.frozen),
        nondeterministic=plan.nondeterministic,
        manifest_file=manifest_name,
    )
    return report
