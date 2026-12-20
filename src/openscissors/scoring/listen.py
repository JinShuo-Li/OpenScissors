"""Deterministic listening comparisons, delivery exports and playable freezes.

No human listening claims are made here.  Each scenario renders original,
synthetic material and reports clearly labelled objective DSP proxy metrics:
attack transients, repeated-note separation, bow/sustain transitions, pedal
tails and speech-band masking/ducking.  Delivery exports aligned stems, MIDI,
MusicXML, loss reports and a checksum-verified playable freeze that can be
reopened without the original instrument bank.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal, Self

import numpy as np
from pydantic import Field, field_validator, model_validator

from ..model import Id
from ..timing import Rational, Record
from .audio_io import sha256_file, write_audio_file
from .clock import MeterMap, MusicalClock, TempoEvent, TempoMap
from .edit_to_picture import ScorePerformanceStemLink, score_performance_stem_link
from .instruments import (
    InstrumentEnvironment,
    InstrumentIndex,
    build_default_index,
)
from .mixer import _audio_stats
from .models import (
    BusSpec,
    Diagnostic,
    Dynamic,
    ExternalSource,
    FrozenReference,
    MixSession,
    Note,
    PedalEvent,
    Performance,
    Pitch,
    RenderPlan,
    RenderReport,
    Score,
    Sidechain,
    Voice,
    performance_digest,
    validate_package_name,
    validate_package_relative_path,
)
from .performance import generate_performance
from .render import (
    RenderResult,
    build_render_plan,
    default_mix_session,
    export_delivery,
    freeze_audio,
    freeze_track_audio,
    render_plan_audio,
    verify_frozen_reference,
)
from .session import change_record

__all__ = [
    "SCENARIOS",
    "BlindPreferenceBallot",
    "FrozenCheck",
    "FreezePackage",
    "FreezeReopenResult",
    "PreferencePairSummary",
    "PreferenceSummary",
    "ProxyMetric",
    "ScenarioDelivery",
    "ScenarioRender",
    "ScenarioReport",
    "build_scenario",
    "deliver_custom_render",
    "deliver_scenario",
    "load_ballots",
    "preference_protocol_note",
    "record_ballot",
    "reopen_freeze_package",
    "run_scenario",
    "summarize_ballots",
    "synthetic_speech",
]

SCENARIOS = (
    "dry_duet",
    "lyrical_violin",
    "fast_repeated_bows",
    "cue_under_speech",
)

PROXY_NOTES = (
    "All metrics are objective DSP proxy measurements computed from synthetic "
    "audio, not perceptual listening outcomes.",
    "No human blind listening, preference votes or listener claims were collected "
    "on this host.",
    "Proxy definitions and methods are recorded per metric; use the blind "
    "preference ballot helpers for real listener evaluation.",
)

_PREFERENCE_NOTE = (
    "Local blind A/B protocol only: present aligned cue pairs in randomized "
    "order, match loudness and sample rate, hide revisions, and record listener "
    "role, confidence and free-text notes. This host performed no human listening."
)


class ProxyMetric(Record):
    kind: Literal["proxy"] = "proxy"
    name: str = Field(min_length=1)
    value: float
    unit: str = Field(min_length=1)
    definition: str = Field(min_length=1)
    method: str = Field(min_length=1)
    higher_is_better: bool | None = None


class ScenarioReport(Record):
    format: Literal["openscissors.scoring.listen_scenario/1"] = (
        "openscissors.scoring.listen_scenario/1"
    )
    scenario: str = Field(min_length=1)
    title: str
    description: str
    sample_rate: int = Field(gt=0)
    fps: Rational = Field(gt=0)
    frames: int = Field(ge=0)
    duration_seconds: float = Field(ge=0)
    peak: float = Field(ge=0)
    rms: float = Field(ge=0)
    proxy_only: Literal[True] = True
    human_listening: Literal["not_performed"] = "not_performed"
    proxies: tuple[ProxyMetric, ...] = ()
    proxy_notes: tuple[str, ...] = PROXY_NOTES
    instruments: tuple[dict[str, object], ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    notes: tuple[str, ...] = ()
    score: Score
    performance: Performance


@dataclass
class ScenarioRender:
    scenario: str
    score: Score
    performance: Performance
    plan: RenderPlan
    result: RenderResult
    report: ScenarioReport
    speech: np.ndarray | None = None
    comparison_audio: np.ndarray | None = None


class ScenarioDelivery(Record):
    format: Literal["openscissors.scoring.delivery/1"] = (
        "openscissors.scoring.delivery/1"
    )
    scenario: str
    base_name: str
    output_dir: str
    audio_format: Literal["wav", "flac"]
    files: dict[str, str] = {}
    manifest_file: str
    report_file: str
    loss_report_file: str
    freeze_package_file: str
    master_checksum: str
    frozen_references: tuple[FrozenReference, ...] = ()
    render_report: RenderReport
    report: ScenarioReport
    links: ScorePerformanceStemLink
    notes: tuple[str, ...] = ()


class FrozenCheck(Record):
    kind: Literal["master", "stem", "instrument"]
    path: str
    expected_checksum: str
    actual_checksum: str | None = None
    ok: bool
    reason: str


class FreezePackage(Record):
    format: Literal["openscissors.scoring.freeze_package/1"] = (
        "openscissors.scoring.freeze_package/1"
    )
    base_name: str
    score: Score
    performance: Performance
    session: MixSession
    fps: Rational = Field(gt=0)
    sample_rate: int = Field(gt=0)
    plan_id: str
    audio_format: Literal["wav", "flac"] = "wav"
    frozen_references: tuple[FrozenReference, ...] = ()
    master_checksum: str
    manifest_file: str = ""
    loss_report_file: str = ""
    report_file: str = ""
    files: dict[str, str] = {}
    notes: tuple[str, ...] = ()

    @field_validator("base_name")
    @classmethod
    def check_base_name(cls, value: str) -> str:
        return validate_package_name(value)

    @model_validator(mode="after")
    def check_package_paths(self) -> Self:
        for reference in self.frozen_references:
            validate_package_relative_path(reference.path)
        for bus in self.session.buses:
            external = bus.external
            if external is not None and external.path:
                validate_package_relative_path(
                    external.path, label=f"External source path for bus {bus.id}"
                )
        return self


class FreezeReopenResult(Record):
    format: Literal["openscissors.scoring.freeze_reopen/1"] = (
        "openscissors.scoring.freeze_reopen/1"
    )
    package_file: str
    base_name: str
    score_id: Id
    performance_id: Id
    environment_bank_available: bool = False
    reopen_mode: Literal["frozen_master", "frozen_tracks", "rebuilt_fallback"]
    fallback_used: bool = False
    all_checks_ok: bool
    checks: tuple[FrozenCheck, ...] = ()
    frozen_used: tuple[str, ...] = ()
    master_checksum: str
    master_checksum_matches_package: bool
    reopened_checksum: str | None = None
    reopened_file: str | None = None
    sample_rate: int = Field(gt=0)
    frames: int = Field(ge=0)
    peak: float = Field(ge=0)
    rms: float = Field(ge=0)
    resolution_sources: dict[str, str] = {}
    links: ScorePerformanceStemLink
    diagnostics: tuple[Diagnostic, ...] = ()
    notes: tuple[str, ...] = ()


class BlindPreferenceBallot(Record):
    format: Literal["openscissors.scoring.blind_ballot/1"] = (
        "openscissors.scoring.blind_ballot/1"
    )
    listener_id: str = Field(min_length=1)
    role: Literal["musician", "editor", "other"] = "musician"
    scenario: Literal[
        "dry_duet",
        "lyrical_violin",
        "fast_repeated_bows",
        "cue_under_speech",
    ]
    pair: str = Field(min_length=1)
    choice: Literal["a", "b", "tie", "reject_both"]
    confidence: float = Field(ge=0, le=1)
    notes: str = ""
    source: Literal["human", "synthetic_fixture"] = "human"
    blind_order: bool = True


class PreferencePairSummary(Record):
    scenario: str
    pair: str
    a_votes: int = Field(ge=0)
    b_votes: int = Field(ge=0)
    tie_votes: int = Field(ge=0)
    reject_both_votes: int = Field(ge=0)
    mean_confidence: float = Field(ge=0, le=1)
    human_votes: int = Field(ge=0)
    synthetic_fixture_votes: int = Field(ge=0)


class PreferenceSummary(Record):
    format: Literal["openscissors.scoring.preference_summary/1"] = (
        "openscissors.scoring.preference_summary/1"
    )
    ballot_count: int = Field(ge=0)
    human_ballots: int = Field(ge=0)
    synthetic_fixture_ballots: int = Field(ge=0)
    human_votes_available: bool = False
    pairs: tuple[PreferencePairSummary, ...] = ()
    protocol: str = _PREFERENCE_NOTE
    notes: tuple[str, ...] = ()


preference_protocol_note = _PREFERENCE_NOTE


# ---------------------------------------------------------------------------
# Small DSP helpers (original NumPy only; deterministic)
# ---------------------------------------------------------------------------


def _mono(audio: np.ndarray) -> np.ndarray:
    array = np.asarray(audio, dtype=np.float64)
    if array.ndim == 1:
        return array
    return array.mean(axis=1)


def _envelope(
    audio: np.ndarray, sample_rate: int, *, hop_ms: float = 10.0, window_ms: float = 20.0
) -> tuple[np.ndarray, int]:
    mono = _mono(audio)
    hop = max(1, int(round(sample_rate * hop_ms / 1000.0)))
    window = max(hop, int(round(sample_rate * window_ms / 1000.0)))
    if mono.size == 0:
        return np.zeros(0, dtype=np.float64), hop
    if mono.size < window:
        energy = float(np.mean(mono * mono))
        return np.full(1, math.sqrt(energy), dtype=np.float64), hop
    count = 1 + (mono.size - window) // hop
    starts = np.arange(count) * hop
    cumulative = np.concatenate(([0.0], np.cumsum(mono * mono)))
    ends = starts + window
    mean_square = (cumulative[ends] - cumulative[starts]) / float(window)
    return np.sqrt(np.maximum(mean_square, 0.0)), hop


def _amplitude_db(amplitude: np.ndarray | float) -> np.ndarray | float:
    return 20.0 * np.log10(np.maximum(amplitude, 1e-9))


def _round(value: float, digits: int = 4) -> float:
    if not math.isfinite(value):
        return 0.0
    return round(float(value), digits)


def _metric(
    name: str,
    value: float,
    unit: str,
    definition: str,
    method: str,
    higher_is_better: bool | None = None,
) -> ProxyMetric:
    return ProxyMetric(
        name=name,
        value=_round(value),
        unit=unit,
        definition=definition,
        method=method,
        higher_is_better=higher_is_better,
    )


def _detect_attacks(
    envelope: np.ndarray,
    hop: int,
    sample_rate: int,
    *,
    min_gap_ms: float = 35.0,
    threshold_ratio: float = 0.12,
) -> list[int]:
    if envelope.size < 2:
        return []
    peak = float(np.max(envelope))
    if peak <= 1e-12:
        return []
    normalized = envelope / peak
    strength = np.maximum(0.0, np.diff(normalized, prepend=normalized[0]))
    strongest = float(np.max(strength))
    if strongest <= 1e-9:
        return []
    threshold = threshold_ratio * strongest
    candidates = [
        idx
        for idx in range(len(strength))
        if strength[idx] >= threshold
        and strength[idx] >= strength[idx - 1]
        and (idx + 1 == len(strength) or strength[idx] >= strength[idx + 1])
    ]
    min_gap_frames = max(1, int(round(min_gap_ms / 1000.0 * sample_rate / hop)))
    selected: list[int] = []
    for idx in sorted(candidates, key=lambda item: (-strength[item], item)):
        if all(abs(idx - other) >= min_gap_frames for other in selected):
            selected.append(idx)
    return sorted(selected)


def _attack_rise_ms(
    audio: np.ndarray,
    sample_rate: int,
    scheduled_seconds: Sequence[float],
) -> float:
    envelope, hop = _envelope(audio, sample_rate, hop_ms=5.0, window_ms=10.0)
    if envelope.size < 3:
        return 0.0
    rises: list[float] = []
    for seconds in scheduled_seconds:
        center = max(0, int(round(seconds * sample_rate / hop)))
        lookback = max(1, int(round(0.06 * sample_rate / hop)))
        post = max(center + 1, int(round((seconds + 0.06) * sample_rate / hop)))
        start = max(0, center - lookback)
        end = min(envelope.size, post)
        if end <= center + 1:
            continue
        peak_index = start + int(np.argmax(envelope[start:end]))
        peak_value = float(envelope[peak_index])
        if peak_value <= 1e-12:
            continue
        base_index = start + int(np.argmin(envelope[start : peak_index + 1]))
        base_value = float(envelope[base_index])
        if peak_value <= base_value:
            continue
        threshold = base_value + 0.2 * (peak_value - base_value)
        crossings = np.where(envelope[base_index : peak_index + 1] >= threshold)[0]
        crossing = base_index + int(crossings[0]) if crossings.size else peak_index
        rises.append((peak_index - crossing) * hop / sample_rate * 1000.0)
    return float(np.mean(rises)) if rises else 0.0


def _attack_metrics(
    audio: np.ndarray,
    sample_rate: int,
    scheduled_seconds: Sequence[float],
) -> dict[str, float]:
    envelope, hop = _envelope(audio, sample_rate)
    attacks = _detect_attacks(envelope, hop, sample_rate)
    tolerance = max(2, int(round(0.035 * sample_rate / hop)))
    matched = 0
    for seconds in scheduled_seconds:
        expected = int(round(seconds * sample_rate / hop))
        if any(abs(index - expected) <= tolerance for index in attacks):
            matched += 1
    gaps = [
        (right - left) * hop / sample_rate * 1000.0
        for left, right in zip(attacks, attacks[1:], strict=False)
    ]
    return {
        "detected_attacks": float(len(attacks)),
        "scheduled_onsets": float(len(scheduled_seconds)),
        "scheduled_attacks_detected": float(matched),
        "mean_attack_rise_ms": _attack_rise_ms(audio, sample_rate, scheduled_seconds),
        "min_detected_attack_gap_ms": float(min(gaps)) if gaps else 0.0,
    }


def _scheduled_note_times(score: Score, *, fps: int = 30, sample_rate: int = 48000) -> list[float]:
    clock = MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=Fraction(fps),
        sample_rate=sample_rate,
    )
    times = [
        float(clock.seconds_at(note.onset))
        for voice in score.voices
        for note in voice.notes
        if not note.is_rest
    ]
    return sorted(times)


def _scheduled_note_end_seconds(
    score: Score, *, fps: int = 30, sample_rate: int = 48000
) -> float:
    clock = MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=Fraction(fps),
        sample_rate=sample_rate,
    )
    ends = [
        float(clock.seconds_at(note.end))
        for voice in score.voices
        for note in voice.notes
        if not note.is_rest
    ]
    return max(ends, default=0.0)


def _tail_end_seconds(
    envelope: np.ndarray,
    hop: int,
    sample_rate: int,
    start_seconds: float,
    reference_peak: float,
) -> float:
    if envelope.size == 0 or reference_peak <= 0:
        return start_seconds
    threshold = max(reference_peak * (10.0 ** (-40.0 / 20.0)), 1e-6)
    start_index = max(0, int(round(start_seconds * sample_rate / hop)))
    above = np.where(envelope[start_index:] > threshold)[0]
    if above.size == 0:
        return start_seconds
    return float((start_index + int(above[-1]) + 1) * hop / sample_rate)


def _sustain_metrics(
    audio: np.ndarray,
    sample_rate: int,
    note_times: Sequence[float],
    note_end: float,
) -> dict[str, float]:
    envelope, hop = _envelope(audio, sample_rate)
    if envelope.size == 0:
        return {
            "sustain_continuity_ratio": 0.0,
            "sustain_floor_db": 0.0,
            "transition_dip_db": 0.0,
            "dynamic_range_db": 0.0,
        }
    db = _amplitude_db(envelope)
    reference = float(np.percentile(db, 90))
    floor = float(np.percentile(db, 10))
    phrase_start = (note_times[0] + 0.08) if note_times else 0.0
    phrase_end = max(phrase_start, note_end - 0.05)
    start_index = max(0, int(round(phrase_start * sample_rate / hop)))
    end_index = min(envelope.size, max(start_index + 1, int(round(phrase_end * sample_rate / hop))))
    phrase = envelope[start_index:end_index]
    if phrase.size:
        threshold = max(0.08 * float(np.percentile(phrase, 90)), 1e-6)
        continuity = float(np.mean(phrase > threshold))
    else:
        continuity = 0.0
    dips: list[float] = []
    for transition in note_times[1:]:
        center = int(round(transition * sample_rate / hop))
        pre_start = max(0, center - int(round(0.12 * sample_rate / hop)))
        post_end = min(envelope.size, center + int(round(0.05 * sample_rate / hop)))
        if post_end <= pre_start:
            continue
        peak_db = float(np.max(db[pre_start:post_end]))
        dip_start = max(pre_start, center - int(round(0.02 * sample_rate / hop)))
        dip_end = min(envelope.size, center + int(round(0.06 * sample_rate / hop)))
        trough_db = float(np.min(db[dip_start:dip_end]))
        dips.append(max(0.0, peak_db - trough_db))
    return {
        "sustain_continuity_ratio": continuity,
        "sustain_floor_db": floor - reference,
        "transition_dip_db": float(np.mean(dips)) if dips else 0.0,
        "dynamic_range_db": reference - floor,
    }


def _repeated_note_metrics(
    audio: np.ndarray,
    sample_rate: int,
    scheduled_seconds: Sequence[float],
) -> dict[str, float]:
    envelope, hop = _envelope(audio, sample_rate)
    if envelope.size < 2 or len(scheduled_seconds) < 2:
        return {"mean_peak_to_dip_db": 0.0, "min_scheduled_gap_ms": 0.0}
    ratios: list[float] = []
    for left, right in zip(scheduled_seconds, scheduled_seconds[1:], strict=False):
        left_index = min(envelope.size - 1, max(0, int(round(left * sample_rate / hop))))
        right_index = min(envelope.size - 1, max(left_index + 1, int(round(right * sample_rate / hop))))
        middle = (left_index + right_index) // 2
        next_end = min(envelope.size, right_index + max(1, int(round(0.04 * sample_rate / hop))))
        peak_left = float(np.max(envelope[left_index : max(left_index + 1, middle)]))
        trough = float(np.min(envelope[middle : max(middle + 1, right_index)]))
        peak_right = float(np.max(envelope[right_index:max(right_index + 1, next_end)]))
        ratios.append(
            20.0 * math.log10((0.5 * (peak_left + peak_right) + 1e-9) / (trough + 1e-9))
        )
    gaps = [
        (right - left) * 1000.0
        for left, right in zip(scheduled_seconds, scheduled_seconds[1:], strict=False)
    ]
    return {
        "mean_peak_to_dip_db": float(np.mean(ratios)) if ratios else 0.0,
        "min_scheduled_gap_ms": float(min(gaps)) if gaps else 0.0,
    }


def _band_power(
    signal: np.ndarray,
    sample_rate: int,
    low_hz: float,
    high_hz: float,
    mask: np.ndarray | None = None,
) -> float:
    mono = _mono(signal)
    if mask is not None:
        mono = mono * mask
    if mono.size == 0:
        return 0.0
    spectrum = np.fft.rfft(mono)
    freqs = np.fft.rfftfreq(mono.size, d=1.0 / sample_rate)
    select = (freqs >= low_hz) & (freqs <= high_hz)
    if not np.any(select):
        return 0.0
    return float(np.sum(np.abs(spectrum[select]) ** 2))


def _speech_active_mask(speech: np.ndarray, sample_rate: int) -> np.ndarray:
    mono = _mono(speech)
    envelope, hop = _envelope(speech, sample_rate, hop_ms=10.0, window_ms=20.0)
    if envelope.size == 0:
        return np.zeros(mono.size, dtype=bool)
    threshold = 0.08 * float(np.max(envelope))
    frame_mask = envelope > threshold
    expanded = np.repeat(frame_mask, hop)
    if expanded.size < mono.size:
        expanded = np.pad(expanded, (0, mono.size - expanded.size), mode="edge")
    return expanded[: mono.size]


def _rms(signal: np.ndarray) -> float:
    if signal.size == 0:
        return 0.0
    return float(math.sqrt(float(np.mean(np.square(signal)))))


def _fft_convolve_same(signal: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    if signal.size == 0 or kernel.size == 0:
        return np.zeros_like(signal)
    size = 1
    need = signal.size + kernel.size - 1
    while size < need:
        size *= 2
    product = np.fft.rfft(signal, size) * np.fft.rfft(kernel, size)
    return np.fft.irfft(product, size)[: signal.size]


def synthetic_speech(frames: int, sample_rate: int, *, seed: int = 17) -> np.ndarray:
    """Original deterministic speech-like formant signal for masking proxies.

    It is not speech and contains no recorded voice; it provides repeatable
    syllable-like bursts with energy in the 300-3400 Hz speech band.
    """
    if frames <= 0:
        raise ValueError("Speech fixture requires a positive frame count")
    if sample_rate < 4000:
        raise ValueError("Speech fixture requires a sample rate of at least 4 kHz")
    rng = np.random.default_rng(seed)
    envelope = np.zeros(frames, dtype=np.float64)
    position = int(0.08 * sample_rate)
    syllable = max(1, int(0.22 * sample_rate))
    gap = max(1, int(0.14 * sample_rate))
    index = 0
    while position < frames - int(0.04 * sample_rate):
        length = min(syllable, frames - position)
        if length < max(4, int(0.03 * sample_rate)):
            break
        ramp = max(1, min(int(0.015 * sample_rate), length // 6))
        shape = np.ones(length, dtype=np.float64)
        shape[:ramp] = np.linspace(0.0, 1.0, ramp)
        shape[-ramp:] = np.linspace(1.0, 0.0, ramp)
        envelope[position : position + length] = shape * (0.75 + 0.25 * ((index * 7) % 5) / 4.0)
        index += 1
        position += length + gap
    if not np.any(envelope > 0):
        envelope[:] = 1.0
    t = np.arange(frames, dtype=np.float64) / sample_rate
    phrase_period = max(1, int(0.42 * sample_rate))
    phrase_selector = (np.arange(frames) // phrase_period) % 2
    base_frequency = np.where(phrase_selector == 0, 118.0, 162.0)
    base_frequency = base_frequency * (1.0 + 0.02 * np.sin(2.0 * math.pi * 4.2 * t))
    phase = 2.0 * math.pi * np.cumsum(base_frequency) / sample_rate
    voiced = np.zeros(frames, dtype=np.float64)
    for harmonic in range(1, 13):
        voiced += np.sin(harmonic * phase) / harmonic
    noise = rng.standard_normal(frames)
    excitation = 0.65 * voiced + 0.18 * noise
    filtered = np.zeros(frames, dtype=np.float64)
    for center_hz, bandwidth_hz, gain in (
        (650.0, 90.0, 1.0),
        (1150.0, 120.0, 0.7),
        (2550.0, 190.0, 0.45),
    ):
        kernel_t = np.arange(max(2, int(sample_rate * 0.03)), dtype=np.float64) / sample_rate
        kernel = (
            gain
            * np.exp(-math.pi * bandwidth_hz * kernel_t)
            * np.sin(2.0 * math.pi * center_hz * kernel_t)
        )
        filtered += _fft_convolve_same(excitation, kernel)
    filtered -= float(np.mean(filtered))
    speech = filtered * envelope
    peak = float(np.max(np.abs(speech)))
    if peak > 0:
        speech = speech * (0.32 / peak)
    return np.stack((speech, 0.85 * speech), axis=1)


# ---------------------------------------------------------------------------
# Scenario definitions and proxy reports
# ---------------------------------------------------------------------------


def _tempo_120() -> TempoMap:
    return TempoMap(events=(TempoEvent(at=Fraction(0), bpm=120),))


def _dry_duet() -> tuple[Score, Performance, str, str]:
    score = Score(
        id="listen-dry-duet",
        title="Dry duet",
        meter=MeterMap(),
        tempo=_tempo_120(),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="p1", onset=0, duration=1, pitch=Pitch.parse("C4"), velocity=96),
                    Note(id="p2", onset=1, duration=1, pitch=Pitch.parse("E4"), velocity=90),
                    Note(id="p3", onset=2, duration=1, pitch=Pitch.parse("G4"), velocity=98),
                    Note(id="p4", onset=3, duration=2, pitch=Pitch.parse("C5"), velocity=104),
                    Note(id="p5", onset=5, duration=1, pitch=Pitch.parse("G4"), velocity=92),
                    Note(
                        id="p6",
                        onset=6,
                        duration=Fraction(1, 2),
                        pitch=Pitch.parse("E4"),
                        velocity=88,
                    ),
                ),
            ),
            Voice(
                id="harp",
                instrument="osc.harp",
                notes=(
                    Note(
                        id="h1",
                        onset=0,
                        duration=2,
                        pitch=Pitch.parse("C3"),
                        velocity=84,
                    ),
                    Note(
                        id="h2",
                        onset=2,
                        duration=2,
                        pitch=Pitch.parse("G3"),
                        velocity=86,
                    ),
                    Note(
                        id="h3",
                        onset=4,
                        duration=2,
                        pitch=Pitch.parse("E4"),
                        velocity=82,
                    ),
                    Note(
                        id="h4",
                        onset=6,
                        duration=Fraction(1, 2),
                        pitch=Pitch.parse("C4"),
                        velocity=80,
                        articulations=("staccato",),
                    ),
                ),
            ),
        ),
    )
    performance = generate_performance(
        score, seed=3, timing=0.01, velocity=0.04, expression=True
    )
    performance = change_record(
        performance,
        pedal=(
            PedalEvent(id="pedal-down-1", at=Fraction(11, 2), down=True, voice="piano", manual=True),
            PedalEvent(id="pedal-up-1", at=Fraction(38, 5), down=False, voice="piano", manual=True),
        ),
    )
    return (
        score,
        performance,
        "Dry duet",
        "Piano and harp duet with a manual sustain-pedal span and contrasting plucked attacks.",
    )


def _lyrical_violin() -> tuple[Score, Performance, str, str]:
    score = Score(
        id="listen-lyrical-violin",
        title="Lyrical violin",
        meter=MeterMap(),
        tempo=_tempo_120(),
        length=Fraction(8),
        dynamics=(
            Dynamic(id="dyn-mp", at=Fraction(0), marking="mp", voice="violin"),
            Dynamic(id="dyn-mf", at=Fraction(4), marking="mf", voice="violin"),
        ),
        voices=(
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(
                    Note(
                        id="v1",
                        onset=0,
                        duration=2,
                        pitch=Pitch.parse("D4"),
                        velocity=92,
                        articulations=("legato",),
                    ),
                    Note(
                        id="v2",
                        onset=2,
                        duration=2,
                        pitch=Pitch.parse("E4"),
                        velocity=96,
                        articulations=("legato",),
                    ),
                    Note(
                        id="v3",
                        onset=4,
                        duration=2,
                        pitch=Pitch.parse("F4"),
                        velocity=102,
                        articulations=("legato",),
                    ),
                    Note(
                        id="v4",
                        onset=6,
                        duration=2,
                        pitch=Pitch.parse("A4"),
                        velocity=106,
                        articulations=("legato",),
                    ),
                ),
            ),
        ),
    )
    performance = generate_performance(
        score,
        seed=7,
        timing=0.008,
        velocity=0.03,
        vibrato_voices=("violin",),
        vibrato_depth_cents=22.0,
        expression=True,
        variation=True,
    )
    return (
        score,
        performance,
        "Lyrical violin line",
        "Solo bowed violin line with connected legato notes, vibrato, dynamics and expression.",
    )


def _fast_repeated_bows() -> tuple[Score, Performance, str, str]:
    notes = []
    for index in range(16):
        pitch = "D4" if index % 2 == 0 else "A4"
        notes.append(
            Note(
                id=f"bow-{index + 1}",
                onset=Fraction(index, 4),
                duration=Fraction(1, 4),
                pitch=Pitch.parse(pitch),
                velocity=102 if index % 2 == 0 else 86,
                articulations=("spiccato",),
            )
        )
    score = Score(
        id="listen-fast-repeated-bows",
        title="Fast repeated bows",
        meter=MeterMap(),
        tempo=_tempo_120(),
        length=Fraction(4),
        voices=(
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=tuple(notes),
            ),
        ),
    )
    performance = generate_performance(
        score,
        seed=11,
        timing=0,
        velocity=0.03,
        duration=0,
        articulation_probability=0.0,
        expression=False,
    )
    return (
        score,
        performance,
        "Fast repeated bows",
        "Sixteen spiccato sixteenth-note bow strokes with deterministic repeated-note intent.",
    )


def _cue_under_speech() -> tuple[Score, Performance, str, str]:
    notes = []
    pitches = ("C4", "D4", "E4", "G4", "A4", "G4", "E4", "D4")
    for index, pitch in enumerate(pitches):
        notes.append(
            Note(
                id=f"cue-{index + 1}",
                onset=Fraction(index),
                duration=Fraction(9, 10),
                pitch=Pitch.parse(pitch),
                velocity=88,
            )
        )
    score = Score(
        id="listen-cue-under-speech",
        title="Cue under speech",
        meter=MeterMap(),
        tempo=_tempo_120(),
        length=Fraction(8),
        voices=(
            Voice(
                id="cue",
                instrument="gm.program.0",
                notes=tuple(notes),
            ),
        ),
    )
    performance = generate_performance(score, seed=13, timing=0.006, velocity=0.03, expression=True)
    return (
        score,
        performance,
        "Cue under speech",
        "Declared GM acoustic piano cue under a synthetic speech-like bus with sidechain ducking.",
    )


def _cue_session(*, duck: bool) -> MixSession:
    return MixSession(
        id="listen-cue-session",
        name="Cue under speech mix",
        sequence="main",
        master="master",
        buses=(
            BusSpec(id="master", name="Master", kind="master", parent=None),
            BusSpec(
                id="track-cue",
                name="Cue",
                kind="track",
                parent="master",
                voice="cue",
                sidechains=(
                    Sidechain(
                        id="duck-cue",
                        source="speech",
                        threshold_db=-32.0,
                        ratio=6.0,
                        attack_ms=4.0,
                        release_ms=70.0,
                        enabled=duck,
                    ),
                ),
            ),
            BusSpec(
                id="speech",
                name="Synthetic speech",
                kind="track",
                parent="master",
                external=ExternalSource(kind="stem", path="speech.wav"),
            ),
        ),
    )


def _instrument_records(plan: RenderPlan) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "voice": item.voice,
            "instrument": item.instrument,
            "engine": item.engine,
            "source": item.source,
            "available": item.available,
            "fallback_of": item.fallback_of,
            "checksum": item.checksum,
            "permissions": item.permissions.model_dump(mode="json"),
        }
        for item in plan.instruments
    )


def _report(
    scenario: str,
    title: str,
    description: str,
    score: Score,
    performance: Performance,
    plan: RenderPlan,
    result: RenderResult,
    proxies: Sequence[ProxyMetric],
    notes: Sequence[str] = (),
) -> ScenarioReport:
    peak = float(np.max(np.abs(result.master))) if result.master.size else 0.0
    rms = _rms(result.master)
    return ScenarioReport(
        scenario=scenario,  # type: ignore[arg-type]
        title=title,
        description=description,
        sample_rate=plan.sample_rate,
        fps=plan.fps,
        frames=int(result.master.shape[0]),
        duration_seconds=_round(result.master.shape[0] / plan.sample_rate, 4),
        peak=_round(peak, 6),
        rms=_round(rms, 6),
        proxies=tuple(proxies),
        instruments=_instrument_records(plan),
        diagnostics=tuple(result.diagnostics),
        notes=tuple(notes),
        score=score,
        performance=performance,
    )


def _render_std(score: Score, performance: Performance, *, sample_rate: int, fps: int, session: MixSession | None = None, sources: dict[str, np.ndarray] | None = None, plan_id: str = "listen-plan") -> tuple[RenderPlan, RenderResult]:
    plan = build_render_plan(
        score,
        performance,
        plan_id=plan_id,
        fps=Fraction(fps),
        sample_rate=sample_rate,
        session=session,
        include_worker=False,
    )
    result = render_plan_audio(plan, sources=sources, seed=1)
    return plan, result


def build_scenario(
    scenario: str,
    *,
    sample_rate: int = 16000,
    fps: int = 30,
) -> ScenarioRender:
    """Build and render one deterministic listening comparison scenario."""
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown listening scenario: {scenario}")
    if scenario == "dry_duet":
        score, performance, title, description = _dry_duet()
        plan, result = _render_std(
            score,
            performance,
            sample_rate=sample_rate,
            fps=fps,
            plan_id="listen-dry-duet-plan",
        )
        plain_performance = change_record(performance, pedal=())
        plain_plan, plain_result = _render_std(
            score,
            plain_performance,
            sample_rate=sample_rate,
            fps=fps,
            plan_id="listen-dry-duet-plain-plan",
        )
        del plain_plan
        scheduled = _scheduled_note_times(score, fps=fps, sample_rate=sample_rate)
        attacks = _attack_metrics(result.master, sample_rate, scheduled)
        last_end = _scheduled_note_end_seconds(score, fps=fps, sample_rate=sample_rate)
        env_pedal, hop = _envelope(result.master, sample_rate)
        env_plain, _ = _envelope(plain_result.master, sample_rate)
        reference_peak = max(float(np.max(env_pedal)), float(np.max(env_plain)), 0.0)
        tail_pedal = _tail_end_seconds(env_pedal, hop, sample_rate, last_end, reference_peak)
        tail_plain = _tail_end_seconds(env_plain, hop, sample_rate, last_end, reference_peak)
        start_index = max(0, int(round(last_end * sample_rate / hop)))
        pedal_tail_power = float(np.sum(np.square(env_pedal[start_index:])))
        plain_tail_power = float(np.sum(np.square(env_plain[start_index:])))
        tail_delta_db = 10.0 * math.log10((pedal_tail_power + 1e-12) / (plain_tail_power + 1e-12))
        proxies = (
            _metric(
                "detected_attacks",
                attacks["detected_attacks"],
                "count",
                "Distinct envelope attacks detected across the duet.",
                "Positive envelope strength peaks above 12% of maximum strength with 35 ms non-maximum suppression.",
                True,
            ),
            _metric(
                "scheduled_attacks_detected",
                attacks["scheduled_attacks_detected"],
                "count",
                "Authored note onsets matched by a detected attack within 35 ms.",
                "Compare detected attack frames with the shared musical clock onset table.",
                True,
            ),
            _metric(
                "mean_attack_rise_ms",
                attacks["mean_attack_rise_ms"],
                "ms",
                "Mean time from local 20% envelope level to detected attack peak.",
                "Backward search from each detected peak in 20 ms/10 ms envelope.",
            ),
            _metric(
                "pedal_tail_extension_ms",
                max(0.0, (tail_pedal - tail_plain) * 1000.0),
                "ms",
                "How much longer the tail stays above -40 dB relative to peak with the manual pedal span.",
                "Compare last-above-threshold time after the last scheduled note end between pedaled and no-pedal renders.",
                True,
            ),
            _metric(
                "pedal_tail_energy_db_delta",
                tail_delta_db,
                "dB",
                "Tail-region energy change after the last note end when the manual pedal span is enabled.",
                "10 log10 ratio of envelope-energy sums after the last scheduled note end, pedaled vs no-pedal.",
                True,
            ),
        )
        report = _report(
            scenario,
            title,
            description,
            score,
            performance,
            plan,
            result,
            proxies,
            notes=(
                "Manual pedal span: half-note 5.5 to 7.6 on the piano voice.",
                "No-pedal comparison render uses the same score and performance seed.",
            ),
        )
        return ScenarioRender(
            scenario=scenario,
            score=score,
            performance=performance,
            plan=plan,
            result=result,
            report=report,
            comparison_audio=plain_result.master,
        )
    if scenario == "lyrical_violin":
        score, performance, title, description = _lyrical_violin()
        plan, result = _render_std(
            score,
            performance,
            sample_rate=sample_rate,
            fps=fps,
            plan_id="listen-lyrical-violin-plan",
        )
        scheduled = _scheduled_note_times(score, fps=fps, sample_rate=sample_rate)
        last_end = _scheduled_note_end_seconds(score, fps=fps, sample_rate=sample_rate)
        sustain = _sustain_metrics(result.master, sample_rate, scheduled, last_end)
        proxies = (
            _metric(
                "sustain_continuity_ratio",
                sustain["sustain_continuity_ratio"],
                "ratio",
                "Fraction of phrase envelope frames above 8% of local 90th-percentile level.",
                "20 ms RMS envelope at 10 ms hop over the connected phrase region.",
                True,
            ),
            _metric(
                "sustain_floor_db",
                sustain["sustain_floor_db"],
                "dB",
                "10th-percentile envelope level relative to the 90th percentile; closer to 0 is more continuous.",
                "20 log10 RMS envelope percentiles over the rendered phrase.",
                True,
            ),
            _metric(
                "transition_dip_db",
                sustain["transition_dip_db"],
                "dB",
                "Mean local peak-to-trough drop around interior scheduled note transitions.",
                "Search +-120 ms peak and transition trough windows in dB envelope.",
                False,
            ),
            _metric(
                "dynamic_range_db",
                sustain["dynamic_range_db"],
                "dB",
                "90th-to-10th percentile envelope range across the line.",
                "20 log10 RMS envelope percentiles across the full render.",
            ),
        )
        report = _report(
            scenario,
            title,
            description,
            score,
            performance,
            plan,
            result,
            proxies,
            notes=("Legato articulations, generated vibrato and expression controllers are authored in the score/performance pair.",),
        )
        return ScenarioRender(
            scenario=scenario,
            score=score,
            performance=performance,
            plan=plan,
            result=result,
            report=report,
        )
    if scenario == "fast_repeated_bows":
        score, performance, title, description = _fast_repeated_bows()
        plan, result = _render_std(
            score,
            performance,
            sample_rate=sample_rate,
            fps=fps,
            plan_id="listen-fast-repeated-bows-plan",
        )
        scheduled = _scheduled_note_times(score, fps=fps, sample_rate=sample_rate)
        attacks = _attack_metrics(result.master, sample_rate, scheduled)
        repeated = _repeated_note_metrics(result.master, sample_rate, scheduled)
        proxies = (
            _metric(
                "scheduled_repetitions",
                attacks["scheduled_onsets"],
                "count",
                "Authored repeated bow strokes in the scenario.",
                "Count non-rest score notes on the shared musical clock.",
            ),
            _metric(
                "detected_attacks",
                attacks["detected_attacks"],
                "count",
                "Detected envelope attacks in the repeated-bow render.",
                "Positive envelope strength peaks with 35 ms non-maximum suppression.",
                True,
            ),
            _metric(
                "scheduled_attacks_detected",
                attacks["scheduled_attacks_detected"],
                "count",
                "Repeated strokes matched by a detected attack within 35 ms.",
                "Compare detected attack frames against scheduled sixteenth-note onsets.",
                True,
            ),
            _metric(
                "mean_repeated_note_peak_to_dip_db",
                repeated["mean_peak_to_dip_db"],
                "dB",
                "Mean separation between each stroke peak region and the trough before the next stroke.",
                "20 log10 ratio of average linear envelope peaks to minimum inter-stroke envelope trough.",
                True,
            ),
            _metric(
                "min_scheduled_gap_ms",
                repeated["min_scheduled_gap_ms"],
                "ms",
                "Shortest authored spacing between consecutive repeated strokes.",
                "Shared musical clock onset differences for the 16th-note figure.",
            ),
            _metric(
                "min_detected_attack_gap_ms",
                attacks["min_detected_attack_gap_ms"],
                "ms",
                "Shortest gap between consecutive detected attacks.",
                "Detected envelope attack peak frame differences.",
            ),
            _metric(
                "mean_attack_rise_ms",
                attacks["mean_attack_rise_ms"],
                "ms",
                "Mean local 20%-to-peak rise window at detected repeated attacks.",
                "Backward search from each detected peak in the RMS envelope.",
            ),
        )
        report = _report(
            scenario,
            title,
            description,
            score,
            performance,
            plan,
            result,
            proxies,
            notes=("All sixteen strokes use spiccato articulations on the built-in violin voice.",),
        )
        return ScenarioRender(
            scenario=scenario,
            score=score,
            performance=performance,
            plan=plan,
            result=result,
            report=report,
        )
    # cue_under_speech
    score, performance, title, description = _cue_under_speech()
    clock = MusicalClock(
        meter=score.meter,
        tempo=score.tempo,
        fps=Fraction(fps),
        sample_rate=sample_rate,
    )
    frames = clock.position_sample(score.length)
    speech = synthetic_speech(frames, sample_rate, seed=17)
    ducked_session = _cue_session(duck=True)
    plan, result = _render_std(
        score,
        performance,
        sample_rate=sample_rate,
        fps=fps,
        session=ducked_session,
        sources={"speech": speech},
        plan_id="listen-cue-under-speech-plan",
    )
    unducked_session = _cue_session(duck=False)
    unducked_plan = build_render_plan(
        score,
        performance,
        plan_id="listen-cue-under-speech-unducked-plan",
        fps=Fraction(fps),
        sample_rate=sample_rate,
        session=unducked_session,
        include_worker=False,
    )
    unducked = render_plan_audio(unducked_plan, sources={"speech": speech}, seed=1)
    speech_stereo = speech
    music_ducked = result.master - speech_stereo
    music_unducked = unducked.master - speech_stereo
    mask = _speech_active_mask(speech_stereo, sample_rate)
    active_ratio = float(np.mean(mask)) if mask.size else 0.0
    speech_power = _band_power(speech_stereo, sample_rate, 300.0, 3400.0, mask)
    ducked_power = _band_power(music_ducked, sample_rate, 300.0, 3400.0, mask)
    unducked_power = _band_power(music_unducked, sample_rate, 300.0, 3400.0, mask)
    ratio_unducked_db = 10.0 * math.log10((unducked_power + 1e-15) / (speech_power + 1e-15))
    ratio_ducked_db = 10.0 * math.log10((ducked_power + 1e-15) / (speech_power + 1e-15))
    reduction_db = ratio_unducked_db - ratio_ducked_db
    ducked_mono = _mono(music_ducked)
    unducked_mono = _mono(music_unducked)
    active_ducked_rms = _rms(ducked_mono[mask]) if np.any(mask) else 0.0
    active_unducked_rms = _rms(unducked_mono[mask]) if np.any(mask) else 0.0
    ducking_depth_db = 20.0 * math.log10(
        (active_unducked_rms + 1e-12) / (active_ducked_rms + 1e-12)
    )
    inactive = ~mask
    if np.any(inactive):
        inactive_change_db = 20.0 * math.log10(
            (_rms(ducked_mono[inactive]) + 1e-12) / (_rms(unducked_mono[inactive]) + 1e-12)
        )
    else:
        inactive_change_db = 0.0
    proxies = (
        _metric(
            "speech_active_ratio",
            active_ratio,
            "ratio",
            "Fraction of rendered frames classified as speech-active from the synthetic speech envelope.",
            "20 ms RMS envelope thresholded at 8% of maximum, expanded to sample frames.",
        ),
        _metric(
            "speech_band_cue_to_speech_unducked_db",
            ratio_unducked_db,
            "dB",
            "300-3400 Hz cue-to-speech energy ratio during active speech without ducking; lower is less masking.",
            "FFT band power in speech-active frames from speech-subtracted master music.",
            False,
        ),
        _metric(
            "speech_band_cue_to_speech_ducked_db",
            ratio_ducked_db,
            "dB",
            "300-3400 Hz cue-to-speech energy ratio during active speech with sidechain ducking; lower is less masking.",
            "FFT band power in speech-active frames from speech-subtracted master music.",
            False,
        ),
        _metric(
            "speech_band_cue_reduction_db",
            reduction_db,
            "dB",
            "Reduction of speech-band cue energy relative to speech achieved by the sidechain.",
            "Difference between unducked and ducked cue-to-speech band ratios.",
            True,
        ),
        _metric(
            "speech_band_snr_unducked_db",
            -ratio_unducked_db,
            "dB",
            "Speech-band speech-to-cue ratio during speech-active frames without ducking.",
            "Negated cue-to-speech band ratio.",
            True,
        ),
        _metric(
            "speech_band_snr_ducked_db",
            -ratio_ducked_db,
            "dB",
            "Speech-band speech-to-cue ratio during speech-active frames with ducking.",
            "Negated cue-to-speech band ratio.",
            True,
        ),
        _metric(
            "ducking_depth_db",
            ducking_depth_db,
            "dB",
            "Broadband cue RMS reduction during active speech caused by the sidechain.",
            "20 log10 ratio of speech-active cue RMS without ducking to with ducking.",
            True,
        ),
        _metric(
            "non_speech_cue_change_db",
            inactive_change_db,
            "dB",
            "Broadband cue level change outside speech-active frames (negative implies duck release lag/pumping).",
            "20 log10 ratio of speech-inactive cue RMS with ducking to without ducking.",
        ),
    )
    declared = next(
        (
            item
            for item in plan.instruments
            if item.instrument == "gm.program.0" or item.fallback_of == "gm.program.0"
        ),
        None,
    )
    notes = [
        "Declared instrument gm.program.0 uses the deterministic built-in substitution when no cleared SoundFont environment is supplied.",
        "The speech bus is an original synthetic formant/noise signal, not recorded or synthesized human speech.",
    ]
    if declared is not None and declared.source == "fallback":
        notes.append(
            f"Plan substitution: gm.program.0 -> {declared.instrument} ({declared.source})."
        )
    report = _report(
        scenario,
        title,
        description,
        score,
        performance,
        plan,
        result,
        proxies,
        notes=tuple(notes),
    )
    return ScenarioRender(
        scenario=scenario,
        score=score,
        performance=performance,
        plan=plan,
        result=result,
        report=report,
        speech=speech,
        comparison_audio=unducked.master,
    )


def run_scenario(scenario: str, *, sample_rate: int = 16000, fps: int = 30) -> ScenarioRender:
    return build_scenario(scenario, sample_rate=sample_rate, fps=fps)


def deliver_custom_render(
    score: Score,
    performance: Performance,
    *,
    output_dir: str | Path,
    base_name: str = "revision",
    scenario: str = "score_revision",
    title: str = "Score revision delivery",
    description: str = "Export of an edited score/performance pair with freeze playback.",
    sample_rate: int = 16000,
    fps: int = 30,
    format: str = "wav",
    speech: np.ndarray | None = None,
    notes: Sequence[str] = (),
    environment: InstrumentEnvironment | None = None,
) -> ScenarioDelivery:
    """Render and deliver an arbitrary linked score/performance workflow result."""
    validate_package_name(base_name or scenario, label="Delivery base name")
    plan = build_render_plan(
        score,
        performance,
        plan_id=f"delivery-{base_name}",
        fps=Fraction(fps),
        sample_rate=sample_rate,
        environment=environment,
        include_worker=False,
    )
    result = render_plan_audio(
        plan,
        sources={"speech": speech} if speech is not None else None,
        environment=environment,
        seed=1,
    )
    report = _report(
        scenario,
        title,
        description,
        score,
        performance,
        plan,
        result,
        (),
        notes=(
            *notes,
            "This custom delivery report has no listening proxy rows; use listen-compare for labelled proxy metrics.",
        ),
    )
    render = ScenarioRender(
        scenario=scenario,
        score=score,
        performance=performance,
        plan=plan,
        result=result,
        report=report,
        speech=speech,
    )
    return deliver_scenario(
        render,
        output_dir,
        base_name=base_name,
        format=format,
    )


# ---------------------------------------------------------------------------
# Delivery, loss reports and playable freeze packages
# ---------------------------------------------------------------------------


def _isolated_voice_result(
    render: ScenarioRender, voice_id: str
) -> tuple[np.ndarray, str]:
    session = default_mix_session(
        [voice_id],
        session_id=f"listen-stem-{voice_id}",
        name=f"Isolated {voice_id}",
    )
    plan = build_render_plan(
        render.score,
        render.performance,
        plan_id=f"{render.plan.id}-stem-{voice_id}",
        fps=render.plan.fps,
        sample_rate=render.plan.sample_rate,
        session=session,
        include_worker=False,
    )
    result = render_plan_audio(plan, seed=1)
    resolution = next(
        (item for item in render.plan.instruments if item.voice == voice_id), None
    )
    instrument = (
        resolution.instrument
        if resolution is not None
        else next(
            (voice.instrument for voice in render.score.voices if voice.id == voice_id),
            None,
        )
    )
    return result.master, str(instrument or voice_id)


def deliver_scenario(
    render: ScenarioRender,
    output_dir: str | Path,
    *,
    base_name: str | None = None,
    format: str = "wav",
    freeze: bool = True,
) -> ScenarioDelivery:
    """Write aligned stems, interchange, loss report, report and freeze package."""
    fmt = format.lower()
    if fmt not in ("wav", "flac"):
        raise ValueError("Delivery format must be 'wav' or 'flac'")
    base = base_name or render.scenario
    validate_package_name(base, label="Delivery base name")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    report_record = export_delivery(
        render.result,
        out,
        base_name=base,
        format=fmt,
        score=render.score,
        performance=render.performance,
    )
    manifest_path = out / (report_record.manifest_file or f"{base}.session.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    interchange = manifest.get("interchange", {})
    midi_loss = interchange.get("midi", {}).get("loss_report", {})
    xml_loss = interchange.get("musicxml", {}).get("loss_report", {})
    loss_document = {
        "format": "openscissors.scoring.delivery_loss_report/1",
        "scenario": render.scenario,
        "base_name": base,
        "midi": midi_loss,
        "musicxml": xml_loss,
        "notes": [
            "Loss reports describe notation/MIDI interchange fidelity, not audio quality.",
            "Audio quality proxies are in the scenario report and are objective DSP measurements, not human listening results.",
        ],
    }
    loss_name = f"{base}.loss-report.json"
    (out / loss_name).write_text(
        json.dumps(loss_document, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    report_name = f"{base}.report.json"
    (out / report_name).write_text(
        json.dumps(render.report.model_dump(mode="json"), sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    files: dict[str, str] = {
        "master": report_record.master_file,
        "dry": f"{base}.dry.{fmt}",
        "wet": f"{base}.wet.{fmt}",
        "manifest": report_record.manifest_file or f"{base}.session.json",
        "loss_report": loss_name,
        "report": report_name,
    }
    if manifest.get("files", {}).get("midi"):
        files["midi"] = str(manifest["files"]["midi"])
    if manifest.get("files", {}).get("musicxml"):
        files["musicxml"] = str(manifest["files"]["musicxml"])
    if render.speech is not None:
        speech_name = "speech.wav"
        write_audio_file(
            out / speech_name,
            render.speech,
            format="wav",
            sample_rate=render.plan.sample_rate,
        )
        files["speech"] = speech_name
    frozen_refs: list[FrozenReference] = []
    frozen_names: list[str] = []
    if freeze:
        master_path = out / f"{base}.frozen.master.{fmt}"
        master_ref = freeze_audio(
            master_path,
            render.result.master,
            sample_rate=render.plan.sample_rate,
            format=fmt,
            kind="master",
            note="Playable frozen master; verified on reopen without instrument banks.",
        )
        relative_master = master_ref.model_copy(update={"path": master_path.name})
        frozen_refs.append(relative_master)
        frozen_names.append(master_path.name)
        files["frozen_master"] = master_path.name
        for voice in render.score.voices:
            track_audio, instrument = _isolated_voice_result(render, voice.id)
            track_path = out / f"{base}.frozen.track-{voice.id}.{fmt}"
            track_ref = freeze_track_audio(
                track_path,
                track_audio,
                bus=f"track-{voice.id}",
                sample_rate=render.plan.sample_rate,
                format=fmt,
                instrument=instrument,
                note=f"Playable frozen track stem for voice {voice.id}.",
            )
            relative_track = track_ref.model_copy(update={"path": track_path.name})
            frozen_refs.append(relative_track)
            frozen_names.append(track_path.name)
            files[f"frozen_track_{voice.id}"] = track_path.name
    package_name = f"{base}.freeze.json"
    package = FreezePackage(
        base_name=base,
        score=render.score,
        performance=render.performance,
        session=render.plan.session,
        fps=render.plan.fps,
        sample_rate=render.plan.sample_rate,
        plan_id=render.plan.id,
        audio_format=fmt,  # type: ignore[arg-type]
        frozen_references=tuple(frozen_refs),
        master_checksum=report_record.checksum,
        manifest_file=report_record.manifest_file or f"{base}.session.json",
        loss_report_file=loss_name,
        report_file=report_name,
        files={**files, "freeze_package": package_name},
        notes=(
            "Frozen references store checksums; reopen verifies files before playback.",
            "The package embeds score, performance, mix session and links to interchange exports.",
            *(
                ("No cleared SoundFont/SFZ bank is stored; declared external instruments play through deterministic fallback or frozen audio.",)
                if any(item.engine != "builtin" for item in render.plan.instruments)
                else ()
            ),
        ),
    )
    (out / package_name).write_text(
        json.dumps(package.model_dump(mode="json"), sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    files["freeze_package"] = package_name
    links = score_performance_stem_link(render.score, render.performance, render.plan)
    return ScenarioDelivery(
        scenario=render.scenario,
        base_name=base,
        output_dir=str(out),
        audio_format=fmt,  # type: ignore[arg-type]
        files=files,
        manifest_file=report_record.manifest_file or f"{base}.session.json",
        report_file=report_name,
        loss_report_file=loss_name,
        freeze_package_file=package_name,
        master_checksum=report_record.checksum,
        frozen_references=tuple(frozen_refs),
        render_report=report_record,
        report=render.report,
        links=links,
        notes=(
            f"Delivered {len(frozen_refs)} frozen references and aligned master/dry/wet stems.",
            "Loss report records MIDI and MusicXML interchange losses; proxy report records objective audio metrics only.",
        ),
    )


def _package_member_path(base_dir: Path, relative: str, *, label: str) -> Path:
    """Resolve a validated package-relative path and refuse directory escapes."""
    validate_package_relative_path(relative, label=label)
    root = base_dir.resolve()
    resolved = (base_dir / relative).resolve(strict=False)
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(f"{label} escapes the freeze package directory: {relative!r}")
    return resolved


def reopen_freeze_package(
    package_path: str | Path,
    *,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
    write_output: bool = True,
) -> FreezeReopenResult:
    """Verify and render a freeze package without requiring instrument banks."""
    target = Path(package_path)
    package = FreezePackage.model_validate_json(target.read_text(encoding="utf-8"))
    base_dir = target.parent
    resolved_refs: list[FrozenReference] = []
    checks: list[FrozenCheck] = []
    for reference in package.frozen_references:
        path = _package_member_path(
            base_dir, reference.path, label="Frozen reference path"
        )
        resolved = reference.model_copy(update={"path": str(path)})
        resolved_refs.append(resolved)
        ok, reason = verify_frozen_reference(resolved)
        actual: str | None = None
        if path.is_file():
            actual = sha256_file(path)
        checks.append(
            FrozenCheck(
                kind=reference.kind,
                path=reference.path,
                expected_checksum=reference.checksum,
                actual_checksum=actual,
                ok=ok,
                reason=reason,
            )
        )
    idx = index or build_default_index()
    plan = build_render_plan(
        package.score,
        package.performance,
        plan_id=package.plan_id,
        fps=package.fps,
        sample_rate=package.sample_rate,
        session=package.session,
        frozen_references=tuple(resolved_refs),
        prefer_frozen=True,
        environment=environment,
        index=idx,
        include_worker=False,
    )
    rendered = render_plan_audio(
        plan,
        environment=environment,
        index=idx,
        path_base_dir=base_dir,
        seed=1,
    )
    used_frozen_master = bool(rendered.stats.get("frozen_master"))
    any_frozen_track = any(item.source == "frozen" for item in plan.instruments)
    if used_frozen_master:
        mode: Literal["frozen_master", "frozen_tracks", "rebuilt_fallback"] = (
            "frozen_master"
        )
    elif any_frozen_track and rendered.frozen_used:
        mode = "frozen_tracks"
    else:
        mode = "rebuilt_fallback"
    master_check = next((check for check in checks if check.kind == "master"), None)
    master_matches = bool(
        used_frozen_master
        and master_check is not None
        and master_check.ok
        and master_check.expected_checksum == package.master_checksum
    )
    reopened_file: str | None = None
    reopened_checksum: str | None = None
    if write_output:
        output_name = f"{package.base_name}.reopened.{package.audio_format}"
        output_path = _package_member_path(
            base_dir, output_name, label="Reopen output path"
        )
        reopened_checksum, _size = write_audio_file(
            output_path,
            rendered.master,
            format=package.audio_format,
            sample_rate=package.sample_rate,
        )
        reopened_file = output_name
    stats = _audio_stats(rendered.master)
    notes: list[str] = []
    if environment is None:
        notes.append(
            "Reopened without an instrument environment or cleared bank; verified frozen audio supplies playback."
        )
    else:
        notes.append("Reopened with a caller-supplied instrument environment; verified frozen audio is still preferred.")
    if mode == "frozen_tracks":
        notes.append(
            "Master freeze failed verification or was unavailable; verified frozen track stems supplied playback."
        )
    elif mode == "rebuilt_fallback":
        notes.append(
            "Frozen audio was unavailable or failed checksum verification; deterministic synthesis rebuilt the render."
        )
    links_digest_ok = plan.performance_digest == performance_digest(package.performance)
    if not links_digest_ok:
        notes.append("Warning: reopened plan performance digest did not match the embedded performance.")
    links = score_performance_stem_link(package.score, package.performance, plan)
    return FreezeReopenResult(
        package_file=str(target),
        base_name=package.base_name,
        score_id=package.score.id,
        performance_id=package.performance.id,
        environment_bank_available=bool(
            environment is not None and environment.soundfont_path is not None
        ),
        reopen_mode=mode,
        fallback_used=mode != "frozen_master",
        all_checks_ok=bool(checks) and all(check.ok for check in checks),
        checks=tuple(checks),
        frozen_used=rendered.frozen_used,
        master_checksum=package.master_checksum,
        master_checksum_matches_package=master_matches,
        reopened_checksum=reopened_checksum,
        reopened_file=reopened_file,
        sample_rate=package.sample_rate,
        frames=int(rendered.master.shape[0]),
        peak=_round(float(stats["peak"]), 6),
        rms=_round(float(stats["rms"]), 6),
        resolution_sources={
            item.voice: item.source for item in plan.instruments
        },
        links=links,
        diagnostics=tuple(rendered.diagnostics),
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# Human blind preference protocol (local records only; no fabricated votes)
# ---------------------------------------------------------------------------


def load_ballots(path: str | Path) -> tuple[BlindPreferenceBallot, ...]:
    target = Path(path)
    if not target.is_file():
        return ()
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("Ballot file must contain a JSON list")
    return tuple(BlindPreferenceBallot.model_validate(item) for item in payload)


def record_ballot(path: str | Path, ballot: BlindPreferenceBallot) -> Path:
    target = Path(path)
    ballots = list(load_ballots(target))
    ballots.append(ballot)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            [item.model_dump(mode="json") for item in ballots],
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return target


def summarize_ballots(
    ballots: Sequence[BlindPreferenceBallot],
) -> PreferenceSummary:
    grouped: dict[tuple[str, str], list[BlindPreferenceBallot]] = {}
    for ballot in ballots:
        grouped.setdefault((ballot.scenario, ballot.pair), []).append(ballot)
    pairs: list[PreferencePairSummary] = []
    for (scenario, pair), items in sorted(grouped.items()):
        confidence = float(np.mean([item.confidence for item in items])) if items else 0.0
        pairs.append(
            PreferencePairSummary(
                scenario=scenario,
                pair=pair,
                a_votes=sum(1 for item in items if item.choice == "a"),
                b_votes=sum(1 for item in items if item.choice == "b"),
                tie_votes=sum(1 for item in items if item.choice == "tie"),
                reject_both_votes=sum(1 for item in items if item.choice == "reject_both"),
                mean_confidence=_round(min(1.0, max(0.0, confidence))),
                human_votes=sum(1 for item in items if item.source == "human"),
                synthetic_fixture_votes=sum(
                    1 for item in items if item.source == "synthetic_fixture"
                ),
            )
        )
    human = sum(1 for ballot in ballots if ballot.source == "human")
    synthetic = sum(1 for ballot in ballots if ballot.source == "synthetic_fixture")
    notes: list[str] = []
    if human == 0:
        notes.append(
            "No human ballots are present; synthetic_fixture records only validate the protocol path and are not preference evidence."
        )
    else:
        notes.append(
            "Human ballots are listener-supplied local records; this tool performs no playback, blinding or loudness matching itself."
        )
    return PreferenceSummary(
        ballot_count=len(ballots),
        human_ballots=human,
        synthetic_fixture_ballots=synthetic,
        human_votes_available=human > 0,
        pairs=tuple(pairs),
        notes=tuple(notes),
    )
