"""Original deterministic synthesis for the immediate builtin instrument library.

Every sound in this module is generated from first principles with NumPy:
additive patches for melodic instruments, physically inspired recipes for
percussion, and a short deterministic click.  No samples, SoundFonts or
third-party assets are used.  The synth consumes the same sample-timed
``RenderEvent`` stream as the offline mixer and audio worker, so articulation
mapping, expression curves, pedal, bends, tuning and vibrato resolve through
one path.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from .instruments import drum_kit_note_map
from .models import (
    InstrumentResolution,
    RenderEvent,
    Tuning,
)

__all__ = [
    "DEFAULT_SAMPLE_RATE",
    "SynthPatch",
    "patch_for",
    "synthesize_events",
    "synthesize_note",
    "render_percussion_hit",
    "render_click",
    "audition_audio",
    "audition_audio_for_plan",
    "tuning_offset_cents",
    "instrument_kind",
]

DEFAULT_SAMPLE_RATE = 48000


# ---------------------------------------------------------------------------
# Deterministic helpers
# ---------------------------------------------------------------------------


def _seed(*parts: object) -> int:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).digest()
    return int.from_bytes(digest[:8], "little")


def _rng(*parts: object) -> np.random.Generator:
    return np.random.default_rng(_seed(*parts))


def _band_noise(
    length: int,
    sample_rate: int,
    rng: np.random.Generator,
    *,
    low_hz: float | None = None,
    high_hz: float | None = None,
    center_hz: float | None = None,
    octaves: float = 0.8,
    offset_samples: int = 0,
) -> np.ndarray:
    """Deterministic band-shaped noise indexed by absolute note sample.

    Summing fixed-frequency sinusoids with seeded phases keeps the output
    independent of window length and offset, so chunked and direct renders
    stay identical at block boundaries.
    """
    if length <= 0:
        return np.zeros(0, dtype=np.float64)
    partials = 12
    if center_hz is not None:
        low = center_hz * 2.0 ** (-max(octaves, 0.05) * 2.5)
        high = center_hz * 2.0 ** (max(octaves, 0.05) * 2.5)
        if low_hz is not None:
            low = max(low, low_hz)
        if high_hz is not None:
            high = min(high, high_hz)
    else:
        low = low_hz if low_hz is not None else 20.0
        high = high_hz if high_hz is not None else 0.45 * sample_rate
    high = min(high, 0.45 * sample_rate)
    low = max(1.0, min(low, 0.44 * sample_rate))
    if high <= low:
        high = min(0.45 * sample_rate, low * 1.1 + 1.0)
    grid = np.geomspace(low, high, partials)
    jitter = rng.uniform(-0.18, 0.18, partials)
    freqs = np.clip(grid * 2.0 ** jitter, low, high)
    phases = rng.uniform(0.0, 2.0 * np.pi, partials)
    gain = np.ones(partials, dtype=np.float64)
    if low_hz is not None:
        gain *= 1.0 / np.sqrt(1.0 + (low_hz / freqs) ** 6)
    if high_hz is not None:
        gain *= 1.0 / np.sqrt(1.0 + (freqs / max(high_hz, 1.0)) ** 6)
    if center_hz is not None:
        log_ratio = np.log2(freqs / center_hz)
        gain *= np.exp(-0.5 * (log_ratio / max(octaves, 0.05)) ** 2)
    amps = gain * rng.standard_normal(partials)
    norm = float(np.sqrt(0.5 * np.sum(amps * amps)))
    if norm <= 1e-12:
        amps = np.ones(partials, dtype=np.float64) / np.sqrt(partials)
        norm = float(np.sqrt(0.5 * np.sum(amps * amps)))
    amps *= 0.28 / norm
    t = (offset_samples + np.arange(length, dtype=np.float64)) / sample_rate
    angles = 2.0 * np.pi * np.outer(t, freqs) + phases
    return np.sin(angles) @ amps


def _sine_sweep(
    length: int,
    sample_rate: int,
    start_hz: float,
    end_hz: float,
    tau_s: float,
) -> tuple[np.ndarray, np.ndarray]:
    t = np.arange(length, dtype=np.float64) / sample_rate
    ratio = np.exp(-t / max(tau_s, 1e-5))
    freq = end_hz + (start_hz - end_hz) * ratio
    phase = np.cumsum(freq) * (2.0 * math.pi / sample_rate)
    return np.sin(phase), t


# ---------------------------------------------------------------------------
# Melodic patches
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SynthPatch:
    name: str
    partials: tuple[tuple[float, float, float], ...]  # ratio, amplitude, damping/s
    attack_s: float
    decay_s: float
    sustain: float
    release_s: float
    vibrato_rate_hz: float = 5.4
    vibrato_cents: float = 0.0
    vibrato_delay_s: float = 0.08
    noise_level: float = 0.0
    noise_center_hz: float = 1800.0
    noise_octaves: float = 1.0
    attack_noise: float = 0.0
    stereo_width: float = 0.0
    detune_cents: float = 0.0
    ensemble: bool = False
    gain: float = 0.24
    inharmonicity: float = 0.0
    velocity_brightness: float = 0.55
    formant_hz: tuple[float, ...] = ()
    formant_gain: float = 0.0


def _partials(
    ratios: Sequence[float],
    *,
    rolloff: float = 1.5,
    damping: float = 0.15,
    amplitude: float = 1.0,
) -> tuple[tuple[float, float, float], ...]:
    return tuple(
        (float(ratio), amplitude / (float(ratio) ** rolloff), damping * (float(ratio) - 1.0))
        for ratio in ratios
    )


def _make_patches() -> dict[str, SynthPatch]:
    patches: dict[str, SynthPatch] = {}
    patches["piano"] = SynthPatch(
        name="piano",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 8, 10, 12, 14, 16, 18, 20), rolloff=1.35, damping=0.42
        ),
        attack_s=0.005, decay_s=2.4, sustain=0.20, release_s=0.18,
        noise_level=0.0, attack_noise=0.10, stereo_width=0.10, gain=0.25,
        inharmonicity=0.00012, velocity_brightness=0.75,
    )
    patches["bright_piano"] = SynthPatch(
        name="bright_piano",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 8, 10, 12, 14, 16, 20), rolloff=1.1, damping=0.5
        ),
        attack_s=0.004, decay_s=2.0, sustain=0.18, release_s=0.16,
        attack_noise=0.12, stereo_width=0.10, gain=0.24,
        inharmonicity=0.00015, velocity_brightness=0.8,
    )
    patches["electric_piano"] = SynthPatch(
        name="electric_piano",
        partials=(
            (1.0, 1.0, 0.12),
            (2.0, 0.32, 0.25),
            (3.0, 0.13, 0.45),
            (4.0, 0.30, 0.7),
            (7.0, 0.08, 1.1),
            (9.0, 0.04, 1.4),
        ),
        attack_s=0.006, decay_s=1.6, sustain=0.36, release_s=0.28,
        noise_level=0.0, attack_noise=0.04, stereo_width=0.16, gain=0.25,
        velocity_brightness=0.5,
    )
    patches["harpsichord"] = SynthPatch(
        name="harpsichord",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 10, 12), rolloff=1.0, damping=0.9),
        attack_s=0.002, decay_s=0.85, sustain=0.0, release_s=0.10,
        attack_noise=0.16, stereo_width=0.08, gain=0.21,
        velocity_brightness=0.35,
    )
    patches["guitar"] = SynthPatch(
        name="guitar",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 10), rolloff=1.25, damping=0.6),
        attack_s=0.003, decay_s=1.3, sustain=0.12, release_s=0.14,
        attack_noise=0.15, stereo_width=0.08, gain=0.26,
        inharmonicity=0.00008, velocity_brightness=0.65,
    )
    patches["bass"] = SynthPatch(
        name="bass",
        partials=_partials((1, 2, 3, 4, 5, 6, 8), rolloff=1.5, damping=0.4),
        attack_s=0.006, decay_s=0.8, sustain=0.35, release_s=0.12,
        attack_noise=0.05, stereo_width=0.0, gain=0.30,
        velocity_brightness=0.45,
    )
    patches["strings_solo"] = SynthPatch(
        name="strings_solo",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14), rolloff=1.35, damping=0.05
        ),
        attack_s=0.075, decay_s=0.35, sustain=0.86, release_s=0.20,
        vibrato_rate_hz=5.3, vibrato_cents=9.0, vibrato_delay_s=0.16,
        noise_level=0.018, noise_center_hz=2400.0, noise_octaves=1.1,
        attack_noise=0.035, stereo_width=0.10, gain=0.20,
        velocity_brightness=0.5,
    )
    patches["strings_ensemble"] = SynthPatch(
        name="strings_ensemble",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16),
            rolloff=1.4,
            damping=0.04,
        ),
        attack_s=0.11, decay_s=0.4, sustain=0.9, release_s=0.30,
        vibrato_rate_hz=5.1, vibrato_cents=6.0, vibrato_delay_s=0.2,
        noise_level=0.015, noise_center_hz=2600.0, noise_octaves=1.2,
        attack_noise=0.03, stereo_width=0.55, detune_cents=4.5, ensemble=True,
        gain=0.16, velocity_brightness=0.5,
    )
    patches["violin"] = SynthPatch(
        name="violin",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16),
            rolloff=1.25,
            damping=0.05,
        ),
        attack_s=0.065, decay_s=0.3, sustain=0.88, release_s=0.20,
        vibrato_rate_hz=5.4, vibrato_cents=12.0, vibrato_delay_s=0.15,
        noise_level=0.02, noise_center_hz=2800.0, noise_octaves=1.0,
        attack_noise=0.045, stereo_width=0.12, gain=0.21,
        formant_hz=(2800.0,), formant_gain=0.35, velocity_brightness=0.55,
    )
    patches["viola"] = SynthPatch(
        name="viola",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12), rolloff=1.35, damping=0.05
        ),
        attack_s=0.075, decay_s=0.32, sustain=0.87, release_s=0.21,
        vibrato_rate_hz=5.2, vibrato_cents=8.0, vibrato_delay_s=0.16,
        noise_level=0.02, noise_center_hz=2000.0, noise_octaves=1.0,
        attack_noise=0.035, stereo_width=0.12, gain=0.21,
        formant_hz=(1900.0,), formant_gain=0.3, velocity_brightness=0.5,
    )
    patches["cello"] = SynthPatch(
        name="cello",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12), rolloff=1.4, damping=0.04
        ),
        attack_s=0.085, decay_s=0.35, sustain=0.88, release_s=0.23,
        vibrato_rate_hz=5.0, vibrato_cents=7.0, vibrato_delay_s=0.18,
        noise_level=0.02, noise_center_hz=1500.0, noise_octaves=1.0,
        attack_noise=0.03, stereo_width=0.15, gain=0.23,
        formant_hz=(1100.0,), formant_gain=0.35, velocity_brightness=0.5,
    )
    patches["contrabass"] = SynthPatch(
        name="contrabass",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8), rolloff=1.55, damping=0.03),
        attack_s=0.10, decay_s=0.4, sustain=0.86, release_s=0.26,
        vibrato_rate_hz=4.6, vibrato_cents=5.0, vibrato_delay_s=0.2,
        noise_level=0.018, noise_center_hz=900.0, noise_octaves=0.9,
        attack_noise=0.025, stereo_width=0.12, gain=0.25,
        velocity_brightness=0.4,
    )
    patches["flute"] = SynthPatch(
        name="flute",
        partials=((1.0, 1.0, 0.02), (2.0, 0.28, 0.06), (3.0, 0.11, 0.12),
                  (4.0, 0.045, 0.18), (5.0, 0.02, 0.25)),
        attack_s=0.045, decay_s=0.25, sustain=0.86, release_s=0.16,
        vibrato_rate_hz=5.0, vibrato_cents=7.0, vibrato_delay_s=0.18,
        noise_level=0.055, noise_center_hz=3200.0, noise_octaves=1.3,
        attack_noise=0.07, stereo_width=0.10, gain=0.24,
        velocity_brightness=0.45,
    )
    patches["oboe"] = SynthPatch(
        name="oboe",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 9, 10), rolloff=1.2, damping=0.02),
        attack_s=0.025, decay_s=0.2, sustain=0.82, release_s=0.11,
        vibrato_rate_hz=5.3, vibrato_cents=5.0, vibrato_delay_s=0.2,
        noise_level=0.015, noise_center_hz=2600.0, noise_octaves=1.0,
        attack_noise=0.04, stereo_width=0.10, gain=0.18,
        formant_hz=(1500.0, 3000.0), formant_gain=0.45,
        velocity_brightness=0.55,
    )
    patches["clarinet"] = SynthPatch(
        name="clarinet",
        partials=((1.0, 1.0, 0.02), (3.0, 0.38, 0.05), (5.0, 0.17, 0.10),
                  (7.0, 0.08, 0.16), (2.0, 0.12, 0.04), (9.0, 0.04, 0.2)),
        attack_s=0.03, decay_s=0.22, sustain=0.84, release_s=0.12,
        vibrato_rate_hz=4.9, vibrato_cents=4.0, vibrato_delay_s=0.25,
        noise_level=0.02, noise_center_hz=2400.0, noise_octaves=0.9,
        attack_noise=0.03, stereo_width=0.08, gain=0.20,
        velocity_brightness=0.45,
    )
    patches["bassoon"] = SynthPatch(
        name="bassoon",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 9, 10), rolloff=1.25, damping=0.03),
        attack_s=0.04, decay_s=0.25, sustain=0.83, release_s=0.14,
        vibrato_rate_hz=4.8, vibrato_cents=4.0, vibrato_delay_s=0.22,
        noise_level=0.02, noise_center_hz=1700.0, noise_octaves=1.0,
        attack_noise=0.04, stereo_width=0.10, gain=0.21,
        formant_hz=(500.0, 1200.0), formant_gain=0.4,
        velocity_brightness=0.45,
    )
    patches["brass"] = SynthPatch(
        name="brass",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), rolloff=1.1, damping=0.04),
        attack_s=0.045, decay_s=0.25, sustain=0.82, release_s=0.15,
        vibrato_rate_hz=5.0, vibrato_cents=3.0, vibrato_delay_s=0.25,
        noise_level=0.018, noise_center_hz=1800.0, noise_octaves=1.0,
        attack_noise=0.07, stereo_width=0.14, gain=0.21,
        velocity_brightness=0.85,
    )
    patches["brass_soft"] = SynthPatch(
        name="brass_soft",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 9, 10), rolloff=1.35, damping=0.04),
        attack_s=0.07, decay_s=0.3, sustain=0.85, release_s=0.20,
        vibrato_rate_hz=4.7, vibrato_cents=3.0, vibrato_delay_s=0.3,
        noise_level=0.018, noise_center_hz=1300.0, noise_octaves=1.0,
        attack_noise=0.04, stereo_width=0.16, gain=0.21,
        velocity_brightness=0.55,
    )
    patches["harp"] = SynthPatch(
        name="harp",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 9, 10), rolloff=1.45, damping=0.55),
        attack_s=0.004, decay_s=2.0, sustain=0.08, release_s=0.28,
        attack_noise=0.06, stereo_width=0.22, gain=0.24,
        velocity_brightness=0.55,
    )
    patches["choir"] = SynthPatch(
        name="choir",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16),
            rolloff=1.3,
            damping=0.02,
        ),
        attack_s=0.14, decay_s=0.4, sustain=0.9, release_s=0.35,
        vibrato_rate_hz=5.0, vibrato_cents=6.0, vibrato_delay_s=0.25,
        noise_level=0.035, noise_center_hz=2200.0, noise_octaves=1.2,
        attack_noise=0.05, stereo_width=0.6, detune_cents=7.0, ensemble=True,
        gain=0.15, formant_hz=(700.0, 1150.0, 2600.0), formant_gain=0.7,
        velocity_brightness=0.35,
    )
    patches["synth_pad"] = SynthPatch(
        name="synth_pad",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 14, 16), rolloff=1.2, damping=0.05
        ),
        attack_s=0.24, decay_s=0.5, sustain=0.92, release_s=0.45,
        vibrato_rate_hz=4.2, vibrato_cents=5.0, vibrato_delay_s=0.3,
        noise_level=0.02, noise_center_hz=1200.0, noise_octaves=1.2,
        attack_noise=0.03, stereo_width=0.65, detune_cents=8.0, ensemble=True,
        gain=0.16, velocity_brightness=0.45,
    )
    patches["synth_lead"] = SynthPatch(
        name="synth_lead",
        partials=_partials(
            (1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 14, 16), rolloff=1.05, damping=0.08
        ),
        attack_s=0.012, decay_s=0.25, sustain=0.78, release_s=0.12,
        vibrato_rate_hz=5.5, vibrato_cents=8.0, vibrato_delay_s=0.14,
        noise_level=0.006, noise_center_hz=1500.0, noise_octaves=1.2,
        attack_noise=0.02, stereo_width=0.35, detune_cents=5.0, ensemble=True,
        gain=0.18, velocity_brightness=0.75,
    )
    patches["organ"] = SynthPatch(
        name="organ",
        partials=((0.5, 0.35, 0.0), (1.0, 1.0, 0.0), (1.5, 0.4, 0.0), (2.0, 0.6, 0.0),
                  (3.0, 0.3, 0.0), (4.0, 0.22, 0.0), (6.0, 0.12, 0.0), (8.0, 0.08, 0.0)),
        attack_s=0.018, decay_s=0.1, sustain=0.94, release_s=0.12,
        vibrato_rate_hz=6.2, vibrato_cents=3.0, vibrato_delay_s=0.1,
        noise_level=0.008, noise_center_hz=900.0, noise_octaves=1.5,
        attack_noise=0.02, stereo_width=0.28, ensemble=False, gain=0.18,
        velocity_brightness=0.25,
    )
    patches["chromatic_percussion"] = SynthPatch(
        name="chromatic_percussion",
        partials=((1.0, 1.0, 0.25), (2.76, 0.35, 0.8), (5.4, 0.16, 1.5),
                  (8.93, 0.08, 2.3), (4.0, 0.12, 1.1)),
        attack_s=0.003, decay_s=1.4, sustain=0.05, release_s=0.25,
        attack_noise=0.06, stereo_width=0.18, gain=0.21,
        velocity_brightness=0.55,
    )
    patches["mallet"] = SynthPatch(
        name="mallet",
        partials=((1.0, 1.0, 0.2), (4.0, 0.18, 0.8), (9.2, 0.06, 1.6)),
        attack_s=0.003, decay_s=0.7, sustain=0.04, release_s=0.14,
        attack_noise=0.07, stereo_width=0.14, gain=0.23,
        velocity_brightness=0.45,
    )
    patches["ethnic_plucked"] = SynthPatch(
        name="ethnic_plucked",
        partials=_partials((1, 2, 3, 4, 5, 6, 7, 8, 10, 12), rolloff=1.2, damping=0.8),
        attack_s=0.004, decay_s=1.1, sustain=0.08, release_s=0.14,
        attack_noise=0.12, stereo_width=0.12, gain=0.24,
        velocity_brightness=0.65,
    )
    patches["ethnic_wind"] = SynthPatch(
        name="ethnic_wind",
        partials=_partials((1, 2, 3, 4, 5, 6, 8, 10), rolloff=1.25, damping=0.04),
        attack_s=0.05, decay_s=0.3, sustain=0.85, release_s=0.18,
        vibrato_rate_hz=5.6, vibrato_cents=12.0, vibrato_delay_s=0.13,
        noise_level=0.06, noise_center_hz=2600.0, noise_octaves=1.1,
        attack_noise=0.08, stereo_width=0.12, gain=0.21,
        velocity_brightness=0.55,
    )
    patches["sfx"] = SynthPatch(
        name="sfx",
        partials=_partials((1, 1.5, 2, 3.1, 4.7, 6.2), rolloff=1.3, damping=0.2),
        attack_s=0.03, decay_s=0.8, sustain=0.5, release_s=0.35,
        noise_level=0.18, noise_center_hz=900.0, noise_octaves=1.8,
        attack_noise=0.25, stereo_width=0.45, detune_cents=12.0, ensemble=True,
        gain=0.16, velocity_brightness=0.4,
    )
    return patches


_PATCHES = _make_patches()

_BUILTIN_PROFILE = {
    "osc.piano": "piano",
    "osc.electric-piano": "electric_piano",
    "osc.harpsichord": "harpsichord",
    "osc.guitar": "guitar",
    "osc.bass": "bass",
    "osc.strings": "strings_ensemble",
    "osc.violin": "violin",
    "osc.viola": "viola",
    "osc.cello": "cello",
    "osc.contrabass": "contrabass",
    "osc.flute": "flute",
    "osc.oboe": "oboe",
    "osc.clarinet": "clarinet",
    "osc.bassoon": "bassoon",
    "osc.horn": "brass_soft",
    "osc.trumpet": "brass",
    "osc.trombone": "brass",
    "osc.tuba": "brass_soft",
    "osc.harp": "harp",
    "osc.choir": "choir",
    "osc.synth-pad": "synth_pad",
    "osc.synth-lead": "synth_lead",
    "osc.organ": "organ",
}


def _profile_from_program(program: int) -> str:
    family = program // 8
    if family == 0:
        return "bright_piano" if program in (1, 2, 3) else (
            "electric_piano" if program in (4, 5) else (
                "harpsichord" if program in (6, 7) else "piano"
            )
        )
    if family == 1:
        return "mallet" if program in (9, 10, 11, 12, 13, 14) else "chromatic_percussion"
    if family == 2:
        return "organ"
    if family == 3:
        return "guitar"
    if family == 4:
        return "bass"
    if family == 5:
        if program < 48:
            return "strings_solo" if program in (40, 41, 42, 43, 44, 45) else "strings_ensemble"
        return "strings_ensemble"
    if family == 6:
        if program in (52, 53, 54, 55):
            return "choir"
        return "strings_ensemble"
    if family == 7:
        return "brass_soft" if program in (56, 57, 58, 60, 61, 62, 63) else "brass"
    if family == 8:
        return "clarinet" if program in (71, 72) else ("bassoon" if program in (70, 71) else "oboe")
    if family == 9:
        return "flute" if program in (72, 73) else ("clarinet" if program in (74, 75) else "flute")
    if family == 10:
        return "synth_lead"
    if family == 11:
        return "synth_pad"
    if family == 12:
        return "sfx"
    if family == 13:
        return "ethnic_plucked" if program < 108 else "ethnic_wind"
    if family == 14:
        return "mallet"
    return "sfx"


def _profile_from_family(family: str) -> str:
    low = family.lower()
    if "piano" in low:
        return "piano"
    if "chromatic" in low:
        return "chromatic_percussion"
    if "organ" in low:
        return "organ"
    if "guitar" in low or "pluck" in low:
        return "guitar"
    if "bass" in low:
        return "bass"
    if "violin" in low:
        return "violin"
    if "viola" in low:
        return "viola"
    if "cello" in low:
        return "cello"
    if "string" in low:
        return "strings_ensemble"
    if "choir" in low or "vocal" in low or "voice" in low:
        return "choir"
    if "flute" in low or "pipe" in low:
        return "flute"
    if "oboe" in low or "reed" in low:
        return "oboe"
    if "clarinet" in low:
        return "clarinet"
    if "bassoon" in low:
        return "bassoon"
    if "brass" in low or "trumpet" in low or "trombone" in low:
        return "brass"
    if "horn" in low or "tuba" in low:
        return "brass_soft"
    if "harp" in low:
        return "harp"
    if "pad" in low:
        return "synth_pad"
    if "lead" in low or "synth" in low:
        return "synth_lead"
    if "percussion" in low or "drum" in low:
        return "mallet"
    return "piano"


def patch_for(
    instrument_id: str | None = None,
    *,
    program: int | None = None,
    family: str | None = None,
    name: str = "",
) -> SynthPatch:
    """Resolve a deterministic synthesis patch for an instrument identity."""
    if instrument_id in _BUILTIN_PROFILE:
        return _PATCHES[_BUILTIN_PROFILE[instrument_id]]
    if instrument_id and instrument_id.startswith("gm.program."):
        try:
            gm_program = int(instrument_id.rsplit(".", 1)[1])
        except ValueError:
            gm_program = program if program is not None else 0
        return _PATCHES[_profile_from_program(gm_program)]
    if program is not None and instrument_id and (
        instrument_id.startswith("gm.") or instrument_id.startswith("sfz.")
    ):
        return _PATCHES[_profile_from_program(program)]
    if instrument_id:
        low = instrument_id.lower()
        if "piano" in low:
            return _PATCHES["piano"]
        if "violin" in low:
            return _PATCHES["violin"]
        if "viola" in low:
            return _PATCHES["viola"]
        if "cello" in low:
            return _PATCHES["cello"]
        if "string" in low:
            return _PATCHES["strings_ensemble"]
        if "flute" in low:
            return _PATCHES["flute"]
        if "oboe" in low:
            return _PATCHES["oboe"]
        if "clarinet" in low:
            return _PATCHES["clarinet"]
        if "bassoon" in low:
            return _PATCHES["bassoon"]
        if "trumpet" in low or "brass" in low:
            return _PATCHES["brass"]
        if "horn" in low or "tuba" in low:
            return _PATCHES["brass_soft"]
        if "harp" in low:
            return _PATCHES["harp"]
        if "choir" in low:
            return _PATCHES["choir"]
        if "guitar" in low or "pipa" in low or "guzheng" in low:
            return _PATCHES["guitar"]
        if "bass" in low:
            return _PATCHES["bass"]
        if "organ" in low:
            return _PATCHES["organ"]
        if "pad" in low:
            return _PATCHES["synth_pad"]
        if "lead" in low or "synth" in low:
            return _PATCHES["synth_lead"]
        if "drum" in low:
            return _PATCHES["mallet"]
        if "erhu" in low or "dizi" in low:
            return _PATCHES["ethnic_wind"]
    if family:
        return _PATCHES[_profile_from_family(family)]
    if name:
        return _PATCHES[_profile_from_family(name)]
    return _PATCHES["piano"]


def instrument_kind(resolution: InstrumentResolution) -> str:
    """Classify a resolved instrument as drums, percussion or pitched."""
    instrument_id = resolution.instrument
    if resolution.drum_kit is not None or instrument_id == "osc.drums":
        return "drums"
    if instrument_id == "osc.percussion":
        return "percussion"
    if resolution.program is not None and 112 <= resolution.program <= 119:
        if instrument_id.startswith("gm.program."):
            return "pitched_percussion"
    return "pitched"


# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

_JUST_MAJOR_CENTS = (
    0.0, 11.73, 3.91, 15.64, -13.69, -1.96, -9.78, 1.96, 13.69, -15.64, -3.91, -11.73,
)
_PYTHAGOREAN_CENTS = (
    0.0, 13.69, 3.91, -5.87, 7.82, -1.96, 11.73, 1.96, 15.64, 5.87, -3.91, 9.78,
)
_MEAN_TONE_CENTS = (
    0.0, -24.0, -6.8, -17.1, -10.2, 0.0, -17.1, -10.2, 0.0, -17.1, -6.8, -24.0,
)


def tuning_offset_cents(tuning: Tuning | None, midi: int) -> float:
    """Return the tuning offset in cents relative to 12-TET at A4=440 Hz."""
    if tuning is None:
        return 0.0
    offset = 1200.0 * math.log2(tuning.a4_hz / 440.0) + tuning.reference_cents
    pc = midi % 12
    if tuning.temperament == "custom" and tuning.cents_offsets:
        offset += tuning.cents_offsets[pc]
    elif tuning.temperament == "just":
        offset += _JUST_MAJOR_CENTS[pc]
    elif tuning.temperament == "pythagorean":
        offset += _PYTHAGOREAN_CENTS[pc]
    elif tuning.temperament == "mean_tone":
        offset += _MEAN_TONE_CENTS[pc]
    return offset


# ---------------------------------------------------------------------------
# Envelopes and pitched synthesis
# ---------------------------------------------------------------------------


def _envelope_segment(
    gate_samples: int,
    release_samples: int,
    offset_samples: int,
    length: int,
    sample_rate: int,
    patch: SynthPatch,
    *,
    attack_scale: float = 1.0,
    release_scale: float = 1.0,
) -> np.ndarray:
    idx = offset_samples + np.arange(length, dtype=np.float64)
    attack = max(1.0, patch.attack_s * sample_rate * attack_scale)
    decay = max(1.0, patch.decay_s * sample_rate)
    gate = float(gate_samples)
    release = max(1.0, release_samples * release_scale)
    clamped = np.clip(idx, 0.0, gate)
    attack_phase = np.clip(clamped / attack, 0.0, 1.0)
    attack_curve = np.sin(0.5 * math.pi * attack_phase) ** 2
    decay_phase = np.clip((clamped - attack) / decay, 0.0, 1.0)
    if patch.sustain >= 0.999:
        decay_curve = np.ones_like(decay_phase)
    else:
        numerator = np.exp(-4.0 * decay_phase) - math.exp(-4.0)
        decay_curve = patch.sustain + (1.0 - patch.sustain) * numerator / (
            1.0 - math.exp(-4.0)
        )
    env = attack_curve * decay_curve
    if release_samples > 0:
        release_pos = np.clip((idx - gate) / release, 0.0, 1.0)
        release_curve = 0.5 * (1.0 + np.cos(math.pi * release_pos))
        env = np.where(idx >= gate, env * release_curve, env)
    env = np.where(idx >= gate + release, 0.0, env)
    return np.where(idx < 0, 0.0, env)


def _phase_curve(
    base_freq: float,
    offset_samples: int,
    length: int,
    sample_rate: int,
    *,
    bend_curve: np.ndarray | None,
    vibrato_cents: float,
    mod_curve: np.ndarray | None,
    vib_rate: float,
    vib_delay_s: float,
    tuning_cents: float,
    detune_cents: float,
) -> np.ndarray:
    dt = 1.0 / sample_rate
    t0 = offset_samples / sample_rate
    t_local = t0 + np.arange(length, dtype=np.float64) * dt
    cents = np.full(length, tuning_cents + detune_cents, dtype=np.float64)
    if bend_curve is not None:
        cents = cents + bend_curve * 100.0
    depth = np.full(length, vibrato_cents, dtype=np.float64)
    if mod_curve is not None:
        depth = depth + mod_curve
    if np.any(depth > 0):
        ramp = np.clip((t_local - vib_delay_s) / 0.12, 0.0, 1.0)
        vibrato = depth * ramp * np.sin(2.0 * math.pi * vib_rate * t_local)
        cents = cents + vibrato
    mult = np.power(2.0, cents / 1200.0)
    if np.all(mult == mult[0]):
        phase = 2.0 * math.pi * base_freq * (t0 + np.arange(length) * dt * mult[0])
    else:
        integral = np.empty(length, dtype=np.float64)
        integral[0] = 0.0
        if length > 1:
            integral[1:] = np.cumsum(mult[:-1]) * dt
        phase = 2.0 * math.pi * base_freq * (t0 + integral)
    return phase


def _articulation_factors(
    articulation: str | None,
    patch: SynthPatch,
) -> tuple[float, float, float, float, float]:
    """Return (attack_scale, release_scale, damping_scale, brightness, gain)."""
    kind = (articulation or "").lower()
    if kind in ("pizzicato", "pizz"):
        return 1.0, 0.55, 3.2, 1.15, 0.95
    if kind in ("spiccato", "staccato", "staccatissimo", "muted", "marcato"):
        damping = 1.5 if kind in ("spiccato", "staccato") else 1.2
        if kind == "muted":
            damping = 1.8
        brightness = 1.2 if kind in ("spiccato", "staccato", "marcato") else 0.55
        gain = {"spiccato": 1.05, "staccato": 0.95, "marcato": 1.12}.get(kind, 0.9)
        attack = 0.7 if kind in ("spiccato", "staccato") else 1.0
        return attack, 0.65, damping, brightness, gain
    if kind in ("legato", "slur"):
        return 1.15, 1.25, 0.95, 1.0, 1.0
    if kind in ("tenuto",):
        return 1.0, 1.15, 0.9, 1.0, 1.0
    if kind in ("accent",):
        return 0.9, 1.0, 1.0, 1.15, 1.16
    if kind in ("tremolo",):
        return 1.0, 1.0, 1.0, 1.05, 1.0
    if kind in ("hit", "sustain"):
        return 1.0, 1.0, 1.0, 1.0, 1.0
    return 1.0, 1.0, 1.0, 1.0, 1.0


def _synthesize_pitched_segment(
    patch: SynthPatch,
    *,
    midi: int,
    velocity: int,
    gate_samples: int,
    offset_samples: int,
    length: int,
    sample_rate: int,
    articulation: str | None,
    bend_curve: np.ndarray | None,
    mod_curve: np.ndarray | None,
    vibrato_cents: float,
    vibrato_rate_hz: float,
    vibrato_delay_s: float,
    tuning_cents: float,
    seed: int,
    release_samples: int,
) -> np.ndarray:
    if length <= 0:
        return np.zeros((0, 2), dtype=np.float64)
    vel = max(1, min(127, int(velocity))) / 127.0
    attack_scale, release_scale, damping_scale, brightness, gain_factor = (
        _articulation_factors(articulation, patch)
    )
    gate = max(1, gate_samples)
    release = max(1, int(round(release_samples * release_scale)))
    # Update the envelope's release with the scaled release window.
    env = _envelope_segment(
        gate,
        release,
        offset_samples,
        length,
        sample_rate,
        patch,
        attack_scale=attack_scale,
        release_scale=release_scale,
    )
    dt = 1.0 / sample_rate
    t_local = (offset_samples + np.arange(length, dtype=np.float64)) * dt
    base_cents = tuning_offset_cents(None, midi)
    # Convert MIDI to 12-TET frequency plus patch-independent tuning cents.
    freq = 440.0 * (2.0 ** ((midi - 69 + base_cents / 100.0) / 12.0))
    if patch.ensemble and patch.detune_cents > 0:
        left_phase = _phase_curve(
            freq,
            offset_samples,
            length,
            sample_rate,
            bend_curve=bend_curve,
            vibrato_cents=vibrato_cents,
            mod_curve=mod_curve,
            vib_rate=vibrato_rate_hz,
            vib_delay_s=vibrato_delay_s,
            tuning_cents=tuning_cents,
            detune_cents=-patch.detune_cents * 0.5,
        )
        right_phase = _phase_curve(
            freq,
            offset_samples,
            length,
            sample_rate,
            bend_curve=bend_curve,
            vibrato_cents=vibrato_cents,
            mod_curve=mod_curve,
            vib_rate=vibrato_rate_hz,
            vib_delay_s=vibrato_delay_s,
            tuning_cents=tuning_cents,
            detune_cents=patch.detune_cents * 0.5,
        )
    else:
        left_phase = _phase_curve(
            freq,
            offset_samples,
            length,
            sample_rate,
            bend_curve=bend_curve,
            vibrato_cents=vibrato_cents,
            mod_curve=mod_curve,
            vib_rate=vibrato_rate_hz,
            vib_delay_s=vibrato_delay_s,
            tuning_cents=tuning_cents,
            detune_cents=patch.detune_cents,
        )
        right_phase = left_phase
    brightness_curve = brightness * (
        0.35 + patch.velocity_brightness * (0.45 + 0.55 * vel)
    )
    left = np.zeros(length, dtype=np.float64)
    right = np.zeros(length, dtype=np.float64)
    phase_offset = _seed("phase", midi, patch.name) % 6283 / 1000.0
    for partial_index, (ratio, amplitude, damping) in enumerate(patch.partials):
        effective_ratio = ratio
        if patch.inharmonicity:
            effective_ratio = ratio * math.sqrt(1.0 + patch.inharmonicity * ratio * ratio)
        if freq * effective_ratio >= 0.46 * sample_rate:
            continue
        weight = amplitude * vel ** (1.0 - 0.25 * patch.velocity_brightness)
        if ratio > 1.0:
            weight *= brightness_curve ** (ratio - 1.0)
        if patch.formant_hz and patch.formant_gain > 0:
            partial_hz = freq * effective_ratio
            proximity = max(
                math.exp(-0.5 * (math.log2(max(partial_hz, 1.0) / center) / 0.35) ** 2)
                for center in patch.formant_hz
            )
            weight *= 1.0 + patch.formant_gain * proximity
        partial_decay = np.exp(-damping * damping_scale * t_local)
        offset = phase_offset + 0.41 * partial_index
        wl = left_phase * effective_ratio + offset
        if patch.ensemble and patch.detune_cents > 0:
            wr = right_phase * effective_ratio + offset + 0.3
        elif patch.stereo_width > 0:
            wr = wl + patch.stereo_width * 0.85 * effective_ratio
        else:
            wr = wl
        left += weight * np.sin(wl) * partial_decay
        if right_phase is left_phase and wr is wl:
            pass
        else:
            right += weight * np.sin(wr) * partial_decay
    if right_phase is left_phase and patch.stereo_width <= 0:
        right = left.copy()
    elif patch.ensemble and patch.detune_cents > 0:
        # Keep the two detuned layers as opposite sides with slight cross-feed.
        left, right = left * 0.92 + right * 0.08, right * 0.92 + left * 0.08
    left *= env
    right *= env
    # Attack / breath noise.
    noise_total = patch.attack_noise * (0.4 + 0.6 * vel)
    if patch.noise_level > 0:
        noise_total = max(noise_total, patch.noise_level)
    if noise_total > 0:
        rng = _rng("noise", seed, midi, patch.name)
        noise = _band_noise(
            length,
            sample_rate,
            rng,
            center_hz=patch.noise_center_hz,
            octaves=patch.noise_octaves,
            offset_samples=offset_samples,
        )
        transient = np.exp(-t_local / 0.004) * patch.attack_noise * (0.5 + 0.5 * vel)
        sustained = patch.noise_level * (0.5 + 0.5 * vel)
        noise_gain = (transient + sustained) * env
        left += noise * noise_gain
        right += noise * noise_gain * (0.92 if patch.stereo_width > 0 else 1.0)
    if articulation and articulation.lower() == "tremolo":
        tremolo = 0.78 + 0.22 * np.sin(2.0 * math.pi * 13.0 * t_local)
        left *= tremolo
        right *= tremolo
    gain = patch.gain * gain_factor * (0.25 + 0.75 * vel ** 1.25)
    if articulation and articulation.lower() == "muted":
        gain *= 0.8
    left *= gain
    right *= gain
    return np.stack((left, right), axis=1)


def synthesize_note(
    midi: int,
    duration_seconds: float,
    *,
    instrument_id: str = "osc.piano",
    program: int | None = None,
    family: str | None = None,
    velocity: int = 90,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    articulation: str | None = None,
    vibrato_cents: float = 0.0,
    vibrato_rate_hz: float | None = None,
    tuning: Tuning | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Synthesize one stereo note (for tests and simple previews)."""
    if duration_seconds <= 0:
        raise ValueError("Note duration must be positive")
    patch = patch_for(instrument_id, program=program, family=family)
    gate = max(1, int(round(duration_seconds * sample_rate)))
    release = max(1, int(round(patch.release_s * sample_rate)))
    tuning_cents = tuning_offset_cents(tuning, midi)
    return _synthesize_pitched_segment(
        patch,
        midi=midi,
        velocity=velocity,
        gate_samples=gate,
        offset_samples=0,
        length=gate + release,
        sample_rate=sample_rate,
        articulation=articulation,
        bend_curve=None,
        mod_curve=None,
        vibrato_cents=vibrato_cents or patch.vibrato_cents,
        vibrato_rate_hz=vibrato_rate_hz or patch.vibrato_rate_hz,
        vibrato_delay_s=patch.vibrato_delay_s,
        tuning_cents=tuning_cents,
        seed=seed,
        release_samples=release,
    )


# ---------------------------------------------------------------------------
# Percussion recipes
# ---------------------------------------------------------------------------

_DRUM_CATEGORIES: dict[int, str] = {
    35: "kick", 36: "kick",
    37: "rim", 38: "snare", 39: "clap", 40: "snare",
    41: "tom_low", 43: "tom_low", 45: "tom_mid", 47: "tom_mid", 48: "tom_mid",
    50: "tom_high",
    42: "closed_hat", 44: "pedal_hat", 46: "open_hat",
    49: "crash", 57: "crash", 55: "splash", 52: "china",
    51: "ride", 59: "ride", 53: "ride_bell",
    54: "tambourine", 56: "cowbell", 58: "bongo_low", 60: "bongo_high",
    61: "conga_low", 62: "conga_mid", 63: "conga_high", 64: "conga_high",
    65: "timbale_low", 66: "timbale_high", 67: "agogo_low", 68: "agogo_high",
    69: "cabasa", 70: "maraca", 71: "whistle_short", 72: "whistle_long",
    73: "guiro_short", 74: "guiro_long", 75: "clave", 76: "clave",
    77: "woodblock_low", 78: "woodblock_high", 79: "cuica",
    80: "triangle_mute", 81: "triangle_open", 82: "shaker", 83: "jingle_bell",
    84: "belltree", 85: "castanet", 86: "surdo_mute", 87: "surdo_open",
}


def _drum_category_from_name(name: str) -> str:
    low = name.lower()
    if "kick" in low:
        return "kick"
    if "side stick" in low or "rim" in low:
        return "rim"
    if "clap" in low:
        return "clap"
    if "snare" in low:
        return "snare"
    if "pedal" in low and "hat" in low:
        return "pedal_hat"
    if "open" in low and "hat" in low:
        return "open_hat"
    if "hi-hat" in low or "hat" in low:
        return "closed_hat"
    if "crash" in low:
        return "crash"
    if "splash" in low:
        return "splash"
    if "china" in low or "chinese" in low:
        return "china"
    if "ride" in low and "bell" in low:
        return "ride_bell"
    if "ride" in low:
        return "ride"
    if "floor tom" in low or "low tom" in low:
        return "tom_low"
    if "high tom" in low or "high floor" in low:
        return "tom_high"
    if "tom" in low:
        return "tom_mid"
    if "tambourine" in low:
        return "tambourine"
    if "cowbell" in low:
        return "cowbell"
    if "bongo" in low:
        return "bongo_high" if "high" in low else "bongo_low"
    if "conga" in low:
        if "high" in low:
            return "conga_high"
        if "slap" in low or "open" in low:
            return "conga_mid"
        return "conga_low"
    if "timbale" in low:
        return "timbale_high" if "high" in low else "timbale_low"
    if "agogo" in low:
        return "agogo_high" if "high" in low else "agogo_low"
    if "cabasa" in low:
        return "cabasa"
    if "maraca" in low:
        return "maraca"
    if "whistle" in low:
        return "whistle_short"
    if "guiro" in low:
        return "guiro_short"
    if "clave" in low:
        return "clave"
    if "wood" in low:
        return "woodblock_high" if "high" in low else "woodblock_low"
    if "cuica" in low:
        return "cuica"
    if "triangle" in low:
        return "triangle_open" if "open" in low else "triangle_mute"
    if "shaker" in low:
        return "shaker"
    if "jingle" in low or "bell" in low and "tree" not in low:
        return "jingle_bell"
    if "belltree" in low or "bell tree" in low:
        return "belltree"
    if "castanet" in low:
        return "castanet"
    if "surdo" in low:
        return "surdo_open" if "open" in low else "surdo_mute"
    return "generic"


def _percussion_category(midi: int, kit: str = "standard") -> str:
    try:
        mapping = drum_kit_note_map(kit)
    except ValueError:
        mapping = {}
    if midi in mapping:
        category = _drum_category_from_name(mapping[midi])
        if category != "generic":
            return category
    return _DRUM_CATEGORIES.get(midi, "generic")


def _pan_stereo(mono: np.ndarray, pan: float = 0.0) -> np.ndarray:
    pan = max(-1.0, min(1.0, pan))
    left_gain = math.cos((pan + 1.0) * math.pi / 4.0)
    right_gain = math.sin((pan + 1.0) * math.pi / 4.0)
    return np.stack((mono * left_gain, mono * right_gain), axis=1) * math.sqrt(2.0)


def _metal_partials(
    length: int,
    sample_rate: int,
    ratios: Sequence[float],
    base_hz: float,
    decay_s: float,
    rng: np.random.Generator,
) -> np.ndarray:
    t = np.arange(length, dtype=np.float64) / sample_rate
    signal = np.zeros(length, dtype=np.float64)
    for index, ratio in enumerate(ratios):
        freq = base_hz * ratio
        if freq < 0.45 * sample_rate:
            phase = 2.0 * math.pi * freq * t + index * 0.7
            signal += np.sin(phase) * np.exp(-t / (decay_s / (1.0 + 0.35 * index)))
    noise = _band_noise(
        length, sample_rate, rng, low_hz=max(1500.0, base_hz * 2.0), high_hz=12000.0
    )
    return signal / max(1, len(ratios)) + 0.55 * noise


def _percussion_mono(
    category: str,
    *,
    midi: int,
    velocity: int,
    sample_rate: int,
    seed: int,
    kit: str,
) -> tuple[np.ndarray, float, float]:
    """Return (mono_samples, pan, duration_seconds)."""
    vel = max(1, min(127, int(velocity))) / 127.0
    rng = _rng("drum", seed, midi, category, kit)
    if category == "kick":
        length = int(0.42 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, 155.0, 47.0, 0.035)
        env = np.exp(-t * 8.5)
        click = _band_noise(length, sample_rate, rng, low_hz=1200.0, high_hz=5000.0)
        click *= np.exp(-t / 0.004)
        signal = body * env + 0.18 * click
        return signal * vel ** 1.2, 0.0, 0.42
    if category == "snare":
        length = int(0.28 * sample_rate)
        t = np.arange(length) / sample_rate
        noise = _band_noise(length, sample_rate, rng, low_hz=650.0, high_hz=7500.0)
        tone = np.sin(2 * math.pi * 185.0 * t) * 0.55 + np.sin(2 * math.pi * 330.0 * t) * 0.25
        signal = noise * np.exp(-t * 16.0) + tone * np.exp(-t * 20.0)
        signal += 0.35 * np.exp(-t / 0.003) * _band_noise(
            length, sample_rate, rng, low_hz=2000.0, high_hz=8000.0
        )
        return signal * 0.5 * vel ** 1.25, 0.04, 0.28
    if category == "rim":
        length = int(0.08 * sample_rate)
        t = np.arange(length) / sample_rate
        body = np.sin(2 * math.pi * 880.0 * t) + 0.6 * np.sin(2 * math.pi * 1700.0 * t)
        click = _band_noise(length, sample_rate, rng, low_hz=1200.0, high_hz=5200.0)
        signal = body * np.exp(-t * 70.0) + 0.7 * click * np.exp(-t / 0.012)
        return signal * 0.28 * vel, -0.12, 0.08
    if category == "clap":
        length = int(0.30 * sample_rate)
        t = np.arange(length) / sample_rate
        base = _band_noise(length, sample_rate, rng, low_hz=850.0, high_hz=3800.0)
        env = np.zeros(length)
        for delay_s, amplitude in ((0.0, 0.65), (0.011, 0.8), (0.023, 0.7), (0.037, 0.95)):
            start = int(delay_s * sample_rate)
            if start < length:
                local_t = np.arange(length - start) / sample_rate
                env[start:] += amplitude * np.exp(-local_t / 0.018)
        signal = base * env * np.exp(-t * 4.0)
        return signal * 0.42 * vel ** 1.15, 0.08, 0.30
    if category in ("closed_hat", "pedal_hat", "open_hat"):
        duration = 0.38 if category == "open_hat" else 0.07
        length = int(duration * sample_rate)
        t = np.arange(length) / sample_rate
        noise = _band_noise(
            length, sample_rate, rng, low_hz=6500.0, high_hz=15000.0
        )
        metal = _metal_partials(
            length, sample_rate, (1.0, 1.47, 2.09, 2.83, 3.71), 4100.0, 0.09, rng
        )
        decay = 11.0 if category == "open_hat" else 78.0
        if category == "pedal_hat":
            decay = 105.0
        signal = (noise * 0.8 + metal * 0.55) * np.exp(-t * decay)
        gain = 0.30 if category != "pedal_hat" else 0.22
        return signal * gain * vel ** 1.1, 0.28 if category != "pedal_hat" else 0.10, duration
    if category.startswith("tom_"):
        base = {"tom_low": 95.0, "tom_mid": 130.0, "tom_high": 170.0}.get(category, 130.0)
        length = int(0.42 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, base * 1.6, base, 0.055)
        noise = _band_noise(length, sample_rate, rng, low_hz=800.0, high_hz=4500.0)
        signal = body * np.exp(-t * 9.0) + 0.16 * noise * np.exp(-t / 0.015)
        pan = {"tom_low": -0.35, "tom_mid": 0.0, "tom_high": 0.35}.get(category, 0.0)
        return signal * 0.55 * vel ** 1.2, pan, 0.42
    if category in ("crash", "splash", "china", "ride", "ride_bell", "belltree", "jingle_bell"):
        duration = {
            "crash": 1.1, "splash": 0.45, "china": 0.8, "ride": 0.9,
            "ride_bell": 1.0, "belltree": 1.1, "jingle_bell": 0.35,
        }.get(category, 0.6)
        length = int(duration * sample_rate)
        t = np.arange(length) / sample_rate
        if category == "jingle_bell":
            metal = _metal_partials(
                length, sample_rate, (1.0, 1.31, 1.83, 2.47, 3.12), 2400.0, 0.18, rng
            )
            env = np.exp(-t * 11.0) * (0.75 + 0.25 * np.sin(2 * math.pi * 28.0 * t))
            return metal * env * 0.28 * vel, 0.3, duration
        if category == "belltree":
            metal = _metal_partials(
                length, sample_rate, (1.0, 1.41, 2.03, 2.77, 3.53, 4.21), 1900.0, 0.7, rng
            )
            env = np.exp(-t * 3.2) * (0.7 + 0.3 * np.sin(2 * math.pi * 6.0 * t))
            return metal * env * 0.25 * vel, 0.25, duration
        if category == "ride_bell":
            metal = _metal_partials(
                length, sample_rate, (1.0, 1.52, 2.11, 2.83, 3.67), 2800.0, 0.55, rng
            )
            return metal * np.exp(-t * 4.5) * 0.32 * vel, 0.3, duration
        if category == "ride":
            metal = _metal_partials(
                length, sample_rate, (1.0, 1.49, 2.07, 2.63, 3.19), 1900.0, 0.38, rng
            )
            ping = np.sin(2 * math.pi * 3650.0 * t) * np.exp(-t * 14.0)
            return (metal * 0.85 + 0.15 * ping) * np.exp(-t * 3.4) * 0.26 * vel, 0.32, duration
        base = {"crash": 3200.0, "splash": 3900.0, "china": 2300.0}.get(category, 3000.0)
        metal = _metal_partials(
            length, sample_rate, (1.0, 1.37, 1.93, 2.51, 3.23, 4.07), base, 0.5, rng
        )
        noise = _band_noise(
            length, sample_rate, rng, low_hz=base, high_hz=13000.0
        )
        decay = {"crash": 4.0, "splash": 10.0, "china": 6.0}.get(category, 6.0)
        signal = (metal * 0.5 + noise * 0.8) * np.exp(-t * decay)
        return signal * 0.24 * vel, 0.3, duration
    if category in ("tambourine",):
        length = int(0.24 * sample_rate)
        t = np.arange(length) / sample_rate
        noise = _band_noise(length, sample_rate, rng, low_hz=5500.0, high_hz=13000.0)
        metal = _metal_partials(
            length, sample_rate, (1.0, 1.6, 2.3, 3.1), 3600.0, 0.12, rng
        )
        env = np.exp(-t * 18.0) * (0.65 + 0.35 * np.sin(2 * math.pi * 31.0 * t) ** 2)
        return (noise * 0.75 + metal * 0.4) * env * 0.28 * vel, 0.25, 0.24
    if category == "cowbell":
        length = int(0.19 * sample_rate)
        t = np.arange(length) / sample_rate
        tone = np.sin(2 * math.pi * 540.0 * t) + 0.8 * np.sin(2 * math.pi * 800.0 * t)
        tone += 0.25 * np.sign(tone)
        signal = tone * np.exp(-t * 22.0)
        return signal * 0.22 * vel, 0.12, 0.19
    if category.startswith(("conga_", "bongo_")):
        base = {
            "conga_low": 170.0, "conga_mid": 215.0, "conga_high": 270.0,
            "bongo_low": 245.0, "bongo_high": 330.0,
        }.get(category, 220.0)
        length = int(0.26 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, base * 1.25, base, 0.06)
        slap = _band_noise(length, sample_rate, rng, low_hz=900.0, high_hz=5000.0)
        signal = body * np.exp(-t * 14.0) + 0.18 * slap * np.exp(-t / 0.012)
        pan = -0.25 if "low" in category else 0.25
        return signal * 0.48 * vel ** 1.15, pan, 0.26
    if category.startswith("timbale"):
        base = 260.0 if category == "timbale_low" else 330.0
        length = int(0.3 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, base * 1.35, base, 0.04)
        metal = _metal_partials(
            length, sample_rate, (2.0, 2.47, 3.11), base * 2.2, 0.1, rng
        )
        signal = (body * 0.8 + metal * 0.3) * np.exp(-t * 11.0)
        return signal * 0.44 * vel, -0.2 if category == "timbale_low" else 0.2, 0.3
    if category.startswith("agogo"):
        base = 660.0 if category == "agogo_low" else 880.0
        length = int(0.22 * sample_rate)
        t = np.arange(length) / sample_rate
        tone = np.sin(2 * math.pi * base * t) + 0.45 * np.sin(2 * math.pi * base * 2.4 * t)
        signal = tone * np.exp(-t * 16.0)
        return signal * 0.23 * vel, -0.2 if category == "agogo_low" else 0.2, 0.22
    if category in ("cabasa", "maraca", "shaker", "guiro_short", "guiro_long"):
        duration = {
            "cabasa": 0.12, "maraca": 0.16, "shaker": 0.12,
            "guiro_short": 0.16, "guiro_long": 0.32,
        }[category]
        length = int(duration * sample_rate)
        t = np.arange(length) / sample_rate
        center = 5200.0 if category != "guiro_long" else 3200.0
        noise = _band_noise(length, sample_rate, rng, center_hz=center, octaves=0.9)
        if category.startswith("guiro"):
            env = np.exp(-t * 4.0) * (0.5 + 0.5 * np.sin(2 * math.pi * 28.0 * t) ** 2)
        elif category in ("cabasa", "maraca"):
            env = np.exp(-t * 28.0) * (0.7 + 0.3 * np.sin(2 * math.pi * 45.0 * t) ** 2)
        else:
            env = np.exp(-t * 34.0)
        return noise * env * 0.22 * vel, 0.35 if category in ("cabasa", "shaker") else -0.25, duration
    if category == "clave":
        length = int(0.07 * sample_rate)
        t = np.arange(length) / sample_rate
        tone = np.sin(2 * math.pi * 2350.0 * t) + 0.3 * np.sin(2 * math.pi * 3470.0 * t)
        return tone * np.exp(-t * 85.0) * 0.26 * vel, 0.1, 0.07
    if category.startswith("woodblock"):
        base = 1150.0 if category == "woodblock_low" else 1560.0
        length = int(0.09 * sample_rate)
        t = np.arange(length) / sample_rate
        tone = np.sin(2 * math.pi * base * t) + 0.4 * np.sin(2 * math.pi * base * 2.6 * t)
        return tone * np.exp(-t * 65.0) * 0.28 * vel, -0.15 if "low" in category else 0.15, 0.09
    if category == "cuica":
        length = int(0.3 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, 420.0, 190.0, 0.09)
        env = np.exp(-t * 7.0) * (0.75 + 0.25 * np.sin(2 * math.pi * 18.0 * t))
        return body * env * 0.22 * vel, 0.05, 0.3
    if category in ("triangle_mute", "triangle_open"):
        length = int((0.18 if category == "triangle_mute" else 0.8) * sample_rate)
        t = np.arange(length) / sample_rate
        metal = _metal_partials(
            length, sample_rate, (1.0, 1.57, 2.13, 2.81, 3.53, 4.37), 3100.0,
            0.4 if category == "triangle_open" else 0.15, rng,
        )
        return metal * 0.2 * vel, 0.22, length / sample_rate
    if category == "castanet":
        length = int(0.06 * sample_rate)
        t = np.arange(length) / sample_rate
        noise = _band_noise(length, sample_rate, rng, low_hz=1400.0, high_hz=5200.0)
        return noise * np.exp(-t * 95.0) * 0.3 * vel, 0.2, 0.06
    if category.startswith("surdo"):
        length = int(0.45 * sample_rate)
        body, t = _sine_sweep(length, sample_rate, 82.0, 52.0, 0.08)
        decay = 8.0 if category == "surdo_mute" else 5.5
        signal = body * np.exp(-t * decay)
        return signal * 0.5 * vel, -0.1, 0.45
    if category.startswith("whistle"):
        length = int(0.25 * sample_rate)
        t = np.arange(length) / sample_rate
        freq = 1750.0 + 90.0 * np.sin(2 * math.pi * 12.0 * t)
        phase = np.cumsum(freq) * (2 * math.pi / sample_rate)
        env = np.minimum(1.0, t / 0.01) * np.minimum(1.0, (0.25 - t) / 0.02)
        signal = (np.sin(phase) + 0.25 * np.sin(2 * phase)) * env * 0.18 * vel
        return signal, 0.1, 0.25
    # Generic pitched percussion fallback.
    freq = 440.0 * 2.0 ** ((midi - 69) / 12.0)
    length = int(0.25 * sample_rate)
    t = np.arange(length) / sample_rate
    body, _ = _sine_sweep(length, sample_rate, freq * 1.1, freq, 0.04)
    noise = _band_noise(length, sample_rate, rng, low_hz=600.0, high_hz=6000.0)
    signal = body * np.exp(-t * 14.0) + 0.2 * noise * np.exp(-t / 0.01)
    return signal * 0.4 * vel, 0.0, 0.25


def render_percussion_hit(
    midi: int,
    *,
    kit: str = "standard",
    velocity: int = 100,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 0,
) -> np.ndarray:
    """Render one stereo original percussion hit."""
    category = _percussion_category(midi, kit)
    mono, pan, _duration = _percussion_mono(
        category,
        midi=midi,
        velocity=velocity,
        sample_rate=sample_rate,
        seed=seed,
        kit=kit,
    )
    return _pan_stereo(mono, pan)


def render_click(
    *,
    accent: bool = False,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    velocity: int = 100,
    seed: int = 0,
) -> np.ndarray:
    """Short deterministic metronome click."""
    length = int(0.055 * sample_rate)
    t = np.arange(length) / sample_rate
    freq = 2100.0 if accent else 1500.0
    tone = np.sin(2 * math.pi * freq * t) * np.exp(-t * 95.0)
    tone += 0.35 * np.sin(2 * math.pi * freq * 2.02 * t) * np.exp(-t * 140.0)
    rng = _rng("click", seed, accent)
    transient = _band_noise(length, sample_rate, rng, low_hz=2000.0, high_hz=9000.0)
    transient *= np.exp(-t / 0.003)
    mono = (tone * 0.5 + transient * 0.25) * (1.0 if accent else 0.72)
    mono *= max(1, min(127, velocity)) / 127.0
    return _pan_stereo(mono, 0.0)


# ---------------------------------------------------------------------------
# Event-driven rendering
# ---------------------------------------------------------------------------


class _Automation:
    """Piecewise smoothed automation over an absolute sample window."""

    def __init__(
        self,
        points: Sequence[tuple[int, float]],
        *,
        start_sample: int,
        end_sample: int,
        default: float,
        smooth_samples: int = 0,
    ) -> None:
        self.default = float(default)
        self.start = start_sample
        self.end = end_sample
        self.length = max(0, end_sample - start_sample)
        self.smooth = smooth_samples
        sorted_points = sorted(points, key=lambda item: item[0])
        self.points = sorted_points
        self._cache: dict[tuple[int, int], np.ndarray] = {}

    def segment(self, start: int, end: int) -> np.ndarray:
        start = max(start, self.start)
        end = min(end, self.end)
        if end <= start:
            return np.zeros(0, dtype=np.float64)
        key = (start, end)
        if key in self._cache:
            return self._cache[key]
        length = end - start
        # Collapse simultaneous points, keeping the last value at that sample.
        collapsed: list[tuple[int, float]] = []
        for point_sample, point_value in self.points:
            if collapsed and collapsed[-1][0] == point_sample:
                collapsed[-1] = (point_sample, float(point_value))
            else:
                collapsed.append((point_sample, float(point_value)))
        current = self.default
        for point_sample, point_value in collapsed:
            if point_sample <= start:
                current = float(point_value)
            else:
                break
        future = [
            (point_sample, float(point_value))
            for point_sample, point_value in collapsed
            if start < point_sample < end
        ]
        values = np.full(length, current, dtype=np.float64)
        cursor = 0
        for index, (point_sample, point_value) in enumerate(future):
            pos = point_sample - start
            next_pos = (
                future[index + 1][0] - start if index + 1 < len(future) else length
            )
            if pos > cursor:
                values[cursor:pos] = current
            span = max(1, next_pos - pos)
            ramp = min(max(1, self.smooth), span)
            if self.smooth <= 1:
                values[pos:next_pos] = point_value
            else:
                fraction = np.linspace(0.0, 1.0, ramp, endpoint=False)
                values[pos : pos + ramp] = current + (point_value - current) * fraction
                if pos + ramp < next_pos:
                    values[pos + ramp : next_pos] = point_value
            current = point_value
            cursor = next_pos
        if cursor < length:
            values[cursor:] = current
        if len(self._cache) < 8:
            self._cache[key] = values
        return values


def _event_sort_key(event: RenderEvent, index: int) -> tuple[int, int, int]:
    order = {
        "note_off": 0,
        "pedal": 1,
        "control": 2,
        "bend": 3,
        "note_on": 4,
    }[event.kind]
    return (event.at_sample, order, index)


@dataclass
class _NoteRecord:
    voice: str
    note_id: str
    midi: int
    onset: int
    offset: int
    velocity: int
    articulation: str | None
    manual_override: bool = False
    vibrato_cents: float | None = None
    vibrato_rate_hz: float | None = None
    vibrato_delay_s: float = 0.0
    tuning_cents: float | None = None
    sustained_by_pedal: bool = False
    release: int | None = None


def _tuning_for_resolution(
    resolution: InstrumentResolution,
    midi: int,
    event_tuning_cents: float | None,
) -> float:
    cents = tuning_offset_cents(resolution.tuning, midi)
    if event_tuning_cents is not None:
        cents += event_tuning_cents
    return cents


def synthesize_events(
    events: Sequence[RenderEvent],
    resolutions: Mapping[str, InstrumentResolution],
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    start_sample: int = 0,
    end_sample: int | None = None,
    seed: int = 1,
    max_polyphony: int | None = None,
    velocity_curve_scale: float = 1.0,
) -> tuple[np.ndarray, dict[str, object]]:
    """Synthesize a sample window from ordered render events.

    Events are interpreted per voice.  Sustain pedal defers note releases,
    controllers CC11/CC7/CC1 shape expression/volume/vibrato, bend events shape
    pitch, and tuning from the instrument resolution (plus per-note tuning
    cents) sets intonation.  Notes may begin before ``start_sample`` so held
    notes and release tails survive seeks and preroll.
    """
    if end_sample is None:
        end_sample = max((event.at_sample for event in events), default=start_sample)
        end_sample = max(end_sample, start_sample)
    if end_sample < start_sample:
        raise ValueError("end_sample must not be less than start_sample")
    frames = end_sample - start_sample
    buffer = np.zeros((frames, 2), dtype=np.float64)
    if frames == 0:
        return buffer, {
            "frames": 0,
            "sample_rate": sample_rate,
            "peak": 0.0,
            "rms": 0.0,
            "max_polyphony": 0,
            "notes_rendered": 0,
            "percussion_rendered": 0,
            "voice_steals": 0,
            "unmatched_note_offs": 0,
            "voices_rendered": [],
            "deterministic": True,
        }
    indexed = sorted(
        enumerate(events),
        key=lambda item: _event_sort_key(item[1], item[0]),
    )
    by_voice: dict[str, list[RenderEvent]] = {}
    for _index, event in indexed:
        by_voice.setdefault(event.voice, []).append(event)
    rendered_notes = 0
    percussion_rendered = 0
    voice_steals = 0
    unmatched_offs = 0
    max_poly = 0
    peak_abs = 0
    voices_seen: list[str] = []
    polyphony_limit = max_polyphony if max_polyphony is not None else 64
    for voice_id, voice_events in by_voice.items():
        voices_seen.append(voice_id)
        resolution = resolutions.get(voice_id)
        if resolution is None:
            resolution = InstrumentResolution(
                voice=voice_id,
                instrument="osc.piano",
                version="1.0",
                checksum="0" * 64,
                engine="builtin",
                source="fallback",
            )
        # Automation points.
        expression_points: list[tuple[int, float]] = []
        volume_points: list[tuple[int, float]] = []
        mod_points: list[tuple[int, float]] = []
        bend_points: list[tuple[int, float]] = []
        for event in voice_events:
            if event.kind == "control":
                assert event.controller is not None and event.value is not None
                value = float(event.value)
                if event.controller == 11:
                    expression_points.append((event.at_sample, value / 127.0))
                elif event.controller == 7:
                    volume_points.append((event.at_sample, value / 127.0))
                elif event.controller == 1:
                    mod_points.append((event.at_sample, value / 127.0 * 50.0))
                elif event.controller == 10:
                    # Pan is applied by the mixer; keep the controller in the
                    # event stream without altering synthesis here.
                    pass
            elif event.kind == "bend" and event.value is not None:
                bend_points.append((event.at_sample, float(event.value)))
        expression = _Automation(
            expression_points, start_sample=start_sample, end_sample=end_sample,
            default=1.0, smooth_samples=max(1, int(0.005 * sample_rate)),
        )
        volume = _Automation(
            volume_points, start_sample=start_sample, end_sample=end_sample,
            default=1.0, smooth_samples=max(1, int(0.005 * sample_rate)),
        )
        mod = _Automation(
            mod_points, start_sample=start_sample, end_sample=end_sample,
            default=0.0, smooth_samples=max(1, int(0.01 * sample_rate)),
        )
        bend = _Automation(
            bend_points, start_sample=start_sample, end_sample=end_sample,
            default=0.0, smooth_samples=max(1, int(0.005 * sample_rate)),
        )
        # Note lifecycle with pedal.
        active: dict[str, _NoteRecord] = {}
        queues: dict[int, list[str]] = {}
        pending: dict[str, _NoteRecord] = {}
        pedal_down = False
        auto_counter = 0
        voice_notes: list[_NoteRecord] = []

        def finish(
            note: _NoteRecord,
            release_at: int,
            *,
            sustained_by_pedal: bool,
            voice_notes: list[_NoteRecord] = voice_notes,
        ) -> None:
            note.offset = max(note.onset + 1, release_at)
            note.release = note.offset
            note.sustained_by_pedal = sustained_by_pedal
            voice_notes.append(note)

        for event in voice_events:
            if event.at_sample > end_sample:
                break
            if event.kind == "pedal":
                assert event.value is not None
                if event.value > 0:
                    pedal_down = True
                else:
                    pedal_down = False
                    for note in list(pending.values()):
                        finish(note, event.at_sample, sustained_by_pedal=True)
                    pending.clear()
            elif event.kind == "note_on":
                assert event.midi is not None and event.velocity is not None
                note_key = event.note_id or f"auto-{auto_counter}"
                auto_counter += 1
                if note_key in active:
                    finish(active.pop(note_key), event.at_sample, sustained_by_pedal=False)
                elif note_key in pending:
                    finish(pending.pop(note_key), event.at_sample, sustained_by_pedal=True)
                note = _NoteRecord(
                    voice=voice_id,
                    note_id=note_key,
                    midi=event.midi,
                    onset=event.at_sample,
                    offset=event.at_sample,
                    velocity=event.velocity,
                    articulation=event.articulation,
                    manual_override=event.manual_override,
                    vibrato_cents=event.vibrato_cents,
                    vibrato_rate_hz=event.vibrato_rate_hz,
                    vibrato_delay_s=event.vibrato_delay_seconds,
                    tuning_cents=event.tuning_cents,
                )
                active[note_key] = note
                queues.setdefault(event.midi, []).append(note_key)
            elif event.kind == "note_off":
                assert event.midi is not None
                key: str | None = None
                if event.note_id and event.note_id in active:
                    key = event.note_id
                elif queues.get(event.midi):
                    key = queues[event.midi][0]
                if key is None:
                    unmatched_offs += 1
                    continue
                note = active.get(key)
                if note is None:
                    unmatched_offs += 1
                    continue
                if note.midi != event.midi:
                    # Search the matched pitch queue.
                    candidate = next(
                        (k for k in queues.get(event.midi, []) if k in active), None
                    )
                    if candidate is None:
                        unmatched_offs += 1
                        continue
                    key = candidate
                    note = active[key]
                if key in queues.get(event.midi, []):
                    queues[event.midi].remove(key)
                active.pop(key, None)
                if pedal_down:
                    pending[key] = note
                else:
                    finish(note, event.at_sample, sustained_by_pedal=False)
            # End events loop.
        for note in list(active.values()):
            finish(note, end_sample, sustained_by_pedal=False)
        for note in list(pending.values()):
            finish(note, end_sample, sustained_by_pedal=True)
        # Sort notes by onset for deterministic voice stealing/polyphony.
        voice_notes.sort(key=lambda item: (item.onset, item.note_id))
        # Polyphony accounting and optional voice stealing.
        active_ends: list[int] = []
        kept_notes: list[_NoteRecord] = []
        for note in voice_notes:
            # Only notes that can touch the window matter for rendering, but
            # all notes count toward voice steals/polyphony.
            if note.onset >= end_sample:
                continue
            active_ends = [end for end in active_ends if end > note.onset]
            if len(active_ends) >= polyphony_limit:
                voice_steals += 1
                continue
            active_ends.append(note.offset)
            kept_notes.append(note)
        # Render.
        kind = instrument_kind(resolution)
        patch = None
        if kind == "pitched":
            patch = patch_for(
                resolution.instrument,
                program=resolution.program,
                family=resolution.family,
            )
        for note in kept_notes:
            is_percussion = kind in ("drums", "percussion")
            if is_percussion:
                category = (
                    _percussion_category(note.midi, resolution.drum_kit or "standard")
                    if kind == "drums"
                    else _percussion_category(note.midi, "standard")
                )
                mono, pan, _duration_s = _percussion_mono(
                    category,
                    midi=note.midi,
                    velocity=note.velocity,
                    sample_rate=sample_rate,
                    seed=_seed(seed, note.voice, note.note_id),
                    kit=resolution.drum_kit or "standard",
                )
                hit = _pan_stereo(mono, pan)
                length = len(hit)
                note_end = note.onset + length
                w_start = max(note.onset, start_sample)
                w_end = min(note_end, end_sample)
                if w_end > w_start:
                    out_slice = buffer[w_start - start_sample : w_end - start_sample]
                    hit_slice = hit[w_start - note.onset : w_end - note.onset]
                    expr = expression.segment(w_start, w_end)
                    vol = volume.segment(w_start, w_end)
                    out_slice += hit_slice * (expr * vol)[:, None]
                    percussion_rendered += 1
                    rendered_notes += 1
            else:
                assert patch is not None
                gate_samples = max(1, note.offset - note.onset)
                release_seconds = patch.release_s * sample_rate
                total_length = gate_samples + max(1, int(round(release_seconds)))
                note_end = note.onset + total_length
                w_start = max(note.onset, start_sample)
                w_end = min(note_end, end_sample)
                if w_end > w_start:
                    offset_samples = w_start - note.onset
                    length = w_end - w_start
                    bend_seg = bend.segment(w_start, w_end)
                    mod_seg = mod.segment(w_start, w_end)
                    expr_seg = expression.segment(w_start, w_end)
                    vol_seg = volume.segment(w_start, w_end)
                    vibrato_cents = (
                        note.vibrato_cents
                        if note.vibrato_cents is not None
                        else patch.vibrato_cents
                    )
                    vibrato_rate = (
                        note.vibrato_rate_hz
                        if note.vibrato_rate_hz is not None
                        else patch.vibrato_rate_hz
                    )
                    tuning_cents = _tuning_for_resolution(
                        resolution, note.midi, note.tuning_cents
                    )
                    # Scale release into the segment length; synth computes
                    # the envelope relative to gate and the supplied release.
                    release_samples = max(
                        1, int(round(patch.release_s * sample_rate))
                    )
                    segment = _synthesize_pitched_segment(
                        patch,
                        midi=note.midi,
                        velocity=max(1, min(127, int(round(note.velocity * velocity_curve_scale)))),
                        gate_samples=gate_samples,
                        offset_samples=offset_samples,
                        length=length,
                        sample_rate=sample_rate,
                        articulation=note.articulation,
                        bend_curve=bend_seg,
                        mod_curve=mod_seg,
                        vibrato_cents=vibrato_cents,
                        vibrato_rate_hz=vibrato_rate,
                        vibrato_delay_s=note.vibrato_delay_s or patch.vibrato_delay_s,
                        tuning_cents=tuning_cents,
                        seed=_seed(seed, note.voice, note.note_id),
                        release_samples=release_samples,
                    )
                    segment *= (expr_seg * vol_seg)[:, None]
                    buffer[w_start - start_sample : w_end - start_sample] += segment
                    rendered_notes += 1
            max_poly = max(max_poly, len(active_ends))
    peak_abs = float(np.max(np.abs(buffer))) if frames else 0.0
    rms = float(np.sqrt(np.mean(buffer * buffer))) if frames else 0.0
    stats: dict[str, object] = {
        "frames": frames,
        "sample_rate": sample_rate,
        "duration_seconds": frames / sample_rate,
        "peak": peak_abs,
        "rms": rms,
        "max_polyphony": max_poly,
        "notes_rendered": rendered_notes,
        "percussion_rendered": percussion_rendered,
        "voice_steals": voice_steals,
        "unmatched_note_offs": unmatched_offs,
        "voices_rendered": sorted(voices_seen),
        "deterministic": True,
    }
    return buffer, stats


# ---------------------------------------------------------------------------
# Audition
# ---------------------------------------------------------------------------


def _sequence_events_for_notes(
    notes: Sequence[int],
    *,
    velocity: int = 96,
    articulation: str | None = None,
) -> list[RenderEvent]:
    events: list[RenderEvent] = []
    position = 0
    gate = 7200  # 0.15 s at 48 kHz
    step = 9600  # 0.20 s spacing
    for index, midi in enumerate(notes):
        note_id = f"aud-{index}"
        events.append(
            RenderEvent(
                id=f"aud-on-{index}",
                kind="note_on",
                voice="audition",
                at_sample=position,
                note_id=note_id,
                midi=midi,
                velocity=velocity,
                articulation=articulation,
            )
        )
        events.append(
            RenderEvent(
                id=f"aud-off-{index}",
                kind="note_off",
                voice="audition",
                at_sample=position + gate,
                note_id=note_id,
                midi=midi,
            )
        )
        position += step
    return events


def audition_audio_for_plan(
    plan: object,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
    index: object | None = None,
) -> tuple[np.ndarray, dict[str, object]]:
    """Render audible audio for an ``AuditionPlan`` with explicit substitutions."""
    from .instruments import build_default_index

    idx = index if index is not None else build_default_index()
    plan_instrument = str(plan.instrument)
    substitute_instrument = getattr(plan, "substitute_instrument", None)
    playable_instrument = substitute_instrument or plan_instrument
    entry = idx.entry(playable_instrument)  # type: ignore[attr-defined]
    if entry is None:
        entry = idx.entry("osc.piano")  # type: ignore[attr-defined]
    notes = tuple(getattr(plan, "notes", ()) or (60, 64, 67))
    instructions = tuple(getattr(plan, "instructions", ()))
    requested = "sustain"
    instruction_record: dict[str, object] | None = None
    for item in instructions:
        if item.get("instruction") == requested:
            instruction_record = dict(item)
            break
    if instruction_record is None and instructions:
        instruction_record = dict(instructions[0])
    resolved = (
        str(instruction_record.get("resolved_articulation", "sustain"))
        if instruction_record is not None
        else "sustain"
    )
    substituted = bool(instruction_record.get("substituted", False)) if instruction_record else False
    controls = (
        dict(instruction_record.get("controls", {})) if instruction_record else {}
    )
    duration_scale = float(controls.get("duration_scale", 1.0))  # type: ignore[arg-type]
    velocity_scale = float(controls.get("velocity_scale", 1.0))  # type: ignore[arg-type]
    velocity = max(1, min(127, int(round(96 * velocity_scale))))
    events = _sequence_events_for_notes(
        notes, velocity=velocity, articulation=resolved
    )
    # Apply duration scale to note_off positions for the audition phrase.
    adjusted: list[RenderEvent] = []
    for event in events:
        if event.kind == "note_off":
            matching_on = next(
                (
                    item
                    for item in events
                    if item.kind == "note_on" and item.note_id == event.note_id
                ),
                None,
            )
            if matching_on is not None:
                gate = max(480, int((event.at_sample - matching_on.at_sample) * duration_scale))
                event = event.model_copy(update={"at_sample": matching_on.at_sample + gate})
        adjusted.append(event)
    adjusted.sort(key=lambda item: (item.at_sample, 0 if item.kind == "note_off" else 1))
    end_sample = max((item.at_sample for item in adjusted), default=0) + 7200
    resolution = InstrumentResolution(
        voice="audition",
        instrument=entry.id,
        version=entry.version,
        checksum=entry.checksum,
        family=entry.family,
        engine="builtin",
        program=entry.program if entry.engine != "builtin" else None,
        bank=entry.bank,
        drum_kit=entry.drum_kit,
        range=entry.range,
        transposition=entry.transposition,
        tuning=entry.tuning,
        resource_budget=entry.resource_budget,
        permissions=entry.permissions,
        available=True,
        source="engine",
    )
    audio, stats = synthesize_events(
        adjusted,
        {"audition": resolution},
        sample_rate=sample_rate,
        start_sample=0,
        end_sample=end_sample,
        seed=seed,
    )
    metadata: dict[str, object] = {
        "requested_instrument": plan_instrument,
        "instrument": entry.id,
        "fallback_instrument": entry.id if substitute_instrument else None,
        "requested_instruction": "sustain",
        "resolved_articulation": resolved,
        "articulation_substituted": substituted,
        "controls": controls,
        "notes": list(notes),
        "sample_rate": sample_rate,
        "duration_seconds": end_sample / sample_rate,
        "substitutions": [
            dict(item) for item in getattr(plan, "substitutions", ())  # type: ignore[arg-type]
        ],
        "diagnostics": [
            item.model_dump(mode="json") for item in getattr(plan, "diagnostics", ())
        ],
        "stats": stats,
        "original_synthesis": True,
    }
    return audio, metadata


def audition_audio(
    instrument_id: str,
    *,
    articulation: str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
    environment: object | None = None,
    index: object | None = None,
) -> tuple[np.ndarray, dict[str, object]]:
    """Audition an instrument or its explicit substitute on a short phrase."""
    from .instruments import audition_plan, build_default_index

    idx = index if index is not None else build_default_index()
    plan = audition_plan(
        instrument_id,
        index=idx,  # type: ignore[arg-type]
        environment=environment,  # type: ignore[arg-type]
        articulation=articulation,
    )
    if articulation is not None:
        requested = next(
            (
                dict(item)
                for item in plan.instructions
                if item.get("instruction") == articulation
            ),
            None,
        )
        if requested is not None:
            plan = plan.model_copy(update={"instructions": (requested,)})
    audio, metadata = audition_audio_for_plan(
        plan, sample_rate=sample_rate, seed=seed, index=idx
    )
    # Re-label requested instruction when an articulation was requested.
    if articulation is not None:
        metadata["requested_instruction"] = articulation
        if metadata.get("articulation_substituted"):
            metadata["substituted_from"] = articulation
    return audio, metadata
