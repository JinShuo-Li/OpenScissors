"""Sample-timed rendering of plan voices through installed FluidSynth/sfizz.

Planning remains data only.  This module is called only by an explicit render
with a cleared :class:`InstrumentEnvironment`; it reconstructs a high
resolution standard MIDI stream from the plan's resolved render events, runs
the adapter, decodes the audio and aligns it to the requested render window.
Any adapter failure is reported by the caller, which falls back explicitly to
deterministic synthesis rather than silently claiming the bank was heard.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from .audio_io import decode_audio_bytes
from .clock import MusicalClock
from .instruments import (
    FluidSynthAdapter,
    InstrumentEntry,
    InstrumentEnvironment,
    InstrumentIndex,
    build_default_index,
    external_asset_path,
)
from .midi import export_midi
from .models import (
    Bend,
    ControllerEvent,
    InstrumentResolution,
    Note,
    PedalEvent,
    Performance,
    Pitch,
    RenderEvent,
    RenderPlan,
    Score,
    Voice,
)

__all__ = [
    "ExternalRenderError",
    "ExternalVoiceRender",
    "render_external_voice_audio",
]

_EXTERNAL_TICKS_PER_QUARTER = 960


class ExternalRenderError(RuntimeError):
    """Raised when a plan voice cannot be rendered by its declared external bank."""


@dataclass(frozen=True)
class ExternalVoiceRender:
    audio: np.ndarray
    adapter: str
    asset_path: str
    midi_bytes: int
    wire_bytes: int
    notes_rendered: int
    load_time_ms: float


def _event_position(event: RenderEvent, clock: MusicalClock) -> Fraction:
    if event.source_position is not None:
        return Fraction(event.source_position)
    return clock.position_at_sample(event.at_sample)


def _midi_stream(
    plan: RenderPlan,
    resolution: InstrumentResolution,
    events: list[RenderEvent],
    *,
    index: InstrumentIndex,
) -> tuple[bytes, int]:
    clock = MusicalClock(
        meter=plan.meter,
        tempo=plan.tempo,
        fps=plan.fps,
        sample_rate=plan.sample_rate,
    )
    on_by_note: dict[tuple[str, str], RenderEvent] = {}
    pairs: list[tuple[RenderEvent, RenderEvent]] = []
    for event in events:
        # ``note_id`` identifies the expanded occurrence (e.g. repeat passes),
        # while ``source_note_id`` is shared by every occurrence of a source
        # note and cannot pair overlapping note_on/note_off events.
        key = (
            event.voice,
            event.note_id or event.source_note_id or event.id,
        )
        if event.kind == "note_on":
            on_by_note[key] = event
        elif event.kind == "note_off":
            on = on_by_note.pop(key, None)
            if on is not None:
                pairs.append((on, event))
    notes: list[Note] = []
    for position, (on, off) in enumerate(pairs):
        if on.midi is None:
            continue
        onset = _event_position(on, clock)
        end = _event_position(off, clock)
        duration = end - onset
        if duration <= 0:
            duration = Fraction(1, 64)
        notes.append(
            Note(
                id=f"ext-{position + 1}",
                onset=max(Fraction(0), onset),
                duration=duration,
                pitch=Pitch.from_midi(on.midi),
                velocity=on.velocity if on.velocity is not None else 80,
            )
        )
    controllers: list[ControllerEvent] = []
    pedals: list[PedalEvent] = []
    bends: list[Bend] = []
    for number, event in enumerate(events, start=1):
        position = max(Fraction(0), _event_position(event, clock))
        if event.kind == "control" and event.controller is not None and event.value is not None:
            controllers.append(
                ControllerEvent(
                    id=f"ext-cc-{number}",
                    at=position,
                    controller=event.controller,
                    value=event.value,
                    voice=resolution.voice,
                    manual=True,
                )
            )
        elif event.kind == "pedal":
            pedals.append(
                PedalEvent(
                    id=f"ext-pedal-{number}",
                    at=position,
                    down=bool(event.value and event.value > 0),
                    voice=resolution.voice,
                    manual=True,
                )
            )
        elif event.kind == "bend" and event.value is not None:
            bends.append(
                Bend(
                    id=f"ext-bend-{number}",
                    at=position,
                    duration=Fraction(1, 64),
                    semitones=event.value,
                    voice=resolution.voice,
                    manual=True,
                )
            )
    if resolution.instrument.startswith("gm.program.") or resolution.program is not None:
        instrument_id = (
            resolution.instrument
            if resolution.instrument.startswith("gm.program.")
            else f"gm.program.{resolution.program}"
        )
    else:
        instrument_id = resolution.instrument
    max_end = max((note.end for note in notes), default=Fraction(0))
    length = max(plan.expanded_length, max_end, Fraction(1))
    score = Score(
        id=f"external-{plan.id}-{resolution.voice}",
        title="External engine render",
        meter=plan.meter,
        tempo=plan.tempo,
        length=length,
        voices=(
            Voice(
                id=resolution.voice,
                instrument=instrument_id,
                notes=tuple(notes),
            ),
        ),
    )
    performance = Performance(
        id=f"external-perf-{plan.id}-{resolution.voice}",
        score_id=score.id,
        controllers=tuple(controllers),
        pedal=tuple(pedals),
        bends=tuple(bends),
    )
    midi_bytes, _loss = export_midi(
        score,
        performance,
        ticks_per_quarter=_EXTERNAL_TICKS_PER_QUARTER,
        index=index,
    )
    return midi_bytes, len(pairs)


def render_external_voice_audio(
    plan: RenderPlan,
    resolution: InstrumentResolution,
    events: list[RenderEvent],
    *,
    environment: InstrumentEnvironment,
    index: InstrumentIndex | None = None,
    gain: float = 0.5,
) -> ExternalVoiceRender:
    """Render one plan voice through its resolved external bank and adapter."""
    if resolution.source != "engine" or resolution.engine == "builtin":
        raise ExternalRenderError("Only resolved external engine voices can render externally")
    if not 0.0 <= gain <= 10.0:
        raise ValueError("External render gain must lie in 0..10")
    idx = index or build_default_index()
    entry: InstrumentEntry | None = idx.find(resolution.instrument)
    if entry is None:
        raise ExternalRenderError(
            f"Instrument entry {resolution.instrument} is not present in the index"
        )
    asset_path = external_asset_path(entry, environment)
    if asset_path is None:
        raise ExternalRenderError(
            f"No asset path is configured for external instrument {entry.id}"
        )
    if entry.engine == "soundfont":
        adapter: FluidSynthAdapter | object = environment.fluidsynth()
        probe = adapter.probe(asset_path)  # type: ignore[union-attr]
        if not probe.available:
            raise ExternalRenderError(
                "FluidSynth is unavailable: " + ", ".join(probe.missing or ("unknown",))
            )
    elif entry.engine in ("sfz", "sfizz"):
        adapter = environment.sfizz()
        probe = adapter.probe(asset_path)  # type: ignore[union-attr]
        if not probe.available:
            raise ExternalRenderError(
                "sfizz is unavailable: " + ", ".join(probe.missing or ("unknown",))
            )
    else:
        raise ExternalRenderError(f"Unsupported external engine: {entry.engine}")
    midi_bytes, notes_rendered = _midi_stream(plan, resolution, events, index=idx)
    started = time.perf_counter()
    if entry.engine == "soundfont":
        raw = adapter.render(  # type: ignore[union-attr]
            midi_bytes,
            soundfont_path=asset_path,
            sample_rate=plan.sample_rate,
            gain=gain,
        )
    else:
        raw = adapter.render(  # type: ignore[union-attr]
            midi_bytes,
            sfz_path=asset_path,
            sample_rate=plan.sample_rate,
            gain=gain,
        )
    load_time_ms = round((time.perf_counter() - started) * 1000.0, 3)
    decoded = decode_audio_bytes(raw, sample_rate=plan.sample_rate, channels=2)
    frames = plan.end_sample - plan.preroll_start_sample
    aligned = np.zeros((frames, 2), dtype=np.float64)
    start = plan.preroll_start_sample
    if decoded.shape[0] > start:
        copy = min(frames, decoded.shape[0] - start)
        if copy > 0:
            aligned[:copy] = decoded[start : start + copy]
    adapter_name = "fluidsynth" if entry.engine == "soundfont" else "sfizz"
    return ExternalVoiceRender(
        audio=aligned,
        adapter=adapter_name,
        asset_path=str(Path(asset_path)),
        midi_bytes=len(midi_bytes),
        wire_bytes=len(raw),
        notes_rendered=notes_rendered,
        load_time_ms=load_time_ms,
    )
