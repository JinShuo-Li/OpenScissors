"""Instrument and pack index, permissions, adapters and instruction mapping.

No third-party samples or SoundFonts are bundled.  The built-in instruments
are original programmatic synthesizer definitions.  General MIDI program and
drum-kit entries declare complete semantic coverage, but their audio is only
available when the caller supplies a cleared SoundFont and a FluidSynth
adapter; likewise an SFZ patch requires a local SFZ/sfizz adapter and its
sample dependencies.  Missing assets never masquerade as coverage: resolution
emits explicit diagnostics, missing-pack names and playable built-in fallbacks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from ..model import Id
from ..timing import Rational, Record
from .models import (
    Diagnostic,
    InstrumentResolution,
    MidiRange,
    Permissions,
    ResourceBudget,
    Score,
    Substitution,
    Transposition,
    Tuning,
)

ADAPTER_PROTOCOL = "openscissors.scoring.adapter_invocation/1"
GM_SOUNDFONT_PACK = "sf2-gm-cleared"
GM_SOUNDFONT_DEPENDENCY = f"pack:{GM_SOUNDFONT_PACK}"
FLUIDSYNTH_DEPENDENCY = "adapter:fluidsynth"
_BASE_VELOCITY = 96
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ARTICULATION_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class AdapterUnavailableError(RuntimeError):
    """Raised when an adapter render is requested without its dependencies."""

    def __init__(self, status: AdapterStatus) -> None:
        self.status = status
        missing = ", ".join(status.missing) or "unknown dependency"
        super().__init__(f"{status.adapter} adapter unavailable: {missing}")


class MissingAssetError(AdapterUnavailableError):
    """Raised for missing SoundFont/SFZ assets or executables."""


def _finite(value: object) -> float:
    number = float(value)  # type: ignore[arg-type]
    if not (number == number and number not in (float("inf"), float("-inf"))):
        raise ValueError("Numeric metadata must be finite")
    return number


def canonical_checksum(payload: object) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf8")
    return hashlib.sha256(encoded).hexdigest()


class ControllerMapping(Record):
    name: Id
    cc: int = Field(ge=0, le=127)
    default: float = Field(default=0, ge=0, le=127)
    description: str = ""


class ArticulationSpec(Record):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    range: MidiRange | None = None
    keyswitch: int | None = Field(default=None, ge=0, le=127)
    keyswitch_controller: int | None = Field(default=None, ge=0, le=127)
    keyswitch_value: int | None = Field(default=None, ge=0, le=127)
    program: int | None = Field(default=None, ge=0, le=127)
    bank: int | None = Field(default=None, ge=0, le=16383)
    velocity_layers: int = Field(default=1, ge=1, le=16)
    round_robins: int = Field(default=1, ge=1, le=16)
    controls: dict[str, float] = Field(default_factory=dict)
    substitute: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]*$")
    sample: str | None = None

    @model_validator(mode="after")
    def check_controls(self) -> Self:
        for key, value in self.controls.items():
            if not _ARTICULATION_RE.fullmatch(key):
                raise ValueError(f"Invalid articulation control name: {key}")
            _finite(value)
        return self


class InstrumentPreview(Record):
    kind: Literal["synth", "soundfont", "sfz", "sfizz"] = "synth"
    description: str = ""
    audition_notes: tuple[int, ...] = (60, 64, 67)
    audition_seconds: Rational = Field(default=Fraction(1), gt=0)

    @model_validator(mode="after")
    def check_notes(self) -> Self:
        if not self.audition_notes:
            raise ValueError("Preview requires at least one audition MIDI note")
        for midi in self.audition_notes:
            if not 0 <= midi <= 127:
                raise ValueError("Preview audition notes must lie in 0..127")
        return self


class InstrumentEntry(Record):
    id: Id
    version: str = Field(min_length=1, max_length=64)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = ""
    family: str = ""
    engine: Literal["builtin", "soundfont", "sfz", "sfizz"] = "builtin"
    program: int | None = Field(default=None, ge=0, le=127)
    bank: int = Field(default=0, ge=0, le=16383)
    drum_kit: str | None = None
    percussion: bool = False
    range: MidiRange = MidiRange(low=0, high=127)
    transposition: Transposition = Transposition()
    tuning: Tuning | None = None
    articulations: tuple[ArticulationSpec, ...] = ()
    controller_map: tuple[ControllerMapping, ...] = ()
    dependencies: tuple[str, ...] = ()
    resource_budget: ResourceBudget = ResourceBudget(polyphony=64)
    preview: InstrumentPreview = InstrumentPreview()
    permissions: Permissions = Permissions()
    asset_path: str | None = None

    @model_validator(mode="after")
    def check_entry(self) -> Self:
        names = [item.name for item in self.articulations]
        if len(set(names)) != len(names):
            raise ValueError(f"Duplicate articulation name on {self.id}")
        cc_names = [item.name for item in self.controller_map]
        if len(set(cc_names)) != len(cc_names):
            raise ValueError(f"Duplicate controller mapping name on {self.id}")
        if self.articulations:
            for articulation in self.articulations:
                if articulation.substitute is not None and articulation.substitute not in names:
                    raise ValueError(
                        f"Articulation {articulation.name} references unknown substitute "
                        f"{articulation.substitute}"
                    )
        for dependency in self.dependencies:
            if not dependency or dependency != dependency.strip():
                raise ValueError("Instrument dependencies must be non-empty trimmed strings")
        return self

    @property
    def velocity_layers(self) -> int:
        if not self.articulations:
            return 1
        return max(item.velocity_layers for item in self.articulations)

    @property
    def round_robins(self) -> int:
        if not self.articulations:
            return 1
        return max(item.round_robins for item in self.articulations)

    def articulation(self, name: str) -> ArticulationSpec | None:
        return next((item for item in self.articulations if item.name == name), None)

    def permissions_metadata(self) -> dict[str, JsonValue]:
        return {
            "instrument": self.id,
            "permissions": self.permissions.model_dump(mode="json"),
            "blocked_uses": list(self.permissions.blocked_uses()),
        }


def entry_payload(fields: dict[str, object]) -> dict[str, object]:
    payload = {
        key: value
        for key, value in fields.items()
        if key not in ("checksum", "asset_path")
    }
    return payload


def make_entry(**fields: object) -> InstrumentEntry:
    """Build an entry whose checksum addresses its canonical normalized metadata."""
    asset_path = fields.get("asset_path")
    model_fields = {
        name: fields[name] for name in InstrumentEntry.model_fields if name in fields
    }
    if "checksum" not in model_fields or not model_fields["checksum"]:
        # Validate first so defaults are materialized identically on every
        # construction path; the checksum then survives a JSON/model roundtrip.
        probe = InstrumentEntry.model_validate({**model_fields, "checksum": "0" * 64})
        payload = {
            name: _json_safe(getattr(probe, name))
            for name in InstrumentEntry.model_fields
            if name not in ("checksum", "asset_path")
        }
        total = canonical_checksum(
            {
                "id": probe.id,
                "payload": payload,
                "asset_path_sha256": (
                    hashlib.sha256(str(asset_path).encode("utf8")).hexdigest()
                    if asset_path
                    else None
                ),
            }
        )
        model_fields["checksum"] = total
    return InstrumentEntry.model_validate(model_fields)


def _json_safe(value: object) -> object:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")  # type: ignore[union-attr]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Fraction):
        return str(value)
    return value


# ---------------------------------------------------------------------------
# Original built-in catalog
# ---------------------------------------------------------------------------

_BUILTIN_SPECS: tuple[dict[str, object], ...] = (
    {
        "id": "osc.piano",
        "name": "OpenScissors Studio Piano",
        "family": "keys",
        "range": (21, 108),
        "articulations": ("sustain", "legato", "staccato", "accent", "tenuto"),
        "layers": 4,
        "robins": 1,
        "polyphony": 64,
        "preview": "Bright original additive piano with velocity layers.",
    },
    {
        "id": "osc.electric-piano",
        "name": "OpenScissors Electric Piano",
        "family": "keys",
        "range": (21, 108),
        "articulations": ("sustain", "legato", "staccato", "accent", "tenuto"),
        "layers": 3,
        "robins": 1,
        "polyphony": 64,
        "preview": "FM-style original electric piano.",
    },
    {
        "id": "osc.harpsichord",
        "name": "OpenScissors Harpsichord",
        "family": "keys",
        "range": (29, 89),
        "articulations": ("sustain", "staccato", "accent"),
        "layers": 2,
        "robins": 1,
        "polyphony": 32,
        "preview": "Plucked additive harpsichord.",
    },
    {
        "id": "osc.guitar",
        "name": "OpenScissors Nylon Guitar",
        "family": "plucked",
        "range": (40, 88),
        "articulations": ("sustain", "legato", "staccato", "accent", "pizzicato"),
        "layers": 3,
        "robins": 2,
        "polyphony": 32,
        "transposition": {"octave": 1},
        "preview": "Karplus-style original nylon guitar.",
    },
    {
        "id": "osc.bass",
        "name": "OpenScissors Electric Bass",
        "family": "bass",
        "range": (28, 67),
        "articulations": ("sustain", "legato", "staccato", "accent", "pizzicato"),
        "layers": 3,
        "robins": 1,
        "polyphony": 16,
        "transposition": {"octave": 1},
        "preview": "Round original electric bass.",
    },
    {
        "id": "osc.strings",
        "name": "OpenScissors String Ensemble",
        "family": "strings",
        "range": (28, 96),
        "articulations": (
            "sustain",
            "legato",
            "staccato",
            "spiccato",
            "accent",
            "pizzicato",
            "tremolo",
        ),
        "layers": 3,
        "robins": 3,
        "polyphony": 96,
        "preview": "Original detuned ensemble strings with bowed sustains and spiccato.",
    },
    {
        "id": "osc.violin",
        "name": "OpenScissors Solo Violin",
        "family": "strings",
        "range": (55, 103),
        "articulations": (
            "sustain",
            "legato",
            "staccato",
            "spiccato",
            "accent",
            "pizzicato",
            "tremolo",
        ),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "preview": "Original bowed solo violin.",
    },
    {
        "id": "osc.viola",
        "name": "OpenScissors Viola",
        "family": "strings",
        "range": (48, 91),
        "articulations": (
            "sustain",
            "legato",
            "staccato",
            "spiccato",
            "accent",
            "pizzicato",
            "tremolo",
        ),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "preview": "Original warm viola.",
    },
    {
        "id": "osc.cello",
        "name": "OpenScissors Cello",
        "family": "strings",
        "range": (36, 76),
        "articulations": (
            "sustain",
            "legato",
            "staccato",
            "spiccato",
            "accent",
            "pizzicato",
            "tremolo",
        ),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "preview": "Original cello with bowed sustain and short spiccato.",
    },
    {
        "id": "osc.contrabass",
        "name": "OpenScissors Contrabass",
        "family": "strings",
        "range": (28, 67),
        "articulations": (
            "sustain",
            "legato",
            "staccato",
            "spiccato",
            "accent",
            "pizzicato",
            "tremolo",
        ),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "transposition": {"octave": 1},
        "preview": "Original orchestral contrabass.",
    },
    {
        "id": "osc.flute",
        "name": "OpenScissors Flute",
        "family": "woodwinds",
        "range": (60, 96),
        "articulations": ("sustain", "legato", "staccato", "accent", "tremolo"),
        "layers": 2,
        "robins": 2,
        "polyphony": 8,
        "preview": "Airy original flute with gentle vibrato.",
    },
    {
        "id": "osc.oboe",
        "name": "OpenScissors Oboe",
        "family": "woodwinds",
        "range": (58, 91),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 2,
        "polyphony": 8,
        "preview": "Reedy original oboe.",
    },
    {
        "id": "osc.clarinet",
        "name": "OpenScissors Clarinet",
        "family": "woodwinds",
        "range": (50, 91),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 2,
        "polyphony": 8,
        "transposition": {"semitones": 2},
        "preview": "Warm original clarinet.",
    },
    {
        "id": "osc.bassoon",
        "name": "OpenScissors Bassoon",
        "family": "woodwinds",
        "range": (34, 75),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 2,
        "polyphony": 8,
        "preview": "Original bassoon.",
    },
    {
        "id": "osc.horn",
        "name": "OpenScissors French Horn",
        "family": "brass",
        "range": (34, 77),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "transposition": {"semitones": 7},
        "preview": "Original mellow French horn.",
    },
    {
        "id": "osc.trumpet",
        "name": "OpenScissors Trumpet",
        "family": "brass",
        "range": (54, 82),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "transposition": {"semitones": 2},
        "preview": "Original bright trumpet.",
    },
    {
        "id": "osc.trombone",
        "name": "OpenScissors Trombone",
        "family": "brass",
        "range": (40, 72),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 3,
        "robins": 2,
        "polyphony": 8,
        "preview": "Original trombone.",
    },
    {
        "id": "osc.tuba",
        "name": "OpenScissors Tuba",
        "family": "brass",
        "range": (26, 58),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 1,
        "polyphony": 8,
        "preview": "Original tuba.",
    },
    {
        "id": "osc.harp",
        "name": "OpenScissors Harp",
        "family": "plucked",
        "range": (24, 103),
        "articulations": ("sustain", "staccato", "accent", "pizzicato"),
        "layers": 3,
        "robins": 2,
        "polyphony": 32,
        "preview": "Original concert harp.",
    },
    {
        "id": "osc.choir",
        "name": "OpenScissors Choir",
        "family": "voices",
        "range": (36, 84),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 3,
        "polyphony": 48,
        "preview": "Original formant choir ensemble.",
    },
    {
        "id": "osc.synth-pad",
        "name": "OpenScissors Synth Pad",
        "family": "synth",
        "range": (24, 108),
        "articulations": ("sustain", "legato", "accent"),
        "layers": 2,
        "robins": 1,
        "polyphony": 64,
        "preview": "Slow original subtractive pad.",
    },
    {
        "id": "osc.synth-lead",
        "name": "OpenScissors Synth Lead",
        "family": "synth",
        "range": (36, 96),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 2,
        "robins": 1,
        "polyphony": 16,
        "preview": "Bright original monophonic-style lead.",
    },
    {
        "id": "osc.organ",
        "name": "OpenScissors Drawbar Organ",
        "family": "keys",
        "range": (24, 96),
        "articulations": ("sustain", "legato", "staccato", "accent"),
        "layers": 1,
        "robins": 1,
        "polyphony": 48,
        "preview": "Original additive drawbar organ.",
    },
    {
        "id": "osc.percussion",
        "name": "OpenScissors Hand Percussion",
        "family": "percussion",
        "range": (0, 127),
        "articulations": ("hit", "accent", "muted"),
        "layers": 2,
        "robins": 3,
        "polyphony": 32,
        "percussion": True,
        "preview": "Original synthesized hand percussion kit.",
    },
    {
        "id": "osc.drums",
        "name": "OpenScissors Original Drum Kit",
        "family": "percussion",
        "range": (0, 127),
        "articulations": ("hit", "accent", "muted"),
        "layers": 3,
        "robins": 2,
        "polyphony": 48,
        "percussion": True,
        "drum_kit": "original-standard",
        "preview": "Original synthesized kick, snare, hats, toms and cymbals.",
    },
)


def _builtin_articulation_specs(names: tuple[str, ...], layers: int, robins: int) -> tuple[ArticulationSpec, ...]:
    controls = {
        "sustain": {"duration_scale": 1.0, "release_scale": 1.0, "velocity_scale": 1.0},
        "legato": {"duration_scale": 1.06, "overlap_ratio": 0.12, "velocity_scale": 0.97},
        "staccato": {"duration_scale": 0.38, "velocity_scale": 1.05},
        "spiccato": {
            "duration_scale": 0.28,
            "velocity_scale": 1.14,
            "accent": 0.25,
            "attack_scale": 0.5,
        },
        "accent": {"velocity_scale": 1.22, "accent": 0.3},
        "tenuto": {"duration_scale": 0.98, "velocity_scale": 0.98},
        "pizzicato": {"duration_scale": 0.55, "decay_scale": 0.35, "velocity_scale": 1.02},
        "tremolo": {"duration_scale": 1.0, "tremolo_rate": 8.0, "tremolo_depth": 0.3},
        "hit": {"duration_scale": 1.0, "velocity_scale": 1.0},
        "muted": {"duration_scale": 0.35, "velocity_scale": 0.8, "damping": 0.5},
    }
    specs = []
    for name in names:
        entry_controls = dict(controls.get(name, {}))
        if name == "spiccato":
            specs.append(
                ArticulationSpec(
                    name=name,
                    velocity_layers=max(2, min(layers, 4)),
                    round_robins=max(2, robins),
                    controls=entry_controls,
                    substitute="staccato" if "staccato" in names else None,
                )
            )
        elif name in ("legato", "pizzicato", "tremolo"):
            specs.append(
                ArticulationSpec(
                    name=name,
                    velocity_layers=max(1, min(layers, 3)),
                    round_robins=max(1, robins),
                    controls=entry_controls,
                    substitute=(
                        "sustain"
                        if "sustain" in names and name != "sustain"
                        else None
                    ),
                )
            )
        else:
            specs.append(
                ArticulationSpec(
                    name=name,
                    velocity_layers=layers,
                    round_robins=robins,
                    controls=entry_controls,
                    substitute="sustain" if ("sustain" in names and name != "sustain") else None,
                )
            )
    return tuple(specs)


def _builtin_controller_map(percussion: bool) -> tuple[ControllerMapping, ...]:
    controls = (
        ("expression", 11, 127.0),
        ("modulation", 1, 0.0),
        ("volume", 7, 100.0),
        ("pan", 10, 64.0),
        ("sustain", 64, 0.0),
        ("soft", 67, 0.0),
        ("resonance", 71, 0.0),
        ("release", 72, 64.0),
    )
    return tuple(
        ControllerMapping(name=name, cc=cc, default=default)
        for name, cc, default in controls
        if not (percussion and name in ("modulation", "resonance", "release"))
    )


def builtin_entries() -> tuple[InstrumentEntry, ...]:
    entries: list[InstrumentEntry] = []
    for spec in _BUILTIN_SPECS:
        ident = str(spec["id"])
        names = tuple(str(name) for name in spec["articulations"])  # type: ignore[union-attr]
        layers = int(spec["layers"])  # type: ignore[arg-type]
        robins = int(spec["robins"])  # type: ignore[arg-type]
        low, high = spec["range"]  # type: ignore[misc]
        transposition = Transposition.model_validate(spec.get("transposition", {}))
        permissions = Permissions(
            engine="original",
            sample="original",
            preset="original",
            demo="original",
            rendered_output="cleared",
            notes=(
                "Programmatically synthesized original patch; no third-party samples, "
                "presets or code."
            ),
        )
        fields: dict[str, object] = {
            "id": ident,
            "version": "1.0.0",
            "name": str(spec["name"]),
            "family": str(spec["family"]),
            "engine": "builtin",
            "percussion": bool(spec.get("percussion", False)),
            "drum_kit": spec.get("drum_kit"),
            "range": MidiRange(low=int(low), high=int(high)),
            "transposition": transposition,
            "tuning": Tuning(
                id=f"{ident}.tuning",
                voice=None,
                a4_hz=440.0,
                temperament="12tet",
            ),
            "articulations": _builtin_articulation_specs(names, layers, robins),
            "controller_map": _builtin_controller_map(bool(spec.get("percussion", False))),
            "dependencies": (),
            "resource_budget": ResourceBudget(
                polyphony=int(spec["polyphony"]),  # type: ignore[arg-type]
                voices_per_note=1 if "osc.strings" != ident and ident != "osc.choir" else 4,
                estimated_memory_bytes=2_500_000 if ident in ("osc.piano", "osc.strings", "osc.choir") else 750_000,
                load_time_ms=4.0 if ident not in ("osc.piano", "osc.strings") else 11.0,
            ),
            "preview": InstrumentPreview(
                kind="synth",
                description=str(spec["preview"]),
                audition_notes=(48, 55, 60, 64, 67) if spec.get("percussion") else (60, 64, 67, 72),
                audition_seconds=Fraction(2),
            ),
            "permissions": permissions,
        }
        entries.append(make_entry(**fields))
    return tuple(entries)


# ---------------------------------------------------------------------------
# General MIDI 128 program and drum-kit semantic coverage
# ---------------------------------------------------------------------------

_GM_NAMES: tuple[str, ...] = (
    # 0..7 Piano
    "Acoustic Grand Piano", "Bright Acoustic Piano", "Electric Grand Piano",
    "Honky-tonk Piano", "Electric Piano 1", "Electric Piano 2", "Harpsichord",
    "Clavinet",
    # 8..15 Chromatic Percussion
    "Celesta", "Glockenspiel", "Music Box", "Vibraphone", "Marimba",
    "Xylophone", "Tubular Bells", "Dulcimer",
    # 16..23 Organ
    "Drawbar Organ", "Percussive Organ", "Rock Organ", "Church Organ",
    "Reed Organ", "Accordion", "Harmonica", "Tango Accordion",
    # 24..31 Guitar
    "Acoustic Guitar (nylon)", "Acoustic Guitar (steel)",
    "Electric Guitar (jazz)", "Electric Guitar (clean)",
    "Electric Guitar (muted)", "Overdriven Guitar", "Distortion Guitar",
    "Guitar Harmonics",
    # 32..39 Bass
    "Acoustic Bass", "Electric Bass (finger)", "Electric Bass (pick)",
    "Fretless Bass", "Slap Bass 1", "Slap Bass 2", "Synth Bass 1",
    "Synth Bass 2",
    # 40..47 Strings
    "Violin", "Viola", "Cello", "Contrabass", "Tremolo Strings",
    "Pizzicato Strings", "Orchestral Harp", "Timpani",
    # 48..55 Ensemble
    "String Ensemble 1", "String Ensemble 2", "SynthStrings 1",
    "SynthStrings 2", "Choir Aahs", "Voice Oohs", "Synth Voice",
    "Orchestra Hit",
    # 56..63 Brass
    "Trumpet", "Trombone", "Tuba", "Muted Trumpet", "French Horn",
    "Brass Section", "SynthBrass 1", "SynthBrass 2",
    # 64..71 Reed
    "Soprano Sax", "Alto Sax", "Tenor Sax", "Baritone Sax", "Oboe",
    "English Horn", "Bassoon", "Clarinet",
    # 72..79 Pipe
    "Piccolo", "Flute", "Recorder", "Pan Flute", "Blown Bottle",
    "Shakuhachi", "Whistle", "Ocarina",
    # 80..87 Synth Lead
    "Lead 1 (square)", "Lead 2 (sawtooth)", "Lead 3 (calliope)",
    "Lead 4 (chiff)", "Lead 5 (charang)", "Lead 6 (voice)",
    "Lead 7 (fifths)", "Lead 8 (bass + lead)",
    # 88..95 Synth Pad
    "Pad 1 (new age)", "Pad 2 (warm)", "Pad 3 (polysynth)",
    "Pad 4 (choir)", "Pad 5 (bowed)", "Pad 6 (metallic)", "Pad 7 (halo)",
    "Pad 8 (sweep)",
    # 96..103 Synth Effects
    "FX 1 (rain)", "FX 2 (soundtrack)", "FX 3 (crystal)",
    "FX 4 (atmosphere)", "FX 5 (brightness)", "FX 6 (goblins)",
    "FX 7 (echoes)", "FX 8 (sci-fi)",
    # 104..111 Ethnic
    "Sitar", "Banjo", "Shamisen", "Koto", "Kalimba", "Bag pipe",
    "Fiddle", "Shanai",
    # 112..119 Percussive
    "Tinkle Bell", "Agogo", "Steel Drums", "Woodblock", "Taiko Drum",
    "Melodic Tom", "Synth Drum", "Reverse Cymbal",
    # 120..127 Sound Effects
    "Guitar Fret Noise", "Breath Noise", "Seashore", "Bird Tweet",
    "Telephone Ring", "Helicopter", "Applause", "Gunshot",
)
_GM_FAMILIES: tuple[str, ...] = (
    "Piano",  # 0
    "Chromatic Percussion",  # 8
    "Organ",  # 16
    "Guitar",  # 24
    "Bass",  # 32
    "Strings",  # 40
    "Ensemble",  # 48
    "Brass",  # 56
    "Reed",  # 64
    "Pipe",  # 72
    "Synth Lead",
    "Synth Pad",
    "Synth Effects",
    "Ethnic",
    "Percussive",
    "Sound Effects",
)
_GM_FAMILY_INDEX = {index: family for index, family in enumerate(_GM_FAMILIES)}
_GM_RANGES: dict[str, tuple[int, int]] = {
    "Piano": (21, 108),
    "Chromatic Percussion": (24, 108),
    "Organ": (36, 96),
    "Guitar": (40, 88),
    "Bass": (28, 67),
    "Strings": (28, 103),
    "Ensemble": (36, 96),
    "Brass": (34, 82),
    "Reed": (50, 91),
    "Pipe": (60, 96),
    "Synth Lead": (36, 96),
    "Synth Pad": (24, 108),
    "Synth Effects": (0, 127),
    "Ethnic": (40, 96),
    "Percussive": (0, 127),
    "Sound Effects": (0, 127),
}
_GM_PERMISSIONS = Permissions(
    engine="external-not-bundled",
    sample="external-not-bundled",
    preset="external-not-bundled",
    demo="not-bundled",
    rendered_output="user-must-verify",
    notes=(
        "General MIDI program name metadata only. No SoundFont or FluidSynth "
        "binary is bundled; supply a redistributable cleared SoundFont and adapter."
    ),
)

_SYNTH_ARTICULATIONS = ("sustain", "legato", "staccato", "accent")
_GM_PROGRAM_ARTICULATIONS: dict[str, tuple[str, ...]] = {
    "Strings": ("sustain", "legato", "staccato", "spiccato", "accent", "pizzicato", "tremolo"),
    "Brass": ("sustain", "legato", "staccato", "accent"),
    "Reed": ("sustain", "legato", "staccato", "accent"),
    "Pipe": ("sustain", "legato", "staccato", "accent"),
}


def gm_program_entries() -> tuple[InstrumentEntry, ...]:
    entries: list[InstrumentEntry] = []
    for program, name in enumerate(_GM_NAMES):
        family = _GM_FAMILY_INDEX[program // 8]
        low, high = _GM_RANGES[family]
        names = _GM_PROGRAM_ARTICULATIONS.get(family, _SYNTH_ARTICULATIONS)
        fields: dict[str, object] = {
            "id": f"gm.program.{program}",
            "version": "1.0",
            "name": f"GM {program:03d} {name}",
            "family": family,
            "engine": "soundfont",
            "program": program,
            "bank": 0,
            "range": MidiRange(low=low, high=high),
            "transposition": Transposition(),
            "tuning": Tuning(id=f"gm.program.{program}.tuning", a4_hz=440.0),
            "articulations": tuple(
                ArticulationSpec(
                    name=artic_name,
                    velocity_layers=2,
                    round_robins=2 if artic_name in ("spiccato", "sustain") else 1,
                    controls={},
                    substitute=(
                        "sustain"
                        if artic_name not in ("sustain",) and artic_name in names
                        else None
                    ),
                )
                for artic_name in names
            ),
            "controller_map": _builtin_controller_map(False),
            "dependencies": (
                GM_SOUNDFONT_DEPENDENCY,
                FLUIDSYNTH_DEPENDENCY,
                f"program:{program}",
            ),
            "resource_budget": ResourceBudget(
                polyphony=64,
                voices_per_note=1,
                estimated_memory_bytes=16_000_000,
                load_time_ms=35.0,
            ),
            "preview": InstrumentPreview(
                kind="soundfont",
                description=f"GM program {program}: {name} (requires cleared SoundFont).",
                audition_notes=(60, 64, 67, 72),
                audition_seconds=Fraction(2),
            ),
            "permissions": _GM_PERMISSIONS,
        }
        entries.append(make_entry(**fields))
    return tuple(entries)


_DRUM_NOTE_NAMES: dict[int, str] = {
    35: "Acoustic Bass Drum",
    36: "Bass Drum 1",
    37: "Side Stick",
    38: "Acoustic Snare",
    39: "Hand Clap",
    40: "Electric Snare",
    41: "Low Floor Tom",
    42: "Closed Hi-Hat",
    43: "High Floor Tom",
    44: "Pedal Hi-Hat",
    45: "Low Tom",
    46: "Open Hi-Hat",
    47: "Low-Mid Tom",
    48: "Hi-Mid Tom",
    49: "Crash Cymbal 1",
    50: "High Tom",
    51: "Ride Cymbal 1",
    52: "Chinese Cymbal",
    53: "Ride Bell",
    54: "Tambourine",
    55: "Splash Cymbal",
    56: "Cowbell",
    57: "Crash Cymbal 2",
    59: "Ride Cymbal 2",
    61: "Low Bongo",
    62: "Mute Hi Conga",
    63: "Open Hi Conga",
    64: "Low Conga",
    65: "High Timbale",
    66: "Low Timbale",
    67: "High Agogo",
    68: "Low Agogo",
    69: "Cabasa",
    70: "Maracas",
    71: "Short Whistle",
    72: "Long Whistle",
    73: "Short Guiro",
    74: "Long Guiro",
    75: "Claves",
    76: "Hi Wood Block",
    77: "Low Wood Block",
    78: "Mute Cuica",
    79: "Open Cuica",
    80: "Mute Triangle",
    81: "Open Triangle",
}

DRUM_KITS: dict[str, dict[str, object]] = {
    "standard": {
        "name": "Standard Kit",
        "notes": dict(_DRUM_NOTE_NAMES),
        "description": "General MIDI standard percussion note map.",
    },
    "room": {
        "name": "Room Kit",
        "notes": dict(_DRUM_NOTE_NAMES),
        "description": "Room-tuned kit over the standard note map.",
    },
    "power": {
        "name": "Power Kit",
        "notes": dict(_DRUM_NOTE_NAMES),
        "description": "Power kit over the standard note map.",
    },
    "electronic": {
        "name": "Electronic Kit",
        "notes": {
            note: name
            for note, name in _DRUM_NOTE_NAMES.items()
            if note in {35, 36, 38, 39, 40, 42, 44, 46, 49, 51, 54, 56}
        },
        "description": "Electronic kit subset over the standard note map.",
    },
    "jazz": {
        "name": "Jazz Kit",
        "notes": {
            note: name
            for note, name in _DRUM_NOTE_NAMES.items()
            if note in {35, 36, 38, 40, 42, 44, 46, 49, 51, 53, 54, 59}
        },
        "description": "Jazz brush/ride oriented subset.",
    },
    "brush": {
        "name": "Brush Kit",
        "notes": {
            note: name
            for note, name in _DRUM_NOTE_NAMES.items()
            if note in {35, 36, 38, 39, 40, 42, 44, 46, 49, 51, 54}
        },
        "description": "Brush kit subset.",
    },
    "orchestra": {
        "name": "Orchestra Kit",
        "notes": {
            note: name
            for note, name in _DRUM_NOTE_NAMES.items()
            if note in {35, 36, 38, 41, 43, 45, 47, 48, 49, 50, 52, 55, 57}
        },
        "description": "Orchestral timpani/tom/cymbal subset.",
    },
    "sfx": {
        "name": "Sound Effects Kit",
        "notes": {
            note: name
            for note, name in _DRUM_NOTE_NAMES.items()
            if note >= 54
        },
        "description": "Percussion effects subset.",
    },
}


def drum_kit_note_map(kit: str) -> dict[int, str]:
    if kit not in DRUM_KITS:
        raise ValueError(f"Unknown GM drum kit: {kit}")
    return dict(DRUM_KITS[kit]["notes"])  # type: ignore[arg-type]


def gm_drum_entries() -> tuple[InstrumentEntry, ...]:
    entries: list[InstrumentEntry] = []
    for kit, spec in DRUM_KITS.items():
        notes = spec["notes"]
        assert isinstance(notes, dict)
        low, high = min(notes), max(notes)
        entry_id = f"gm.drum.{kit}"
        fields: dict[str, object] = {
            "id": entry_id,
            "version": "1.0",
            "name": f"GM Drum Kit: {spec['name']}",
            "family": "Drums",
            "engine": "soundfont",
            "program": 0,
            "bank": 128,
            "drum_kit": kit,
            "percussion": True,
            "range": MidiRange(low=min(low, 35), high=max(high, 81)),
            "transposition": Transposition(),
            "tuning": Tuning(id=f"{entry_id}.tuning", a4_hz=440.0),
            "articulations": (
                ArticulationSpec(name="hit", velocity_layers=3, round_robins=2),
                ArticulationSpec(
                    name="accent",
                    velocity_layers=3,
                    round_robins=2,
                    substitute="hit",
                    controls={"velocity_scale": 1.2},
                ),
                ArticulationSpec(
                    name="muted",
                    velocity_layers=2,
                    round_robins=1,
                    substitute="hit",
                    controls={"duration_scale": 0.4},
                ),
            ),
            "controller_map": _builtin_controller_map(True),
            "dependencies": (
                GM_SOUNDFONT_DEPENDENCY,
                FLUIDSYNTH_DEPENDENCY,
                f"drum-kit:{kit}",
            ),
            "resource_budget": ResourceBudget(
                polyphony=48,
                voices_per_note=1,
                estimated_memory_bytes=8_000_000,
                load_time_ms=22.0,
            ),
            "preview": InstrumentPreview(
                kind="soundfont",
                description=str(spec["description"]),
                audition_notes=tuple(sorted(notes))[:8],
                audition_seconds=Fraction(2),
            ),
            "permissions": _GM_PERMISSIONS,
        }
        entries.append(make_entry(**fields))
    return tuple(entries)


# ---------------------------------------------------------------------------
# Index, permissions views and previews
# ---------------------------------------------------------------------------


class InstrumentIndex(Record):
    format: Literal["openscissors.scoring.instruments/1"] = (
        "openscissors.scoring.instruments/1"
    )
    entries: tuple[InstrumentEntry, ...]

    @model_validator(mode="after")
    def check_index(self) -> Self:
        seen: set[str] = set()
        for entry in self.entries:
            if entry.id in seen:
                raise ValueError(f"Duplicate instrument ID: {entry.id}")
            seen.add(entry.id)
        return self

    def entry(self, instrument_id: str) -> InstrumentEntry:
        for entry in self.entries:
            if entry.id == instrument_id:
                return entry
        raise ValueError(f"Unknown instrument: {instrument_id}")

    def find(self, instrument_id: str) -> InstrumentEntry | None:
        return next((entry for entry in self.entries if entry.id == instrument_id), None)

    def by_family(self, family: str) -> tuple[InstrumentEntry, ...]:
        return tuple(entry for entry in self.entries if entry.family == family)

    def by_engine(self, engine: str) -> tuple[InstrumentEntry, ...]:
        return tuple(entry for entry in self.entries if entry.engine == engine)

    def gm_programs(self) -> tuple[InstrumentEntry, ...]:
        return tuple(
            entry
            for entry in self.entries
            if entry.id.startswith("gm.program.")
        )

    def gm_drum_kits(self) -> tuple[InstrumentEntry, ...]:
        return tuple(
            entry for entry in self.entries if entry.id.startswith("gm.drum.")
        )

    def permissions_for(self, instrument_id: str) -> dict[str, JsonValue]:
        return self.entry(instrument_id).permissions_metadata()

    def preview_for(self, instrument_id: str) -> dict[str, JsonValue]:
        entry = self.entry(instrument_id)
        return {
            "instrument": entry.id,
            "preview": entry.preview.model_dump(mode="json"),
            "permissions": entry.permissions.model_dump(mode="json"),
        }

    def summary(self) -> dict[str, JsonValue]:
        families: dict[str, int] = {}
        engines: dict[str, int] = {}
        for entry in self.entries:
            families[entry.family] = families.get(entry.family, 0) + 1
            engines[entry.engine] = engines.get(entry.engine, 0) + 1
        return {
            "format": self.format,
            "entries": len(self.entries),
            "families": dict(sorted(families.items())),
            "engines": dict(sorted(engines.items())),
            "gm_programs": len(self.gm_programs()),
            "gm_drum_kits": len(self.gm_drum_kits()),
        }


def build_default_index(extra_entries: Sequence[InstrumentEntry] = ()) -> InstrumentIndex:
    entries = (*builtin_entries(), *gm_program_entries(), *gm_drum_entries(), *extra_entries)
    return InstrumentIndex(entries=entries)


# ---------------------------------------------------------------------------
# SFZ parsing and local pack scanning (metadata only; never executes assets)
# ---------------------------------------------------------------------------


class SfzRegion(Record):
    sample: str | None = None
    lokey: int | None = Field(default=None, ge=0, le=127)
    hikey: int | None = Field(default=None, ge=0, le=127)
    pitch_keycenter: int | None = Field(default=None, ge=0, le=127)
    lovel: int | None = Field(default=None, ge=0, le=127)
    hivel: int | None = Field(default=None, ge=0, le=127)
    seq_length: int | None = Field(default=None, ge=1, le=64)
    seq_position: int | None = Field(default=None, ge=1, le=64)
    loop_mode: str | None = None
    keyswitch: int | None = Field(default=None, ge=0, le=127)
    opcodes: dict[str, str] = Field(default_factory=dict)


class SfzPatch(Record):
    format: Literal["openscissors.scoring.sfz/1"] = "openscissors.scoring.sfz/1"
    global_opcodes: dict[str, str] = Field(default_factory=dict)
    master_opcodes: dict[str, str] = Field(default_factory=dict)
    regions: tuple[SfzRegion, ...] = ()
    sample_paths: tuple[str, ...] = ()
    selected_headers: tuple[str, ...] = ()


def _parse_sfz_value(value: str) -> str:
    return value.strip().strip('"')


def parse_sfz(text: str, *, base_dir: Path | None = None, depth: int = 0) -> SfzPatch:
    """Parse an SFZ patch as data (headers/opcodes), with safe local includes."""
    if depth > 8:
        raise ValueError("SFZ include nesting is too deep")
    global_ops: dict[str, str] = {}
    master_ops: dict[str, str] = {}
    group_ops: dict[str, str] = {}
    current_header = "global"
    header_ops: dict[str, dict[str, str]] = {"global": {}, "master": {}}
    regions: list[dict[str, str]] = []
    current_region: dict[str, str] | None = None
    included: list[SfzPatch] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            if base_dir is None:
                raise ValueError(f"SFZ include at line {line_number} requires base_dir")
            spec = line[len("#include") :].strip().strip('"')
            if not spec or Path(spec).is_absolute():
                raise ValueError("SFZ includes must be relative paths")
            target = (base_dir / spec).resolve()
            if not target.is_relative_to(base_dir.resolve()):
                raise ValueError("SFZ include escapes the patch directory")
            if not target.is_file():
                raise ValueError(f"SFZ include is missing: {spec}")
            included.append(
                parse_sfz(target.read_text(encoding="utf8"), base_dir=base_dir, depth=depth + 1)
            )
            continue
        if line.startswith("<"):
            match = re.fullmatch(r"<([a-zA-Z0-9_]+)>", line)
            if not match:
                raise ValueError(f"Invalid SFZ header at line {line_number}: {line}")
            header = match.group(1).lower()
            current_header = header
            if header == "region":
                # Snapshot inherited opcodes so later header groups do not alter
                # regions that were declared earlier.
                current_region = {**global_ops, **master_ops, **group_ops}
                regions.append(current_region)
            elif header == "global":
                current_region = None
                header_ops.setdefault(header, {})
            elif header == "master":
                current_region = None
                header_ops.setdefault(header, {})
            elif header == "group":
                current_region = None
                group_ops = {}
                header_ops.setdefault(header, {})
            elif header in ("control", "curve", "effect"):
                current_region = None
                header_ops.setdefault(header, {})
            else:
                current_region = None
                header_ops.setdefault(header, {})
            continue
        if "=" not in line:
            raise ValueError(f"Invalid SFZ opcode at line {line_number}: {line}")
        key, value = line.split("=", 1)
        key = key.strip().lower()
        if not re.fullmatch(r"[a-z0-9_]+", key):
            raise ValueError(f"Invalid SFZ opcode name at line {line_number}: {key}")
        parsed = _parse_sfz_value(value)
        if current_header == "global" and current_region is None:
            global_ops[key] = parsed
        elif current_header == "master" and current_region is None:
            master_ops[key] = parsed
        elif current_header == "group" and current_region is None:
            group_ops[key] = parsed
            header_ops.setdefault(current_header, {})[key] = parsed
        elif current_region is not None:
            current_region[key] = parsed
        else:
            header_ops.setdefault(current_header, {})[key] = parsed
    control_ops = header_ops.get("control", {})
    default_path = control_ops.get("default_path", "").replace("\\", "/").strip("/")
    def _int(value: str | None) -> int | None:
        if value is None:
            return None
        return int(value)
    parsed_regions: list[SfzRegion] = []
    for region in regions:
        merged = {**global_ops, **master_ops, **region}
        sample = merged.get("sample")
        if sample is not None:
            if Path(sample).is_absolute():
                raise ValueError("SFZ sample paths must be relative")
            sample = sample.replace("\\", "/")
            if ".." in Path(sample).parts:
                raise ValueError("SFZ sample paths cannot traverse parents")
            if default_path:
                if Path(default_path).is_absolute() or ".." in Path(default_path).parts:
                    raise ValueError("SFZ default_path must stay inside the patch directory")
                prefix = f"{default_path}/"
                if not sample.startswith(prefix):
                    sample = f"{prefix}{sample}"
        keyswitch = merged.get("keyswitch")
        if keyswitch is None:
            key_value = merged.get("key")
            if key_value is not None and key_value.isdigit():
                keyswitch = key_value
        parsed_regions.append(
            SfzRegion(
                sample=sample,
                lokey=_int(merged.get("lokey")),
                hikey=_int(merged.get("hikey")),
                pitch_keycenter=_int(merged.get("pitch_keycenter")),
                lovel=_int(merged.get("lovel")),
                hivel=_int(merged.get("hivel")),
                seq_length=_int(merged.get("seq_length")),
                seq_position=_int(merged.get("seq_position")),
                loop_mode=merged.get("loop_mode"),
                keyswitch=int(keyswitch) if keyswitch is not None and str(keyswitch).isdigit() else None,
                opcodes={k: v for k, v in sorted(merged.items())},
            )
        )
    all_regions = tuple(parsed_regions)
    sample_names = [item.sample for item in parsed_regions if item.sample is not None]
    all_samples = tuple(
        dict.fromkeys(
            [*sample_names, *[s for item in included for s in item.sample_paths]]
        )
    )
    for item in included:
        all_regions = (*all_regions, *item.regions)
    return SfzPatch(
        global_opcodes=global_ops,
        master_opcodes=master_ops,
        regions=all_regions,
        sample_paths=all_samples,
        selected_headers=tuple(sorted(header_ops)),
    )


def validate_soundfont_file(path: str | Path) -> tuple[bool, tuple[str, ...]]:
    """Check that a local SoundFont has a valid RIFF/sfbk or OggS container."""
    target = Path(path)
    if not target.is_file():
        return False, ("soundfont-file-missing",)
    try:
        with target.open("rb") as handle:
            header = handle.read(12)
    except OSError:
        return False, ("soundfont-file-unreadable",)
    if len(header) < 12:
        return False, ("soundfont-file-truncated",)
    if header[:4] == b"RIFF" and header[8:12] == b"sfbk":
        return True, ()
    if header[:4] == b"OggS":
        return True, ()
    return False, ("soundfont-invalid-header",)


def validate_sample_file(path: str | Path) -> tuple[bool, tuple[str, ...]]:
    target = Path(path)
    if not target.is_file():
        return False, ("sample-file-missing",)
    try:
        with target.open("rb") as handle:
            header = handle.read(12)
    except OSError:
        return False, ("sample-file-unreadable",)
    if len(header) < 12:
        return False, ("sample-file-truncated",)
    if header[:4] in (b"RIFF", b"OggS", b"fLaC") or header[:4] == b"FORM":
        return True, ()
    return False, ("sample-invalid-header",)


class SampleDependency(Record):
    relative_path: str
    resolved_path: str | None = None
    exists: bool = False
    checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def _safe_relative(base: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute():
        raise ValueError("Pack asset paths must be relative")
    target = (base / relative).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError("Pack asset path escapes the pack directory")
    return target


class PackDescriptor(Record):
    id: Id
    name: str = ""
    version: str = Field(min_length=1)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["soundfont", "sfz", "sfizz"] = "sfz"
    engine: Literal["soundfont", "sfz", "sfizz"] = "sfz"
    path: str
    instrument_id: Id | None = None
    permissions: Permissions = Permissions()
    dependencies: tuple[str, ...] = ()
    verified: bool = False
    notes: str = ""


class PackManifest(Record):
    format: Literal["openscissors.scoring.pack/1"] = "openscissors.scoring.pack/1"
    id: Id
    name: str = ""
    version: str = Field(min_length=1)
    kind: Literal["soundfont", "sfz", "sfizz"] = "sfz"
    engine: Literal["soundfont", "sfz", "sfizz"] = "sfz"
    path: str = Field(min_length=1)
    instrument_id: Id | None = None
    family: str = ""
    program: int | None = Field(default=None, ge=0, le=127)
    bank: int = Field(default=0, ge=0, le=16383)
    drum_kit: str | None = None
    percussion: bool = False
    permissions: Permissions = Permissions()
    dependencies: tuple[str, ...] = ()
    description: str = ""

    @model_validator(mode="after")
    def check_permissions(self) -> Self:
        # Permissions are metadata only; blocked uses are reported, never hidden.
        if self.kind == "soundfont" and self.engine != "soundfont":
            raise ValueError("SoundFont pack manifests require engine='soundfont'")
        if self.kind == "sfz" and self.engine not in ("sfz", "sfizz"):
            raise ValueError("SFZ pack manifests require engine 'sfz' or 'sfizz'")
        return self


def _sample_checksums(base: Path, samples: Sequence[str]) -> tuple[SampleDependency, ...]:
    result: list[SampleDependency] = []
    for relative in samples:
        target = _safe_relative(base, relative)
        exists = target.is_file()
        checksum = None
        if exists:
            digest = hashlib.sha256()
            with target.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
            checksum = digest.hexdigest()
        result.append(
            SampleDependency(
                relative_path=relative,
                resolved_path=str(target),
                exists=exists,
                checksum=checksum,
            )
        )
    return tuple(result)


def import_sfz_patch(
    sfz_path: str | Path,
    *,
    pack_id: str,
    pack_version: str = "1.0",
    family: str = "sfz",
    name: str = "",
    engine: Literal["sfz", "sfizz"] = "sfz",
    permissions: Permissions | None = None,
    instrument_id: str | None = None,
    program: int | None = None,
) -> tuple[InstrumentEntry | None, tuple[Diagnostic, ...], tuple[SampleDependency, ...]]:
    """Build an instrument entry from an SFZ patch without executing anything."""
    path = Path(sfz_path)
    diagnostics: list[Diagnostic] = []
    if not path.is_file():
        return (
            None,
            (
                Diagnostic(
                    level="error",
                    code="instrument.sfz-file-missing",
                    message=f"SFZ patch not found: {path}",
                    object=str(path),
                ),
            ),
            (),
        )
    try:
        patch = parse_sfz(path.read_text(encoding="utf8"), base_dir=path.parent)
    except (OSError, UnicodeError, ValueError) as error:
        return (
            None,
            (
                Diagnostic(
                    level="error",
                    code="instrument.sfz-parse-error",
                    message=str(error),
                    object=str(path),
                ),
            ),
            (),
        )
    samples = _sample_checksums(path.parent, patch.sample_paths)
    missing = [item.relative_path for item in samples if not item.exists]
    invalid_samples: list[str] = []
    for item in samples:
        if item.exists and item.resolved_path is not None:
            ok, _codes = validate_sample_file(item.resolved_path)
            if not ok:
                invalid_samples.append(item.relative_path)
    if missing:
        diagnostics.append(
            Diagnostic(
                level="warning",
                code="instrument.sfz-missing-samples",
                message=f"SFZ patch has {len(missing)} missing sample file(s)",
                object=str(path),
                details={"samples": ",".join(missing[:16])},
            )
        )
    if invalid_samples:
        diagnostics.append(
            Diagnostic(
                level="warning",
                code="instrument.sfz-invalid-sample-header",
                message="SFZ patch references sample files with unrecognized headers",
                object=str(path),
                details={"samples": ",".join(invalid_samples[:16])},
            )
        )
    if not patch.regions:
        diagnostics.append(
            Diagnostic(
                level="warning",
                code="instrument.sfz-empty",
                message="SFZ patch declares no playable regions",
                object=str(path),
            )
        )
    # Derive key range and articulation metadata from regions as data.
    low = min(
        (region.lokey if region.lokey is not None else region.pitch_keycenter or 0)
        for region in patch.regions
    ) if patch.regions else 0
    high = max(
        (region.hikey if region.hikey is not None else region.pitch_keycenter or 127)
        for region in patch.regions
    ) if patch.regions else 127
    low = max(0, min(127, int(low)))
    high = max(low, min(127, int(high)))
    max_sequence = max((region.seq_length or 1 for region in patch.regions), default=1)
    # Region groups by keyswitch become articulation metadata.
    groups: dict[str, list[SfzRegion]] = {}
    for region in patch.regions:
        key = f"keyswitch-{region.keyswitch}" if region.keyswitch is not None else "sustain"
        groups.setdefault(key, []).append(region)
    articulations: list[ArticulationSpec] = []
    for _art_index, (art_name, regions) in enumerate(sorted(groups.items())):
        group_low = min(
            (region.lokey if region.lokey is not None else 0) for region in regions
        )
        group_high = max(
            (region.hikey if region.hikey is not None else 127) for region in regions
        )
        controls: dict[str, float] = {}
        if all(region.loop_mode in ("loop_continuous", "loop_sustain") for region in regions):
            controls["loop"] = 1.0
        if art_name.startswith("keyswitch-"):
            controls["keyswitch"] = float(art_name.rsplit("-", 1)[-1])
        sample_names = sorted(
            {region.sample for region in regions if region.sample is not None}
        )
        valid_sample = bool(sample_names) and all(
            (path.parent / sample).exists() for sample in sample_names
        )
        articulations.append(
            ArticulationSpec(
                name=art_name,
                range=MidiRange(low=max(0, min(127, group_low)), high=max(0, min(127, group_high))),
                velocity_layers=max(1, min(16, len(regions))),
                round_robins=max(1, min(16, max_sequence)),
                controls=controls,
                substitute="sustain" if art_name != "sustain" and "sustain" in groups else None,
                sample=(
                    sample_names[0] if len(sample_names) == 1 and valid_sample else None
                ),
            )
        )
    if not articulations:
        articulations.append(
            ArticulationSpec(name="sustain", velocity_layers=1, round_robins=1)
        )
    # Controller opcodes such as ccN are exposed as controller metadata.
    controller_map: list[ControllerMapping] = []
    seen_cc: set[int] = set()
    for region in patch.regions:
        for opcode in region.opcodes:
            match = re.fullmatch(r"cc(\d+)", opcode)
            if match:
                cc = int(match.group(1))
                if cc <= 127 and cc not in seen_cc:
                    seen_cc.add(cc)
                    controller_map.append(
                        ControllerMapping(
                            name=f"cc{cc}",
                            cc=cc,
                            default=0.0,
                            description="SFZ ccN mapping",
                        )
                    )
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    for item in samples:
        digest.update(item.relative_path.encode("utf8"))
        if item.checksum:
            digest.update(item.checksum.encode("utf8"))
        else:
            digest.update(b"missing")
    checksum = digest.hexdigest()
    entry_id = instrument_id or f"{pack_id}.instrument"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", entry_id):
        entry_id = re.sub(r"[^A-Za-z0-9_.-]", "-", entry_id)
        if not re.match(r"^[A-Za-z0-9_]", entry_id):
            entry_id = f"pack-{entry_id}"
    default_permissions = permissions or Permissions(
        engine="external-not-bundled",
        sample="external-not-bundled",
        preset="external-not-bundled",
        demo="not-bundled",
        rendered_output="user-must-verify",
        notes="Local SFZ metadata; verify sample and sfizz licensing before rendering.",
    )
    entry = InstrumentEntry(
        id=entry_id,
        version=pack_version,
        checksum=checksum,
        name=name or path.stem,
        family=family,
        engine=engine,
        program=program,
        bank=0,
        percussion=False,
        range=MidiRange(low=low, high=high),
        transposition=Transposition(),
        tuning=Tuning(id=f"{entry_id}.tuning", a4_hz=440.0),
        articulations=tuple(articulations),
        controller_map=tuple(controller_map),
        dependencies=(
            f"pack:{pack_id}",
            f"sfz-patch:{path.name}",
            *[f"sample:{item.relative_path}" for item in samples],
        ),
        resource_budget=ResourceBudget(
            polyphony=64,
            voices_per_note=max(1, max_sequence),
            estimated_memory_bytes=sum(
                Path(item.resolved_path).stat().st_size
                for item in samples
                if item.exists and item.resolved_path is not None
            ),
            load_time_ms=round(1.0 + 0.5 * len(patch.regions), 3),
        ),
        preview=InstrumentPreview(
            kind=engine,
            description=f"SFZ patch {path.name} with {len(patch.regions)} region(s).",
            audition_notes=(max(low, 60), max(0, min(127, (low + high) // 2)), min(high, 72)),
            audition_seconds=Fraction(2),
        ),
        permissions=default_permissions,
        asset_path=str(path),
    )
    if missing or invalid_samples:
        diagnostics.append(
            Diagnostic(
                level="info",
                code="instrument.sfz-dependencies",
                message="SFZ entry remains indexed with explicit missing sample diagnostics",
                object=entry.id,
                details={"missing": str(len(missing))},
            )
        )
    return entry, tuple(diagnostics), samples


class PackScanResult(Record):
    packs: tuple[PackDescriptor, ...] = ()
    entries: tuple[InstrumentEntry, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()


def scan_local_packs(directory: str | Path) -> PackScanResult:
    """Scan local JSON pack manifests; metadata only, never executes assets."""
    base = Path(directory)
    if not base.is_dir():
        return PackScanResult(
            diagnostics=(
                Diagnostic(
                    level="error",
                    code="instrument.pack-directory-missing",
                    message=f"Pack directory not found: {base}",
                    object=str(base),
                ),
            )
        )
    packs: list[PackDescriptor] = []
    entries: list[InstrumentEntry] = []
    diagnostics: list[Diagnostic] = []
    for manifest_path in sorted(base.glob("*.json")):
        if manifest_path.name.startswith("."):
            continue
        try:
            manifest = PackManifest.model_validate_json(
                manifest_path.read_text(encoding="utf8")
            )
        except Exception as error:  # noqa: BLE001 - report invalid manifests deterministically
            diagnostics.append(
                Diagnostic(
                    level="error",
                    code="instrument.pack-manifest-invalid",
                    message=f"Invalid pack manifest: {error}",
                    object=str(manifest_path),
                )
            )
            continue
        try:
            asset = _safe_relative(base, manifest.path)
        except ValueError as error:
            diagnostics.append(
                Diagnostic(
                    level="error",
                    code="instrument.pack-path-escape",
                    message=str(error),
                    object=str(manifest_path),
                )
            )
            continue
        manifest_permissions = (
            manifest.permissions
            if "permissions" in manifest.model_fields_set
            else _UNBUNDLED_PERMISSIONS
        )
        if manifest_permissions.blocked_uses():
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.pack-permissions-unverified",
                    message=(
                        f"Local pack {manifest.id} does not declare fully cleared "
                        "permissions metadata; resolution will require explicit approval."
                    ),
                    object=str(manifest_path),
                    details={"blocked": ",".join(manifest_permissions.blocked_uses())},
                )
            )
        if manifest.kind == "soundfont":
            ok, problems = validate_soundfont_file(asset)
            checksum = hashlib.sha256(asset.read_bytes()).hexdigest() if asset.is_file() else canonical_checksum({"missing": manifest.path})
            pack = PackDescriptor(
                id=manifest.id,
                name=manifest.name,
                version=manifest.version,
                checksum=checksum,
                kind=manifest.kind,
                engine=manifest.engine,
                path=str(asset),
                instrument_id=manifest.instrument_id,
                permissions=manifest_permissions,
                dependencies=manifest.dependencies,
                verified=ok,
                notes=manifest.description,
            )
            packs.append(pack)
            if not ok:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="instrument.pack-asset-invalid",
                        message=f"SoundFont asset invalid: {', '.join(problems)}",
                        object=str(asset),
                    )
                )
            else:
                entry_id = manifest.instrument_id or f"{manifest.id}.gm"
                fields: dict[str, object] = {
                    "id": entry_id,
                    "version": manifest.version,
                    "name": manifest.name or manifest.id,
                    "family": manifest.family or "soundfont",
                    "engine": "soundfont",
                    "program": manifest.program,
                    "bank": manifest.bank,
                    "drum_kit": manifest.drum_kit,
                    "percussion": manifest.percussion,
                    "range": MidiRange(low=0, high=127),
                    "transposition": Transposition(),
                    "tuning": Tuning(id=f"{entry_id}.tuning", a4_hz=440.0),
                    "articulations": tuple(
                        ArticulationSpec(name=name, velocity_layers=2, round_robins=2)
                        for name in ("sustain", "legato", "staccato", "accent")
                    ),
                    "controller_map": _builtin_controller_map(manifest.percussion),
                    "dependencies": (
                        f"pack:{manifest.id}",
                        FLUIDSYNTH_DEPENDENCY,
                        *manifest.dependencies,
                    ),
                    "resource_budget": ResourceBudget(
                        polyphony=64,
                        voices_per_note=1,
                        estimated_memory_bytes=asset.stat().st_size,
                        load_time_ms=25.0,
                    ),
                    "preview": InstrumentPreview(
                        kind="soundfont",
                        description=manifest.description
                        or f"Local SoundFont pack {manifest.id}",
                        audition_notes=(60, 64, 67),
                        audition_seconds=Fraction(2),
                    ),
                    "permissions": manifest_permissions,
                    "asset_path": str(asset),
                }
                entries.append(make_entry(**fields))
        else:
            entry, entry_diagnostics, _samples = import_sfz_patch(
                asset,
                pack_id=manifest.id,
                pack_version=manifest.version,
                family=manifest.family or "sfz",
                name=manifest.name,
                engine=manifest.engine,  # type: ignore[arg-type]
                permissions=manifest_permissions,
                instrument_id=manifest.instrument_id,
                program=manifest.program,
            )
            diagnostics.extend(entry_diagnostics)
            checksum = (
                entry.checksum if entry is not None else canonical_checksum({"manifest": manifest.id})
            )
            verified = entry is not None and not any(
                item.code in ("instrument.sfz-file-missing", "instrument.sfz-parse-error")
                for item in entry_diagnostics
            )
            packs.append(
                PackDescriptor(
                    id=manifest.id,
                    name=manifest.name,
                    version=manifest.version,
                    checksum=checksum,
                    kind=manifest.kind,
                    engine=manifest.engine,
                    path=str(asset),
                    instrument_id=entry.id if entry is not None else manifest.instrument_id,
                    permissions=manifest_permissions,
                    dependencies=manifest.dependencies,
                    verified=verified,
                    notes=manifest.description,
                )
            )
            if entry is not None:
                entries.append(entry)
    return PackScanResult(
        packs=tuple(packs), entries=tuple(entries), diagnostics=tuple(diagnostics)
    )


# ---------------------------------------------------------------------------
# Adapter interfaces: FluidSynth, SFZ/sfizz
# ---------------------------------------------------------------------------


class AdapterStatus(Record):
    adapter: Literal["fluidsynth", "sfizz", "sfz"]
    available: bool = False
    executable: str | None = None
    version: str | None = None
    asset_path: str | None = None
    missing: tuple[str, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()


class AdapterInvocation(Record):
    format: Literal["openscissors.scoring.adapter_invocation/1"] = ADAPTER_PROTOCOL
    adapter: Literal["fluidsynth", "sfizz", "sfz"]
    command: tuple[str, ...]
    available: bool = False
    asset_path: str | None = None
    midi_path: str | None = None
    output_path: str | None = None
    sample_rate: int = Field(default=48000, ge=1)
    midi_bytes: int = Field(default=0, ge=0)
    diagnostics: tuple[Diagnostic, ...] = ()
    notes: str = ""


def _which(executable: str | None, name: str) -> str | None:
    if executable:
        candidate = Path(executable)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
        found = shutil.which(executable)
        return found
    return shutil.which(name)


class FluidSynthAdapter:
    """FluidSynth command protocol; planning never executes the binary."""

    adapter = "fluidsynth"
    executable_name = "fluidsynth"

    def __init__(
        self,
        executable: str | None = None,
        *,
        runner: Callable[[AdapterInvocation], bytes] | None = None,
    ) -> None:
        self.executable = executable
        self._runner = runner

    def probe(self, soundfont_path: str | Path | None = None) -> AdapterStatus:
        resolved = _which(self.executable, self.executable_name)
        missing: list[str] = []
        diagnostics: list[Diagnostic] = []
        if resolved is None:
            missing.append("fluidsynth-executable")
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.adapter-missing",
                    message="FluidSynth executable was not found on PATH",
                    object="fluidsynth",
                    details={"install": "Install FluidSynth and place fluidsynth on PATH"},
                )
            )
        asset_value = None
        if soundfont_path is not None:
            asset = Path(soundfont_path)
            asset_value = str(asset)
            ok, problems = validate_soundfont_file(asset)
            if not ok:
                missing.extend(problems)
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="instrument.soundfont-missing",
                        message=f"SoundFont asset is not usable: {', '.join(problems)}",
                        object=str(asset),
                    )
                )
        else:
            missing.append("soundfont-file")
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.soundfont-missing",
                    message="No cleared SoundFont path was supplied",
                    object="soundfont",
                )
            )
        return AdapterStatus(
            adapter="fluidsynth",
            available=not missing,
            executable=resolved,
            version=None,
            asset_path=asset_value,
            missing=tuple(missing),
            diagnostics=tuple(diagnostics),
        )

    def plan(
        self,
        *,
        soundfont_path: str | Path,
        midi_path: str | Path = "events.mid",
        output_path: str | Path = "render.wav",
        sample_rate: int = 48000,
        gain: float = 0.0,
        midi_bytes: int = 0,
    ) -> AdapterInvocation:
        status = self.probe(soundfont_path)
        executable = status.executable or self.executable_name
        command = (
            executable,
            "-ni",
            "-r",
            str(int(sample_rate)),
            "-g",
            f"{float(gain):.3f}",
            "-F",
            str(output_path),
            str(soundfont_path),
            str(midi_path),
        )
        return AdapterInvocation(
            adapter="fluidsynth",
            command=command,
            available=status.available,
            asset_path=str(soundfont_path),
            midi_path=str(midi_path),
            output_path=str(output_path),
            sample_rate=int(sample_rate),
            midi_bytes=max(0, int(midi_bytes)),
            diagnostics=status.diagnostics,
            notes=(
                "Render through FluidSynth with a cleared redistributable SoundFont; "
                "command data only, no binary is executed during planning."
            ),
        )

    def render(
        self,
        midi_bytes: bytes,
        *,
        soundfont_path: str | Path,
        output_path: str | Path | None = None,
        midi_path: str | Path | None = None,
        sample_rate: int = 48000,
        gain: float = 0.0,
    ) -> bytes:
        status = self.probe(soundfont_path)
        if not status.available:
            raise MissingAssetError(status)
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory(prefix="openscissors-fluid-") as tmp:
            temp_dir = Path(tmp)
            midi_target = Path(midi_path) if midi_path else temp_dir / "events.mid"
            if midi_path is None:
                midi_target.write_bytes(midi_bytes)
            wav_target = Path(output_path) if output_path else temp_dir / "render.wav"
            invocation = self.plan(
                soundfont_path=soundfont_path,
                midi_path=midi_target,
                output_path=wav_target,
                sample_rate=sample_rate,
                gain=gain,
                midi_bytes=len(midi_bytes),
            )
            if self._runner is not None:
                return self._runner(invocation)
            result = subprocess.run(
                list(invocation.command),
                check=False,
                capture_output=True,
                timeout=600,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"FluidSynth failed with exit {result.returncode}: "
                    f"{result.stderr.decode('utf8', errors='replace')[:400]}"
                )
            return wav_target.read_bytes()


class SfizzAdapter:
    """sfizz renderer protocol for SFZ/SFizz patches; planning is data only."""

    adapter = "sfizz"
    executable_name = "sfizz_render"

    def __init__(
        self,
        executable: str | None = None,
        *,
        runner: Callable[[AdapterInvocation], bytes] | None = None,
    ) -> None:
        self.executable = executable
        self._runner = runner

    def probe(self, sfz_path: str | Path | None = None) -> AdapterStatus:
        resolved = _which(self.executable, self.executable_name)
        missing: list[str] = []
        diagnostics: list[Diagnostic] = []
        if resolved is None:
            missing.append("sfizz-executable")
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.adapter-missing",
                    message="sfizz_render executable was not found on PATH",
                    object="sfizz_render",
                )
            )
        asset_value = None
        if sfz_path is None:
            missing.append("sfz-patch")
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.sfz-missing",
                    message="No SFZ patch path was supplied",
                    object="sfz",
                )
            )
        else:
            asset = Path(sfz_path)
            asset_value = str(asset)
            if not asset.is_file():
                missing.append("sfz-patch-missing")
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="instrument.sfz-missing",
                        message=f"SFZ patch not found: {asset}",
                        object=str(asset),
                    )
                )
            else:
                try:
                    patch = parse_sfz(asset.read_text(encoding="utf8"), base_dir=asset.parent)
                except (OSError, UnicodeError, ValueError) as error:
                    missing.append("sfz-patch-invalid")
                    diagnostics.append(
                        Diagnostic(
                            level="warning",
                            code="instrument.sfz-invalid",
                            message=f"SFZ patch is invalid: {error}",
                            object=str(asset),
                        )
                    )
                else:
                    for relative in patch.sample_paths:
                        sample = _safe_relative(asset.parent, relative)
                        if not sample.is_file():
                            missing.append(f"sample:{relative}")
                            diagnostics.append(
                                Diagnostic(
                                    level="warning",
                                    code="instrument.sfz-missing-sample",
                                    message=f"SFZ sample is missing: {relative}",
                                    object=str(asset),
                                )
                            )
                        else:
                            ok, problems = validate_sample_file(sample)
                            if not ok:
                                missing.extend(f"{relative}:{problem}" for problem in problems)
        return AdapterStatus(
            adapter="sfizz",
            available=not missing,
            executable=resolved,
            version=None,
            asset_path=asset_value,
            missing=tuple(dict.fromkeys(missing)),
            diagnostics=tuple(diagnostics),
        )

    def plan(
        self,
        *,
        sfz_path: str | Path,
        midi_path: str | Path = "events.mid",
        output_path: str | Path = "render.wav",
        sample_rate: int = 48000,
        gain: float = 0.0,
        midi_bytes: int = 0,
    ) -> AdapterInvocation:
        status = self.probe(sfz_path)
        executable = status.executable or self.executable_name
        command = (
            executable,
            "--sfz",
            str(sfz_path),
            "--midi",
            str(midi_path),
            "--wav",
            str(output_path),
            "--samplerate",
            str(int(sample_rate)),
            "--gain",
            f"{float(gain):.3f}",
        )
        return AdapterInvocation(
            adapter="sfizz",
            command=command,
            available=status.available,
            asset_path=str(sfz_path),
            midi_path=str(midi_path),
            output_path=str(output_path),
            sample_rate=int(sample_rate),
            midi_bytes=max(0, int(midi_bytes)),
            diagnostics=status.diagnostics,
            notes="Render through sfizz_render with a local SFZ patch and cleared samples.",
        )

    def render(
        self,
        midi_bytes: bytes,
        *,
        sfz_path: str | Path,
        output_path: str | Path | None = None,
        midi_path: str | Path | None = None,
        sample_rate: int = 48000,
        gain: float = 0.0,
    ) -> bytes:
        status = self.probe(sfz_path)
        if not status.available:
            raise MissingAssetError(status)
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory(prefix="openscissors-sfizz-") as tmp:
            temp_dir = Path(tmp)
            midi_target = Path(midi_path) if midi_path else temp_dir / "events.mid"
            if midi_path is None:
                midi_target.write_bytes(midi_bytes)
            wav_target = Path(output_path) if output_path else temp_dir / "render.wav"
            invocation = self.plan(
                sfz_path=sfz_path,
                midi_path=midi_target,
                output_path=wav_target,
                sample_rate=sample_rate,
                gain=gain,
                midi_bytes=len(midi_bytes),
            )
            if self._runner is not None:
                return self._runner(invocation)
            result = subprocess.run(
                list(invocation.command),
                check=False,
                capture_output=True,
                timeout=600,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"sfizz_render failed with exit {result.returncode}: "
                    f"{result.stderr.decode('utf8', errors='replace')[:400]}"
                )
            return wav_target.read_bytes()


# Backwards-friendly alias used by adapter integrations.
SfzAdapter = SfizzAdapter
FluidSynthProtocol = FluidSynthAdapter


# ---------------------------------------------------------------------------
# Musical instruction mapping and audition plans
# ---------------------------------------------------------------------------

INSTRUCTION_RULES: dict[str, dict[str, object]] = {
    "sustain": {
        "preferred": "sustain",
        "fallbacks": ("hit",),
        "controls": {
            "duration_scale": 1.0,
            "release_scale": 1.0,
            "expression": 1.0,
            "velocity_scale": 1.0,
        },
    },
    "hit": {
        "preferred": "hit",
        "fallbacks": ("sustain",),
        "controls": {"duration_scale": 1.0, "velocity_scale": 1.0, "attack": 0.0},
    },
    "muted": {
        "preferred": "muted",
        "fallbacks": ("staccato", "sustain", "hit"),
        "controls": {"duration_scale": 0.35, "velocity_scale": 0.85, "damping": 0.5},
    },
    "slur": {
        "preferred": "legato",
        "fallbacks": ("sustain",),
        "controls": {
            "overlap_ratio": 0.14,
            "duration_scale": 1.08,
            "velocity_scale": 0.95,
            "legato": 1.0,
        },
    },
    "legato": {
        "preferred": "legato",
        "fallbacks": ("sustain",),
        "controls": {
            "overlap_ratio": 0.10,
            "duration_scale": 1.04,
            "velocity_scale": 0.97,
            "legato": 1.0,
        },
    },
    "expression": {
        "preferred": "sustain",
        "fallbacks": (),
        "controls": {"expression": 1.0, "controller": 11.0, "continuous": 1.0},
    },
    "spiccato": {
        "preferred": "spiccato",
        "fallbacks": ("staccato", "sustain"),
        "controls": {
            "duration_scale": 0.28,
            "velocity_scale": 1.12,
            "accent": 0.25,
            "short": 1.0,
        },
    },
    "staccato": {
        "preferred": "staccato",
        "fallbacks": ("sustain",),
        "controls": {"duration_scale": 0.38, "velocity_scale": 1.05, "short": 1.0},
    },
    "accent": {
        "preferred": "accent",
        "fallbacks": ("staccato", "sustain"),
        "controls": {"velocity_scale": 1.22, "accent": 0.3},
    },
    "tenuto": {
        "preferred": "tenuto",
        "fallbacks": ("sustain", "legato"),
        "controls": {"duration_scale": 0.98, "velocity_scale": 0.98},
    },
    "pizzicato": {
        "preferred": "pizzicato",
        "fallbacks": ("staccato", "sustain"),
        "controls": {"duration_scale": 0.55, "velocity_scale": 1.02, "decay_scale": 0.35},
    },
    "tremolo": {
        "preferred": "tremolo",
        "fallbacks": ("sustain",),
        "controls": {"tremolo_rate": 8.0, "tremolo_depth": 0.3},
    },
}


def _default_articulation(entry: InstrumentEntry) -> str:
    if not entry.articulations:
        return "sustain"
    names = [item.name for item in entry.articulations]
    if "sustain" in names:
        return "sustain"
    if "hit" in names:
        return "hit"
    return names[0]


def map_instruction(entry: InstrumentEntry, instruction: str) -> dict[str, JsonValue]:
    if instruction not in INSTRUCTION_RULES:
        default = _default_articulation(entry)
        return {
            "instruction": instruction,
            "available": False,
            "resolved_articulation": default,
            "substituted": True,
            "substitute_for": instruction,
            "controls": {},
            "message": f"Unknown musical instruction '{instruction}'; using {default}",
        }
    rule = INSTRUCTION_RULES[instruction]
    preferred = str(rule["preferred"])
    fallbacks = tuple(str(item) for item in rule["fallbacks"])  # type: ignore[union-attr]
    names = {item.name for item in entry.articulations}
    chosen: str | None = None
    available = False
    if preferred in names:
        chosen = preferred
        available = True
    elif instruction == "expression":
        # Expression is a continuous controller; a defined CC11 mapping or
        # builtin engine supports it even when articulation names are sparse.
        expression_cc = next(
            (item for item in entry.controller_map if item.name == "expression"),
            None,
        )
        if expression_cc is not None or entry.engine == "builtin":
            chosen = preferred if preferred in names else _default_articulation(entry)
        else:
            chosen = _default_articulation(entry)
    else:
        for fallback in fallbacks:
            if fallback in names:
                chosen = fallback
                break
        if chosen is None:
            chosen = _default_articulation(entry)
    controls: dict[str, JsonValue] = dict(rule["controls"])  # type: ignore[arg-type]
    spec = entry.articulation(chosen)
    if spec is not None:
        for key, value in spec.controls.items():
            controls.setdefault(key, value)
    if instruction == "expression":
        controls.setdefault("controller", 11.0)
        if entry.engine != "builtin" and not any(
            item.name == "expression" for item in entry.controller_map
        ):
            available = False
            controls["expression_fallback"] = "velocity"
    return {
        "instruction": instruction,
        "available": available,
        "resolved_articulation": chosen,
        "substituted": not available,
        "substitute_for": None if available else preferred,
        "controls": controls,
        "message": (
            f"{instruction} maps to {chosen}"
            if available
            else f"{instruction} is unavailable on {entry.id}; audition substitute {chosen}"
        ),
    }


def instruction_map(entry: InstrumentEntry) -> tuple[dict[str, JsonValue], ...]:
    return tuple(
        map_instruction(entry, instruction) for instruction in INSTRUCTION_RULES
    )


def unavailable_articulations(entry: InstrumentEntry) -> tuple[str, ...]:
    return tuple(
        instruction
        for instruction in INSTRUCTION_RULES
        if not bool(map_instruction(entry, instruction)["available"])
    )


def articulation_plan(
    entry: InstrumentEntry, requested: Sequence[str]
) -> tuple[dict[str, JsonValue], ...]:
    """Map requested score articulations/instructions to patch controls."""
    if not requested:
        requested = [_default_articulation(entry)]
    return tuple(map_instruction(entry, item) for item in requested)


# ---------------------------------------------------------------------------
# Resolution against an environment
# ---------------------------------------------------------------------------


_UNBUNDLED_PERMISSIONS = Permissions(
    engine="external-not-bundled",
    sample="external-not-bundled",
    preset="external-not-bundled",
    demo="not-bundled",
    rendered_output="user-must-verify",
    notes="No explicit cleared permissions metadata was supplied for this local pack.",
)


class InstrumentEnvironment(Record):
    fluid_executable: str | None = None
    soundfont_path: str | None = None
    soundfont_permissions: Permissions | None = None
    sfizz_executable: str | None = None
    sfz_permissions: Permissions | None = None
    packs: tuple[PackDescriptor, ...] = ()
    extra_paths: dict[str, str] = Field(default_factory=dict)

    def fluidsynth(self) -> FluidSynthAdapter:
        return FluidSynthAdapter(
            self.fluid_executable or self.extra_paths.get("fluidsynth")
        )

    def sfizz(self) -> SfizzAdapter:
        return SfizzAdapter(self.sfizz_executable or self.extra_paths.get("sfizz_render"))


class InstrumentResolutionResult(Record):
    resolutions: tuple[InstrumentResolution, ...] = ()
    substitutions: tuple[Substitution, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    missing_packs: tuple[str, ...] = ()
    nondeterministic: tuple[str, ...] = ()
    environment_available: dict[str, bool] = Field(default_factory=dict)


_GM_FALLBACKS: dict[str, str] = {
    "Piano": "osc.piano",
    "Chromatic Percussion": "osc.harpsichord",
    "Organ": "osc.organ",
    "Guitar": "osc.guitar",
    "Bass": "osc.bass",
    "Strings": "osc.strings",
    "Ensemble": "osc.choir",
    "Brass": "osc.horn",
    "Reed": "osc.clarinet",
    "Pipe": "osc.flute",
    "Synth Lead": "osc.synth-lead",
    "Synth Pad": "osc.synth-pad",
    "Synth Effects": "osc.synth-pad",
    "Ethnic": "osc.guitar",
    "Percussive": "osc.percussion",
    "Sound Effects": "osc.synth-pad",
    "Drums": "osc.drums",
    "soundfont": "osc.piano",
}


_FAMILY_FALLBACKS: dict[str, str] = {
    "keys": "osc.piano",
    "keyboard": "osc.piano",
    "piano": "osc.piano",
    "strings": "osc.strings",
    "woodwinds": "osc.flute",
    "woodwind": "osc.flute",
    "brass": "osc.horn",
    "bass": "osc.bass",
    "plucked": "osc.guitar",
    "guitar": "osc.guitar",
    "voices": "osc.choir",
    "choir": "osc.choir",
    "synth": "osc.synth-pad",
    "percussion": "osc.percussion",
    "drums": "osc.drums",
}


def fallback_instrument(entry: InstrumentEntry | None, *, percussion: bool = False) -> str:
    if entry is not None:
        if entry.family in _GM_FALLBACKS:
            return _GM_FALLBACKS[entry.family]
        lowered = entry.family.lower()
        if lowered in _FAMILY_FALLBACKS:
            return _FAMILY_FALLBACKS[lowered]
        if entry.percussion or entry.drum_kit is not None:
            return "osc.drums"
    return "osc.drums" if percussion else "osc.piano"


def _requested_instrument(voice) -> str:
    if voice.percussion:
        if voice.drum_kit and voice.drum_kit.startswith("gm."):
            return voice.drum_kit
        if voice.drum_kit and f"gm.drum.{voice.drum_kit}" in DRUM_KITS:
            return f"gm.drum.{voice.drum_kit}"
        if voice.instrument == "osc.piano":
            return "osc.drums"
    return voice.instrument


def _missing_pack_ids(entry: InstrumentEntry) -> tuple[str, ...]:
    result: list[str] = []
    for dependency in entry.dependencies:
        if dependency.startswith("pack:"):
            result.append(dependency[len("pack:") :])
        elif dependency.startswith("sample:"):
            result.append(entry.id)
    return tuple(dict.fromkeys(result))


def _asset_usable(entry: InstrumentEntry, environment: InstrumentEnvironment) -> tuple[bool, tuple[str, ...], tuple[Diagnostic, ...]]:
    if entry.engine == "builtin":
        blocked = entry.permissions.blocked_uses()
        if blocked:
            return (
                False,
                (),
                (
                    Diagnostic(
                        level="error",
                        code="instrument.permission-blocked",
                        message=(
                            f"Built-in instrument {entry.id} has blocked permission uses: "
                            f"{', '.join(blocked)}"
                        ),
                        object=entry.id,
                        instrument=entry.id,
                        details={"blocked": ",".join(blocked)},
                    ),
                ),
            )
        return True, (), ()
    if entry.engine == "soundfont":
        adapter = environment.fluidsynth()
        asset = entry.asset_path or environment.soundfont_path
        # GM entries require the explicit cleared GM SoundFont and adapter.
        if entry.id.startswith("gm."):
            asset = environment.soundfont_path
        status = adapter.probe(asset)
        diagnostics = list(status.diagnostics)
        missing = list(status.missing)
        if entry.id.startswith("gm.") and environment.soundfont_path is None:
            missing.append("cleared-soundfont")
        if not status.available:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.missing-pack",
                    message=(
                        f"{entry.id} requires a cleared SoundFont pack and FluidSynth "
                        f"adapter; missing: {', '.join(dict.fromkeys(missing))}"
                    ),
                    object=entry.id,
                    instrument=entry.id,
                    details={"missing": ",".join(dict.fromkeys(missing))},
                )
            )
            return False, tuple(dict.fromkeys(missing)), tuple(diagnostics)
        blocked = entry.permissions.blocked_uses()
        # A supplied cleared pack or explicit environment permissions metadata
        # may clear the external dependency; otherwise it stays blocked.
        environment_cleared = (
            environment.soundfont_permissions is not None
            and not environment.soundfont_permissions.blocked_uses()
        )
        matching_pack = next(
            (
                pack
                for pack in environment.packs
                if pack.kind == "soundfont"
                and (pack.instrument_id == entry.id or entry.id.startswith("gm."))
                and not pack.permissions.blocked_uses()
            ),
            None,
        )
        if blocked and matching_pack is None and not environment_cleared:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.permission-review-required",
                    message=(
                        f"SoundFont asset for {entry.id} is present but its permissions "
                        "metadata is not cleared in this environment"
                    ),
                    object=entry.id,
                    instrument=entry.id,
                    details={"blocked": ",".join(blocked)},
                )
            )
            return False, (), tuple(diagnostics)
        return True, (), tuple(diagnostics)
    if entry.engine in ("sfz", "sfizz"):
        adapter = environment.sfizz()
        asset = entry.asset_path
        if asset is None:
            # Find a scanned pack pointing to the entry.
            pack = next(
                (item for item in environment.packs if item.instrument_id == entry.id),
                None,
            )
            asset = pack.path if pack is not None else None
        if asset is None:
            diagnostics = (
                Diagnostic(
                    level="warning",
                    code="instrument.missing-pack",
                    message=f"{entry.id} has no local SFZ patch path",
                    object=entry.id,
                    instrument=entry.id,
                    details={"missing": "sfz-patch"},
                ),
            )
            return False, ("sfz-patch",), diagnostics
        status = adapter.probe(asset)
        if not status.available:
            diagnostics = list(status.diagnostics)
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.missing-pack",
                    message=(
                        f"{entry.id} requires a cleared SFZ patch, samples and sfizz "
                        f"adapter; missing: {', '.join(status.missing)}"
                    ),
                    object=entry.id,
                    instrument=entry.id,
                    details={"missing": ",".join(status.missing)},
                )
            )
            return False, tuple(status.missing), tuple(diagnostics)
        blocked = entry.permissions.blocked_uses()
        environment_cleared = (
            environment.sfz_permissions is not None
            and not environment.sfz_permissions.blocked_uses()
        )
        matching_pack = next(
            (
                pack
                for pack in environment.packs
                if pack.instrument_id == entry.id and not pack.permissions.blocked_uses()
            ),
            None,
        )
        if blocked and matching_pack is None and not environment_cleared:
            return (
                False,
                (),
                (
                    Diagnostic(
                        level="warning",
                        code="instrument.permission-review-required",
                        message=(
                            f"SFZ patch for {entry.id} is present but permissions metadata "
                            "is not cleared in this environment"
                        ),
                        object=entry.id,
                        instrument=entry.id,
                        details={"blocked": ",".join(blocked)},
                    ),
                ),
            )
        return True, (), ()
    return False, ("unknown-engine",), ()


def instrument_availability(
    entry: InstrumentEntry, environment: InstrumentEnvironment
) -> tuple[bool, tuple[str, ...], tuple[Diagnostic, ...]]:
    """Public availability probe used by audition classification and delivery."""
    return _asset_usable(entry, environment)


def external_asset_path(
    entry: InstrumentEntry, environment: InstrumentEnvironment
) -> str | None:
    """Return the external bank or SFZ path used for an available entry."""
    if entry.engine == "soundfont":
        if entry.id.startswith("gm."):
            return environment.soundfont_path
        if entry.asset_path:
            return entry.asset_path
        pack = next(
            (
                item
                for item in environment.packs
                if item.kind == "soundfont"
                and (item.instrument_id == entry.id or entry.id.startswith("gm."))
            ),
            None,
        )
        return pack.path if pack is not None else environment.soundfont_path
    if entry.engine in ("sfz", "sfizz"):
        if entry.asset_path:
            return entry.asset_path
        pack = next(
            (item for item in environment.packs if item.instrument_id == entry.id),
            None,
        )
        return pack.path if pack is not None else None
    return None


def resolve_instruments(
    score: Score,
    *,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
) -> InstrumentResolutionResult:
    """Resolve every voice against the index and environment with honest fallbacks."""
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    resolutions: list[InstrumentResolution] = []
    substitutions: list[Substitution] = []
    diagnostics: list[Diagnostic] = []
    missing_packs: list[str] = []
    nondeterministic: list[str] = []
    adapter_statuses: dict[str, bool] = {}
    for voice in score.voices:
        requested_id = _requested_instrument(voice)
        requested_entry = idx.find(requested_id)
        if requested_entry is None:
            fallback_id = "osc.drums" if voice.percussion else "osc.piano"
            fallback = idx.entry(fallback_id)
            diagnostic = Diagnostic(
                level="warning",
                code="instrument.unknown",
                message=(
                    f"Voice {voice.id} requests unknown instrument {requested_id}; "
                    f"using {fallback.id}"
                ),
                object=voice.id,
                voice=voice.id,
                instrument=requested_id,
            )
            diagnostics.append(diagnostic)
            substitutions.append(
                Substitution(
                    voice=voice.id,
                    requested=requested_id,
                    substitute=fallback.id,
                    source="builtin-fallback",
                    available=True,
                    note="Requested instrument is not in the index.",
                )
            )
            resolutions.append(
                _resolution_for(
                    voice.id,
                    fallback,
                    source="fallback",
                    fallback_of=requested_id,
                    diagnostics=(diagnostic,),
                )
            )
            continue
        available, missing, entry_diagnostics = _asset_usable(requested_entry, env)
        diagnostics.extend(entry_diagnostics)
        if available:
            if requested_entry.engine in ("soundfont", "sfz", "sfizz"):
                nondeterministic.append(f"engine:{requested_entry.engine}:{requested_entry.id}")
                adapter_statuses[requested_entry.engine] = True
            resolutions.append(
                _resolution_for(
                    voice.id,
                    requested_entry,
                    source="engine",
                    fallback_of=None,
                    diagnostics=(),
                )
            )
        else:
            missing_packs.extend(_missing_pack_ids(requested_entry))
            fallback_id = fallback_instrument(requested_entry, percussion=voice.percussion)
            fallback = idx.find(fallback_id) or idx.entry("osc.piano")
            if requested_entry.id.startswith("gm.") and env.soundfont_path is None:
                missing_packs.append(GM_SOUNDFONT_PACK)
            if requested_entry.engine in ("sfz", "sfizz") and requested_entry.dependencies:
                # pack dependency already captured by _missing_pack_ids
                pass
            reason = ", ".join(missing) if missing else "permissions or dependency review"
            substitution = Substitution(
                voice=voice.id,
                requested=requested_entry.id,
                substitute=fallback.id,
                source="builtin-fallback",
                available=True,
                note=(
                    f"{requested_entry.id} unavailable ({reason}); auditioning "
                    f"{fallback.id} substitute."
                ),
            )
            substitutions.append(substitution)
            diagnostic = Diagnostic(
                level="warning",
                code="instrument.fallback",
                message=(
                    f"Voice {voice.id} requested {requested_entry.id} but uses built-in "
                    f"substitute {fallback.id}: {reason}"
                ),
                object=voice.id,
                voice=voice.id,
                instrument=requested_entry.id,
                details={"substitute": fallback.id, "missing": reason},
            )
            diagnostics.append(diagnostic)
            resolutions.append(
                _resolution_for(
                    voice.id,
                    fallback,
                    source="fallback",
                    fallback_of=requested_entry.id,
                    diagnostics=(*entry_diagnostics, diagnostic),
                )
            )
    return InstrumentResolutionResult(
        resolutions=tuple(resolutions),
        substitutions=tuple(substitutions),
        diagnostics=tuple(diagnostics),
        missing_packs=tuple(dict.fromkeys(missing_packs)),
        nondeterministic=tuple(dict.fromkeys(nondeterministic)),
        environment_available={
            **adapter_statuses,
            "fluidsynth": bool(env.fluidsynth().probe(env.soundfont_path).available),
            "sfizz": bool(env.sfizz().probe(None).executable),
        },
    )


def _resolution_for(
    voice_id: str,
    entry: InstrumentEntry,
    *,
    source: Literal["engine", "fallback", "frozen"],
    fallback_of: str | None,
    diagnostics: tuple[Diagnostic, ...],
) -> InstrumentResolution:
    return InstrumentResolution(
        voice=voice_id,
        instrument=entry.id,
        version=entry.version,
        checksum=entry.checksum,
        family=entry.family,
        engine=entry.engine,
        program=entry.program,
        bank=entry.bank,
        drum_kit=entry.drum_kit,
        range=entry.range,
        transposition=entry.transposition,
        tuning=entry.tuning,
        instruction_map=instruction_map(entry),
        unavailable_articulations=unavailable_articulations(entry),
        dependencies_ok=(source == "engine"),
        resource_budget=entry.resource_budget,
        permissions=entry.permissions,
        available=True,
        source=source,
        fallback_of=fallback_of,
        frozen_reference=None,
    )


# ---------------------------------------------------------------------------
# Audition plans and GM coverage report
# ---------------------------------------------------------------------------


class AuditionPlan(Record):
    format: Literal["openscissors.scoring.audition/1"] = "openscissors.scoring.audition/1"
    instrument: Id
    playable: bool
    engine: str
    preview: InstrumentPreview
    notes: tuple[int, ...] = ()
    instructions: tuple[dict[str, JsonValue], ...] = ()
    substitutions: tuple[dict[str, JsonValue], ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    permissions: Permissions
    substitute_instrument: Id | None = None


def audition_plan(
    instrument_id: str,
    *,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
    articulation: str | None = None,
) -> AuditionPlan:
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    entry = idx.find(instrument_id)
    if entry is None:
        fallback = idx.entry("osc.piano")
        return AuditionPlan(
            instrument=instrument_id,
            playable=True,
            engine="builtin",
            preview=fallback.preview,
            notes=fallback.preview.audition_notes,
            instructions=instruction_map(fallback),
            substitutions=(
                {
                    "requested": instrument_id,
                    "substitute": fallback.id,
                    "source": "builtin-fallback",
                    "available": True,
                },
            ),
            diagnostics=(
                Diagnostic(
                    level="warning",
                    code="instrument.unknown",
                    message=f"Unknown instrument {instrument_id}; auditioning osc.piano",
                    instrument=instrument_id,
                ),
            ),
            permissions=fallback.permissions,
            substitute_instrument=fallback.id,
        )
    available, missing, diagnostics = _asset_usable(entry, env)
    requested = [articulation] if articulation is not None else ["sustain", "legato", "spiccato"]
    mapped = articulation_plan(entry, requested)
    instructions = mapped
    substitutions: list[dict[str, JsonValue]] = []
    for item in mapped:
        if item["substituted"]:
            substitutions.append(
                {
                    "requested": item["instruction"],
                    "substitute": item["resolved_articulation"],
                    "source": "articulation-substitute",
                    "available": bool(item["available"]),
                    "note": item["message"],
                }
            )
    if not available:
        fallback_id = fallback_instrument(entry, percussion=entry.percussion)
        fallback = idx.find(fallback_id) or idx.entry("osc.piano")
        substitutions.insert(
            0,
            {
                "requested": entry.id,
                "substitute": fallback.id,
                "source": "builtin-fallback",
                "available": True,
                "note": (
                    f"{entry.id} unavailable ({', '.join(missing) or 'dependency review'}); "
                    f"auditioning {fallback.id}"
                ),
            },
        )
        fallback_mapped = articulation_plan(fallback, requested)
        return AuditionPlan(
            instrument=entry.id,
            playable=True,
            engine=entry.engine,
            preview=entry.preview,
            notes=entry.preview.audition_notes,
            instructions=fallback_mapped,
            substitutions=tuple(substitutions),
            diagnostics=tuple(diagnostics)
            + (
                Diagnostic(
                    level="warning",
                    code="instrument.audition-fallback",
                    message=(
                        f"Auditioning built-in substitute {fallback.id} for {entry.id}"
                    ),
                    instrument=entry.id,
                    details={"substitute": fallback.id},
                ),
            ),
            permissions=entry.permissions,
            substitute_instrument=fallback.id,
        )
    return AuditionPlan(
        instrument=entry.id,
        playable=True,
        engine=entry.engine,
        preview=entry.preview,
        notes=entry.preview.audition_notes,
        instructions=instructions,
        substitutions=tuple(substitutions),
        diagnostics=diagnostics,
        permissions=entry.permissions,
        substitute_instrument=None,
    )


def gm_coverage(
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
) -> dict[str, JsonValue]:
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    programs = idx.gm_programs()
    kits = idx.gm_drum_kits()
    program_ids = {entry.id for entry in programs}
    expected_ids = {f"gm.program.{number}" for number in range(128)}
    missing_program_ids = sorted(expected_ids - program_ids)
    fluid = env.fluidsynth().probe(env.soundfont_path)
    sfizz = env.sfizz().probe(None)
    return {
        "programs_declared": len(programs),
        "program_semantic_coverage": 128 - len(missing_program_ids),
        "program_slots_complete": not missing_program_ids and len(programs) == 128,
        "missing_program_ids": missing_program_ids,
        "kits_declared": len(kits),
        "kits": [
            {
                "id": entry.id,
                "kit": entry.drum_kit,
                "notes": len(drum_kit_note_map(entry.drum_kit or "standard")),
                "dependencies": list(entry.dependencies),
            }
            for entry in kits
        ],
        "soundfont_pack": GM_SOUNDFONT_PACK,
        "soundfont_present": bool(env.soundfont_path and fluid.available),
        "adapter_available": {
            "fluidsynth": fluid.available,
            "sfizz": bool(sfizz.executable),
        },
        "audio_available": bool(fluid.available and env.soundfont_path),
        "missing_dependencies": list(
            dict.fromkeys(
                [
                    *([GM_SOUNDFONT_PACK, "cleared-soundfont"] if not env.soundfont_path else []),
                    *(["fluidsynth-executable"] if fluid.executable is None else []),
                ]
            )
        ),
        "honest_note": (
            "All 128 GM program slots and the declared drum kits are indexed as "
            "semantic metadata. Audio rendering requires a user-supplied cleared "
            "SoundFont and FluidSynth; no third-party assets are bundled."
        ),
    }


# ---------------------------------------------------------------------------
# Program mapping used by MIDI/MusicXML interchange
# ---------------------------------------------------------------------------

_BUILTIN_TO_GM: dict[str, int] = {
    "osc.piano": 0,
    "osc.electric-piano": 4,
    "osc.harpsichord": 6,
    "osc.guitar": 24,
    "osc.bass": 32,
    "osc.strings": 48,
    "osc.violin": 40,
    "osc.viola": 41,
    "osc.cello": 42,
    "osc.contrabass": 43,
    "osc.flute": 73,
    "osc.oboe": 68,
    "osc.clarinet": 71,
    "osc.bassoon": 70,
    "osc.horn": 60,
    "osc.trumpet": 56,
    "osc.trombone": 57,
    "osc.tuba": 58,
    "osc.harp": 46,
    "osc.choir": 52,
    "osc.synth-pad": 89,
    "osc.synth-lead": 81,
    "osc.organ": 16,
    "osc.percussion": 0,
    "osc.drums": 0,
}


def program_for_instrument(instrument_id: str, *, percussion: bool = False) -> int:
    if percussion:
        return 0
    if instrument_id.startswith("gm.program."):
        suffix = instrument_id.rsplit(".", 1)[-1]
        if suffix.isdigit() and 0 <= int(suffix) <= 127:
            return int(suffix)
    return _BUILTIN_TO_GM.get(instrument_id, 0)


def instrument_for_program(program: int) -> str:
    if not 0 <= program <= 127:
        raise ValueError("GM program must lie in 0..127")
    return f"gm.program.{program}"


__all__ = [
    "ADAPTER_PROTOCOL",
    "AdapterInvocation",
    "AdapterStatus",
    "AdapterUnavailableError",
    "ArticulationSpec",
    "AuditionPlan",
    "ControllerMapping",
    "DRUM_KITS",
    "FLUIDSYNTH_DEPENDENCY",
    "FluidSynthAdapter",
    "FluidSynthProtocol",
    "GM_SOUNDFONT_PACK",
    "INSTRUCTION_RULES",
    "InstrumentEntry",
    "InstrumentEnvironment",
    "InstrumentIndex",
    "InstrumentPreview",
    "InstrumentResolutionResult",
    "MissingAssetError",
    "PackDescriptor",
    "PackManifest",
    "PackScanResult",
    "SampleDependency",
    "SfzAdapter",
    "SfzPatch",
    "SfzRegion",
    "SfizzAdapter",
    "articulation_plan",
    "audition_plan",
    "build_default_index",
    "builtin_entries",
    "canonical_checksum",
    "drum_kit_note_map",
    "external_asset_path",
    "fallback_instrument",
    "gm_coverage",
    "gm_drum_entries",
    "gm_program_entries",
    "import_sfz_patch",
    "instruction_map",
    "instrument_availability",
    "instrument_for_program",
    "make_entry",
    "map_instruction",
    "parse_sfz",
    "program_for_instrument",
    "resolve_instruments",
    "scan_local_packs",
    "unavailable_articulations",
    "validate_sample_file",
    "validate_soundfont_file",
]
