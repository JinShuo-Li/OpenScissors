"""Deterministic performance generation, humanization, swing, groove and quantize.

All randomness is derived from SHA-256 over the seed and stable musical IDs, so
repeating an operation with the same seed on the same score produces
bit-identical performance records.  Manual overrides and hand-played phrases are
never silently overwritten.
"""

from __future__ import annotations

import hashlib
import math
from fractions import Fraction
from typing import Self

from pydantic import Field, model_validator

from ..model import Id
from ..timing import Rational, Record
from .models import (
    Bend,
    ControllerEvent,
    Note,
    NotePerformance,
    PedalEvent,
    Performance,
    Score,
    Tuning,
    Variation,
    Vibrato,
)

_TIMING_RESOLUTION = 1000
_DEFAULT_LEVEL = 0.58


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def seed_unit(seed: int, *parts: str) -> float:
    """Return a deterministic float in [0, 1) from seed and stable ID parts."""
    payload = "|".join((str(seed), *parts)).encode("utf8")
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _signed(seed: int, *parts: str) -> float:
    return seed_unit(seed, *parts) * 2.0 - 1.0


def jitter_rational(
    seed: int,
    *parts: str,
    amplitude: Rational,
    resolution: int = _TIMING_RESOLUTION,
) -> Fraction:
    """Seeded rational timing jitter rounded to a stable resolution."""
    if amplitude == 0:
        return Fraction(0)
    signed = _signed(seed, *parts)
    scaled = signed * float(amplitude) * resolution
    return Fraction(int(round(scaled)), resolution)


def dynamic_level_at(score: Score, voice_id: str | None, position: Fraction) -> float:
    """Resolve the active dynamic level at a musical position."""
    candidates = [
        dynamic
        for dynamic in score.dynamics
        if dynamic.voice in (None, voice_id) and dynamic.at <= position
    ]
    if not candidates:
        return _DEFAULT_LEVEL
    voice_specific = [item for item in candidates if item.voice == voice_id]
    pool = voice_specific or candidates
    pool.sort(key=lambda item: (item.at, 0 if item.voice is not None else 1, item.id))
    active = pool[-1]
    if active.shape == "mark":
        return active.level
    assert active.end is not None
    span = active.end - active.at
    fraction = min(1.0, float((position - active.at) / span))
    if active.shape == "crescendo":
        return _clamp(active.level + 0.18 * fraction, 0.0, 1.0)
    return _clamp(active.level - 0.18 * fraction, 0.0, 1.0)


def dynamic_velocity(score: Score, voice_id: str | None, position: Fraction) -> int:
    level = dynamic_level_at(score, voice_id, position)
    return int(round(_clamp(40.0 + 70.0 * level, 1.0, 127.0)))


def effective_velocity(
    note: Note,
    score: Score,
    voice_id: str,
    performance: Performance | None = None,
) -> int:
    perf = performance.note_map().get(note.id) if performance is not None else None
    if perf is not None and perf.velocity is not None:
        return perf.velocity
    if note.velocity is not None:
        return note.velocity
    return dynamic_velocity(score, voice_id, note.onset)


def humanized_note_performance(
    note: Note,
    *,
    seed: int = 0,
    timing: Rational = Fraction(0),
    velocity: float = 0.0,
    articulation: float = 0.0,
    duration: float = 0.0,
    base_velocity: int = 90,
    articulation_alternates: tuple[str, ...] = (),
    vibrato_depth_cents: float = 0.0,
    vibrato_rate_hz: float = 5.5,
) -> NotePerformance:
    """Create one deterministic NotePerformance from seeded hashes."""
    if note.is_rest:
        raise ValueError("Rests do not receive note performance")
    timing_offset = jitter_rational(seed, note.id, "timing", amplitude=timing)
    duration_ratio = 1.0
    if duration:
        duration_ratio = _clamp(
            1.0 + _signed(seed, note.id, "duration") * duration, 0.05, 4.0
        )
    velocity_value: int | None = int(
        round(_clamp(base_velocity + _signed(seed, note.id, "velocity") * velocity * 127, 1, 127))
    )
    articulations: tuple[str, ...] = ()
    if articulation_alternates and seed_unit(seed, note.id, "articulation") < max(
        0.0, min(1.0, articulation)
    ):
        choice = int(seed_unit(seed, note.id, "articulation-choice") * len(articulation_alternates))
        articulations = (articulation_alternates[choice % len(articulation_alternates)],)
    vibrato = None
    if vibrato_depth_cents > 0:
        rate = vibrato_rate_hz * (0.9 + 0.2 * seed_unit(seed, note.id, "vibrato-rate"))
        depth = vibrato_depth_cents * (0.8 + 0.4 * seed_unit(seed, note.id, "vibrato-depth"))
        vibrato = Vibrato(
            rate_hz=round(_clamp(rate, 0.1, 20.0), 4),
            depth_cents=round(_clamp(depth, 0.0, 200.0), 3),
            delay=Fraction(0),
        )
    return NotePerformance(
        note_id=note.id,
        timing_offset=timing_offset,
        duration_ratio=round(duration_ratio, 6),
        velocity=velocity_value,
        articulations=articulations,
        vibrato=vibrato,
    )


def _selected_note_ids(
    score: Score,
    *,
    bars: tuple[int, ...] | list[int] | None,
    voices: tuple[str, ...] | list[str] | None,
) -> set[str]:
    if bars is None:
        start, end = Fraction(0), score.length
    else:
        ordered = sorted(set(bars))
        if not ordered:
            raise ValueError("Selected bars cannot be empty")
        start = score.meter.bar_start(ordered[0])
        end = score.meter.bar_start(ordered[-1] + 1)
    voice_filter = None if voices is None else set(voices)
    return {
        note.id
        for voice in score.voices
        if voice_filter is None or voice.id in voice_filter
        for note in voice.notes
        if note.onset < end and note.end > start
    }


def _phrase_is_hand_played(performance: Performance, voice_id: str, note: Note) -> bool:
    phrase = performance.phrase_for(voice_id, note.onset)
    return bool(phrase and phrase.hand_played)


def generate_performance(
    score: Score,
    *,
    performance_id: str | None = None,
    seed: int = 0,
    timing: Rational = Fraction(0),
    velocity: float = 0.0,
    duration: float = 0.0,
    articulation_alternates: tuple[str, ...] = (),
    articulation_probability: float = 0.0,
    vibrato_voices: tuple[str, ...] | list[str] = (),
    vibrato_depth_cents: float = 0.0,
    expression: bool = True,
    pedal: bool = False,
    tuning: Tuning | bool = False,
    bends: tuple[Bend, ...] = (),
    variation: bool = True,
) -> Performance:
    """Create a linked performance for ``score`` with deterministic variation."""
    perf_id = performance_id or f"perf-{score.id}"
    vibrato_set = set(vibrato_voices)
    notes: list[NotePerformance] = []
    for voice in score.voices:
        for note in sorted(voice.notes, key=lambda item: (item.onset, item.id)):
            if note.is_rest:
                continue
            base_velocity = note.velocity or dynamic_velocity(score, voice.id, note.onset)
            depth = (
                vibrato_depth_cents
                if voice.id in vibrato_set and not voice.percussion
                else 0.0
            )
            perf = humanized_note_performance(
                note,
                seed=seed,
                timing=timing,
                velocity=velocity,
                articulation=articulation_probability,
                duration=duration,
                base_velocity=base_velocity,
                articulation_alternates=articulation_alternates,
                vibrato_depth_cents=depth,
            )
            notes.append(perf)
    controllers: list[ControllerEvent] = []
    if expression:
        for voice in score.voices:
            dynamics = sorted(
                (
                    item
                    for item in score.dynamics
                    if item.voice in (None, voice.id)
                ),
                key=lambda item: (item.at, item.id),
            )
            if not dynamics:
                controllers.append(
                    ControllerEvent(
                        id=f"expr-{voice.id}-0",
                        at=Fraction(0),
                        controller=11,
                        value=round(_DEFAULT_LEVEL * 127, 3),
                        voice=voice.id,
                        label="dynamic:mf",
                    )
                )
                continue
            for index, dynamic in enumerate(dynamics):
                controllers.append(
                    ControllerEvent(
                        id=f"expr-{voice.id}-{index}",
                        at=dynamic.at,
                        controller=11,
                        value=round(dynamic.level * 127, 3),
                        voice=voice.id,
                        label=f"dynamic:{dynamic.marking}",
                    )
                )
                if dynamic.shape != "mark" and dynamic.end is not None:
                    target = dynamic.level - 0.18
                    if dynamic.shape == "crescendo":
                        target = dynamic.level + 0.18
                    controllers.append(
                        ControllerEvent(
                            id=f"expr-{voice.id}-{index}-end",
                            at=dynamic.end,
                            controller=11,
                            value=round(_clamp(target, 0.0, 1.0) * 127, 3),
                            voice=voice.id,
                            label=f"dynamic-hairpin:{dynamic.shape}",
                        )
                    )
        controllers.sort(key=lambda item: (item.at, item.id))
    pedal_events: list[PedalEvent] = []
    if pedal:
        single_voice = score.voices[0].id if len(score.voices) == 1 else None
        for bar in score.meter.bars_until(score.length):
            pedal_events.append(
                PedalEvent(
                    id=f"pedal-{bar.number}-down",
                    at=bar.start,
                    down=True,
                    voice=single_voice,
                )
            )
            pedal_events.append(
                PedalEvent(
                    id=f"pedal-{bar.number}-up",
                    at=bar.end,
                    down=False,
                    voice=single_voice,
                )
            )
        pedal_events.sort(key=lambda item: (item.at, not item.down, item.id))
    tunings: list[Tuning] = []
    if tuning:
        if isinstance(tuning, Tuning):
            tunings.append(tuning)
        else:
            tunings.append(
                Tuning(
                    id=f"tuning-{perf_id}",
                    a4_hz=440.0,
                    temperament="12tet",
                )
            )
    variation_record = None
    if variation:
        variation_record = Variation(
            seed=seed,
            timing=round(_clamp(float(timing), 0.0, 1.0), 6),
            velocity=round(_clamp(velocity, 0.0, 1.0), 6),
            articulation=round(_clamp(articulation_probability, 0.0, 1.0), 6),
            duration=round(_clamp(duration, 0.0, 1.0), 6),
        )
    return Performance(
        id=perf_id,
        score_id=score.id,
        notes=tuple(sorted(notes, key=lambda item: item.note_id)),
        controllers=tuple(controllers),
        pedal=tuple(pedal_events),
        tunings=tuple(tunings),
        bends=tuple(sorted(bends, key=lambda item: (item.at, item.id))),
        variation=variation_record,
    )


def humanize_performance(
    score: Score,
    performance: Performance,
    *,
    seed: int = 0,
    timing: Rational = Fraction(1, 100),
    velocity: float = 0.04,
    duration: float = 0.02,
    articulation_alternates: tuple[str, ...] = (),
    articulation_probability: float = 0.0,
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
    preserve_manual: bool = True,
    hand_played: bool = True,
) -> Performance:
    """Add repeatable seeded jitter to selected notes, preserving overrides."""
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    existing_map = performance.note_map()
    result: dict[str, NotePerformance] = {
        item.note_id: item for item in performance.notes
    }
    for voice in score.voices:
        for note in voice.notes:
            if note.id not in selected or note.is_rest or note.dissonance:
                continue
            if hand_played and _phrase_is_hand_played(performance, voice.id, note):
                continue
            existing = existing_map.get(note.id)
            if existing is None:
                base_offset = Fraction(0)
                base_ratio = 1.0
                base_velocity = dynamic_velocity(score, voice.id, note.onset)
                base_artics: tuple[str, ...] = ()
                base_vibrato = None
            else:
                base_offset = existing.timing_offset
                base_ratio = existing.duration_ratio
                base_velocity = (
                    existing.velocity
                    if existing.velocity is not None
                    else dynamic_velocity(score, voice.id, note.onset)
                )
                base_artics = existing.articulations
                base_vibrato = existing.vibrato
            if existing is not None and preserve_manual and existing.manual_timing:
                new_offset = base_offset
            else:
                delta = jitter_rational(seed, note.id, "timing", amplitude=timing)
                new_offset = max(Fraction(-16), min(Fraction(16), base_offset + delta))
            if existing is not None and preserve_manual and existing.manual_duration:
                new_ratio = base_ratio
            else:
                new_ratio = _clamp(
                    base_ratio * (1.0 + _signed(seed, note.id, "duration") * duration),
                    0.05,
                    4.0,
                )
            if existing is not None and preserve_manual and existing.manual_velocity:
                new_velocity = base_velocity
            else:
                delta_v = _signed(seed, note.id, "velocity") * velocity * 127
                new_velocity = int(round(_clamp(base_velocity + delta_v, 1.0, 127.0)))
            if existing is not None and preserve_manual and existing.manual_articulation:
                new_artics = base_artics
            elif (
                articulation_alternates
                and seed_unit(seed, note.id, "articulation") < articulation_probability
            ):
                choice = int(
                    seed_unit(seed, note.id, "articulation-choice") * len(articulation_alternates)
                )
                new_artics = (articulation_alternates[choice % len(articulation_alternates)],)
            else:
                new_artics = base_artics
            if existing is not None:
                result[note.id] = NotePerformance(
                    note_id=note.id,
                    timing_offset=existing.timing_offset
                    if preserve_manual and existing.manual_timing
                    else new_offset,
                    duration_ratio=existing.duration_ratio
                    if preserve_manual and existing.manual_duration
                    else round(new_ratio, 6),
                    velocity=existing.velocity
                    if preserve_manual and existing.manual_velocity
                    else new_velocity,
                    articulations=existing.articulations
                    if preserve_manual and existing.manual_articulation
                    else new_artics,
                    vibrato=base_vibrato,
                    manual_timing=existing.manual_timing,
                    manual_duration=existing.manual_duration,
                    manual_velocity=existing.manual_velocity,
                    manual_articulation=existing.manual_articulation,
                    manual_vibrato=existing.manual_vibrato,
                )
            else:
                result[note.id] = NotePerformance(
                    note_id=note.id,
                    timing_offset=new_offset,
                    duration_ratio=round(new_ratio, 6),
                    velocity=new_velocity,
                    articulations=new_artics,
                )
    ordered = tuple(sorted(result.values(), key=lambda item: item.note_id))
    return performance.model_copy(update={"notes": ordered})


def swing_performance(
    score: Score,
    performance: Performance,
    *,
    amount: float = 0.66,
    subdivision: Rational = Fraction(1, 2),
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
    preserve_manual: bool = True,
    hand_played: bool = True,
) -> Performance:
    """Delay off-beat notes by a swung ratio without rewriting notation."""
    if not 0.5 <= amount <= 0.75:
        raise ValueError("Swing amount must lie between 0.5 and 0.75")
    unit = Fraction(subdivision)
    if unit <= 0:
        raise ValueError("Swing subdivision must be positive")
    delay = (Fraction(str(amount)) * 2 - 1) * unit
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    existing_map = performance.note_map()
    result = {item.note_id: item for item in performance.notes}
    for voice in score.voices:
        for note in voice.notes:
            if note.id not in selected or note.is_rest:
                continue
            if hand_played and _phrase_is_hand_played(performance, voice.id, note):
                continue
            index = int(note.onset // unit)
            if index % 2 == 0:
                continue
            existing = existing_map.get(note.id)
            if existing is not None and preserve_manual and existing.manual_timing:
                continue
            offset = (existing.timing_offset if existing is not None else Fraction(0)) + delay
            offset = max(Fraction(-16), min(Fraction(16), offset))
            if existing is None:
                result[note.id] = NotePerformance(
                    note_id=note.id,
                    timing_offset=offset,
                    velocity=dynamic_velocity(score, voice.id, note.onset),
                )
            else:
                result[note.id] = existing.model_copy(update={"timing_offset": offset})
    ordered = tuple(sorted(result.values(), key=lambda item: item.note_id))
    return performance.model_copy(update={"notes": ordered})


def swing_score(
    score: Score,
    *,
    amount: float = 0.66,
    subdivision: Rational = Fraction(1, 2),
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
) -> Score:
    """Rewrite exact off-beat note onsets into swung positions in the score."""
    if not 0.5 <= amount <= 0.75:
        raise ValueError("Swing amount must lie between 0.5 and 0.75")
    unit = Fraction(subdivision)
    if unit <= 0:
        raise ValueError("Swing subdivision must be positive")
    delay = (Fraction(str(amount)) * 2 - 1) * unit
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    voice_filter = None if voices is None else set(voices)
    updated_voices = []
    for voice in score.voices:
        notes = []
        for note in voice.notes:
            if (
                note.id not in selected
                or (voice_filter is not None and voice.id not in voice_filter)
                or note.is_rest
            ):
                notes.append(note)
                continue
            index = int(note.onset // unit)
            if index % 2 == 1:
                onset = note.onset + delay
                if onset + note.duration > score.length:
                    raise ValueError(
                        f"Swing would move note {note.id} past the score end"
                    )
                notes.append(note.model_copy(update={"onset": onset}))
            else:
                notes.append(note)
        updated_voices.append(voice.model_copy(update={"notes": tuple(notes)}))
    return score.model_copy(update={"voices": tuple(updated_voices)})


class GrooveTemplate(Record):
    id: Id
    name: str = ""
    division: int = Field(default=16, ge=1, le=128)
    timing_offsets: tuple[Rational, ...] = ()
    velocity_offsets: tuple[int, ...] = ()
    duration_ratios: tuple[float, ...] = ()
    description: str = ""

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        for name in ("timing_offsets", "velocity_offsets", "duration_ratios"):
            values = getattr(self, name)
            if values and len(values) != self.division:
                raise ValueError(f"Groove {name} must contain division entries")
        for value in self.duration_ratios:
            if not 0.25 <= value <= 4:
                raise ValueError("Groove duration ratios must lie in 0.25..4")
        return self

    def timing_at(self, slot: int) -> Fraction:
        if not self.timing_offsets:
            return Fraction(0)
        return self.timing_offsets[slot % self.division]

    def velocity_at(self, slot: int) -> int:
        if not self.velocity_offsets:
            return 0
        return self.velocity_offsets[slot % self.division]

    def duration_at(self, slot: int) -> float:
        if not self.duration_ratios:
            return 1.0
        return self.duration_ratios[slot % self.division]


def _sixteen(values: list[Fraction]) -> tuple[Fraction, ...]:
    if len(values) != 16:
        raise ValueError("Built-in groove templates use sixteen steps")
    return tuple(values)


def builtin_groove_templates() -> dict[str, GrooveTemplate]:
    """Original programmatic groove templates (no third-party data)."""
    zero = Fraction(0)
    straight = GrooveTemplate(id="straight", name="Straight", division=16)
    swing = GrooveTemplate(
        id="swing8",
        name="Swing eighths",
        division=16,
        timing_offsets=_sixteen(
            [zero if index % 4 not in (2,) else Fraction(4, 25) for index in range(16)]
        ),
        velocity_offsets=tuple(
            6 if index % 4 == 0 else (-4 if index % 4 == 2 else 0) for index in range(16)
        ),
        description="Delays off-beat eighths by 0.16 quarter notes with beat accents.",
    )
    shuffle = GrooveTemplate(
        id="shuffle",
        name="Shuffle",
        division=16,
        timing_offsets=_sixteen(
            [zero if index % 4 not in (2,) else Fraction(6, 25) for index in range(16)]
        ),
        velocity_offsets=tuple(8 if index % 8 == 0 else (-3 if index % 4 == 2 else 0) for index in range(16)),
        description="Stronger triplet-like eighth delay and backbeat lift.",
    )
    lilt = GrooveTemplate(
        id="lilt",
        name="Gentle lilt",
        division=16,
        timing_offsets=_sixteen(
            [
                Fraction(-1, 100) if index in (0, 8) else Fraction(1, 100) if index in (4, 12) else zero
                for index in range(16)
            ]
        ),
        velocity_offsets=tuple(
            4 if index in (0, 8) else -3 if index in (4, 12) else 0 for index in range(16)
        ),
        duration_ratios=tuple(1.04 if index % 4 == 0 else 0.98 for index in range(16)),
        description="Subtle long-short phrasing around quarter-note pulses.",
    )
    return {item.id: item for item in (straight, swing, shuffle, lilt)}


def groove_template(template_id: str) -> GrooveTemplate:
    templates = builtin_groove_templates()
    if template_id not in templates:
        raise ValueError(f"Unknown groove template: {template_id}")
    return templates[template_id]


def apply_groove(
    score: Score,
    performance: Performance,
    template: GrooveTemplate | str,
    *,
    strength: float = 1.0,
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
    preserve_manual: bool = True,
    hand_played: bool = True,
) -> Performance:
    """Apply a bar-repeating groove template to selected performance notes."""
    if isinstance(template, str):
        template = groove_template(template)
    if not 0.0 <= strength <= 1.0:
        raise ValueError("Groove strength must lie in 0..1")
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    existing_map = performance.note_map()
    result = {item.note_id: item for item in performance.notes}
    for voice in score.voices:
        for note in voice.notes:
            if note.id not in selected or note.is_rest:
                continue
            if hand_played and _phrase_is_hand_played(performance, voice.id, note):
                continue
            bar = score.meter.bar_for_position(note.onset)
            bar_start = score.meter.bar_start(bar)
            bar_length = score.meter.bar_length(bar)
            slot_length = bar_length / template.division
            raw_slot = (note.onset - bar_start) / slot_length
            slot = int(math.floor(float(raw_slot) + 0.5)) % template.division
            timing_delta = template.timing_at(slot) * Fraction(str(strength))
            velocity_delta = int(round(template.velocity_at(slot) * strength))
            ratio_factor = 1.0 + (template.duration_at(slot) - 1.0) * strength
            existing = existing_map.get(note.id)
            base_velocity = (
                existing.velocity
                if existing is not None and existing.velocity is not None
                else dynamic_velocity(score, voice.id, note.onset)
            )
            base_offset = existing.timing_offset if existing is not None else Fraction(0)
            base_ratio = existing.duration_ratio if existing is not None else 1.0
            new_offset = (
                existing.timing_offset
                if existing is not None and preserve_manual and existing.manual_timing
                else max(Fraction(-16), min(Fraction(16), base_offset + timing_delta))
            )
            new_ratio = (
                existing.duration_ratio
                if existing is not None and preserve_manual and existing.manual_duration
                else round(_clamp(base_ratio * ratio_factor, 0.05, 4.0), 6)
            )
            new_velocity = (
                existing.velocity
                if existing is not None and preserve_manual and existing.manual_velocity
                else int(round(_clamp(base_velocity + velocity_delta, 1.0, 127.0)))
            )
            if existing is None:
                result[note.id] = NotePerformance(
                    note_id=note.id,
                    timing_offset=new_offset,
                    duration_ratio=new_ratio,
                    velocity=new_velocity,
                )
            else:
                result[note.id] = existing.model_copy(
                    update={
                        "timing_offset": new_offset,
                        "duration_ratio": new_ratio,
                        "velocity": new_velocity,
                    }
                )
    ordered = tuple(sorted(result.values(), key=lambda item: item.note_id))
    return performance.model_copy(update={"notes": ordered})


def _round_half_up(value: Fraction) -> int:
    floor = value.numerator // value.denominator
    remainder = value - floor
    return floor + 1 if remainder >= Fraction(1, 2) else floor


def quantize_performance(
    score: Score,
    performance: Performance,
    *,
    grid: Rational = Fraction(1, 4),
    strength: Rational = Fraction(1),
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
    preserve_manual: bool = True,
    hand_played: bool = True,
) -> Performance:
    """Pull played onsets toward a musical grid by an exact rational strength."""
    step = Fraction(grid)
    amount = Fraction(strength)
    if step <= 0:
        raise ValueError("Quantize grid must be positive")
    if not 0 <= amount <= 1:
        raise ValueError("Quantize strength must lie in 0..1")
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    existing_map = performance.note_map()
    result = {item.note_id: item for item in performance.notes}
    for voice in score.voices:
        for note in voice.notes:
            if note.id not in selected or note.is_rest or note.dissonance:
                continue
            if hand_played and _phrase_is_hand_played(performance, voice.id, note):
                continue
            existing = existing_map.get(note.id)
            if existing is not None and preserve_manual and existing.manual_timing:
                continue
            base_offset = existing.timing_offset if existing is not None else Fraction(0)
            effective = note.onset + base_offset
            target = _round_half_up(effective / step) * step
            snapped = effective + (target - effective) * amount
            new_offset = snapped - note.onset
            if not Fraction(-16) <= new_offset <= Fraction(16):
                raise ValueError(f"Quantize would move note {note.id} beyond timing limits")
            if existing is None:
                result[note.id] = NotePerformance(
                    note_id=note.id,
                    timing_offset=new_offset,
                    velocity=dynamic_velocity(score, voice.id, note.onset),
                )
            else:
                result[note.id] = existing.model_copy(
                    update={"timing_offset": new_offset}
                )
    ordered = tuple(sorted(result.values(), key=lambda item: item.note_id))
    return performance.model_copy(update={"notes": ordered})


def quantize_score(
    score: Score,
    *,
    grid: Rational = Fraction(1, 4),
    strength: Rational = Fraction(1),
    bars: tuple[int, ...] | list[int] | None = None,
    voices: tuple[str, ...] | list[str] | None = None,
) -> Score:
    """Quantize score onsets and durations by rational strength, preserving rests."""
    step = Fraction(grid)
    amount = Fraction(strength)
    if step <= 0:
        raise ValueError("Quantize grid must be positive")
    if not 0 <= amount <= 1:
        raise ValueError("Quantize strength must lie in 0..1")
    selected = _selected_note_ids(score, bars=bars, voices=voices)
    voice_filter = None if voices is None else set(voices)
    updated_voices = []
    for voice in score.voices:
        notes = []
        for note in voice.notes:
            if note.id not in selected or (voice_filter is not None and voice.id not in voice_filter):
                notes.append(note)
                continue
            target_onset = _round_half_up(note.onset / step) * step
            onset = note.onset + (target_onset - note.onset) * amount
            target_duration = max(1, _round_half_up(note.duration / step)) * step
            duration = note.duration + (target_duration - note.duration) * amount
            if duration <= 0:
                duration = step
            if onset < 0 or onset + duration > score.length:
                raise ValueError(f"Quantizing note {note.id} exceeds score bounds")
            notes.append(note.model_copy(update={"onset": onset, "duration": duration}))
        updated_voices.append(voice.model_copy(update={"notes": tuple(notes)}))
    return score.model_copy(update={"voices": tuple(updated_voices)})


def performance_summary(score: Score, performance: Performance) -> dict:
    """Compact deterministic summary used by CLI and manifest surfaces."""
    notes = performance.note_map()
    manual = [item.note_id for item in performance.notes if item.is_manual()]
    hand_played = [phrase.id for phrase in performance.phrases if phrase.hand_played]
    return {
        "id": performance.id,
        "score_id": performance.score_id,
        "note_performances": len(performance.notes),
        "manual_overrides": manual,
        "hand_played_phrases": hand_played,
        "controllers": len(performance.controllers),
        "pedal_events": len(performance.pedal),
        "tunings": len(performance.tunings),
        "bends": len(performance.bends),
        "variation": performance.variation.model_dump(mode="json")
        if performance.variation
        else None,
        "scored_notes": sum(
            1 for voice in score.voices for note in voice.notes if not note.is_rest
        ),
        "mapped_notes": len(notes),
    }


__all__ = [
    "GrooveTemplate",
    "apply_groove",
    "builtin_groove_templates",
    "dynamic_level_at",
    "dynamic_velocity",
    "effective_velocity",
    "generate_performance",
    "groove_template",
    "humanize_performance",
    "humanized_note_performance",
    "jitter_rational",
    "performance_summary",
    "quantize_performance",
    "quantize_score",
    "seed_unit",
    "swing_performance",
    "swing_score",
]
