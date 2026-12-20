"""Typed audition inventory, classification and real-patch audition routing.

This module separates four categories explicitly:

``factory``
    Deterministic built-in original patches that always play in-process.
``installed``
    External SoundFont or SFZ/SFizz libraries present and cleared in the
    supplied :class:`InstrumentEnvironment`; their bank checksum, permissions,
    estimated resources and adapter measurements are recorded.
``missing``
    Requested programs whose bank/adapter dependency is absent or not cleared.
``substitute``
    Declared deterministic built-in substitutes with explicit fallback
    differences.

Planning and classification never execute a binary.  Only an explicit
measurement or audition render calls an adapter, and the measured wall time is
reported separately from deterministic data.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from ..timing import Record
from .audio_io import decode_audio_bytes, encode_audio, sha256_bytes, sha256_file
from .clock import MeterMap, TempoEvent, TempoMap
from .instruments import (
    AdapterUnavailableError,
    FluidSynthAdapter,
    InstrumentEntry,
    InstrumentEnvironment,
    InstrumentIndex,
    Permissions,
    SfizzAdapter,
    audition_plan,
    build_default_index,
    external_asset_path,
    fallback_instrument,
    instrument_availability,
    parse_sfz,
    validate_soundfont_file,
)
from .midi import export_midi
from .models import Diagnostic, Note, Performance, Pitch, Score, Voice
from .synth import DEFAULT_SAMPLE_RATE, audition_audio_for_plan

__all__ = [
    "AuditionCandidate",
    "AuditionCategory",
    "AuditionInventory",
    "AuditionMeasurement",
    "DEFAULT_AUDITION_INSTRUMENTS",
    "classify_auditions",
    "default_audition_instruments",
    "measure_audition",
    "measure_installed",
    "render_audition",
]

AuditionCategory = Literal["factory", "installed", "missing", "substitute"]

DEFAULT_AUDITION_INSTRUMENTS: tuple[str, ...] = (
    "osc.piano",
    "osc.harp",
    "osc.violin",
    "osc.strings",
    "gm.program.0",
    "gm.program.40",
    "gm.program.46",
    "gm.program.48",
)
"""Piano, harp, solo violin and string section as factory and GM requests."""


class AuditionCandidate(Record):
    id: str = Field(min_length=1)
    requested: str = Field(min_length=1)
    instrument: str = Field(min_length=1)
    category: AuditionCategory
    playable: bool
    engine: str = Field(min_length=1)
    patch: str = Field(min_length=1)
    program: int | None = Field(default=None, ge=0, le=127)
    bank: int | None = Field(default=None, ge=0, le=16383)
    bank_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    bank_path: str | None = None
    bank_bytes: int = Field(default=0, ge=0)
    entry_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    license: str = ""
    permissions: Permissions
    estimated_memory_bytes: int = Field(default=0, ge=0)
    voices: int = Field(default=1, ge=1)
    estimated_load_time_ms: float = Field(default=0.0, ge=0)
    load_time_ms: float | None = Field(default=None, ge=0)
    adapter: str | None = None
    missing_dependencies: tuple[str, ...] = ()
    fallback_differences: tuple[str, ...] = ()
    source: Literal["engine", "builtin-fallback", "frozen"] = "engine"
    notes: str = ""


class AuditionInventory(Record):
    format: Literal["openscissors.scoring.audition_inventory/1"] = (
        "openscissors.scoring.audition_inventory/1"
    )
    requested: tuple[str, ...] = ()
    factory: tuple[AuditionCandidate, ...] = ()
    installed: tuple[AuditionCandidate, ...] = ()
    missing: tuple[AuditionCandidate, ...] = ()
    substitutes: tuple[AuditionCandidate, ...] = ()
    environment_available: dict[str, bool] = Field(default_factory=dict)
    diagnostics: tuple[Diagnostic, ...] = ()
    measured: bool = False

    @model_validator(mode="after")
    def check_unique(self) -> AuditionInventory:
        ids = [
            item.id
            for group in (self.factory, self.installed, self.missing, self.substitutes)
            for item in group
        ]
        if len(ids) != len(set(ids)):
            raise ValueError("Audition candidate IDs must be unique")
        return self

    def all_candidates(self) -> tuple[AuditionCandidate, ...]:
        return self.factory + self.installed + self.missing + self.substitutes

    def find(self, candidate_id: str) -> AuditionCandidate:
        for item in self.all_candidates():
            if item.id == candidate_id:
                return item
        raise ValueError(f"Unknown audition candidate: {candidate_id}")

    def summary(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "requested": list(self.requested),
            "counts": {
                "factory": len(self.factory),
                "installed": len(self.installed),
                "missing": len(self.missing),
                "substitute": len(self.substitutes),
            },
            "playable": {
                "factory": [item.id for item in self.factory if item.playable],
                "installed": [item.id for item in self.installed if item.playable],
            },
            "substitute_for": {
                item.requested: item.instrument for item in self.substitutes
            },
            "missing_requests": [item.requested for item in self.missing],
            "environment_available": dict(sorted(self.environment_available.items())),
            "measured": self.measured,
            "diagnostics": [item.model_dump(mode="json") for item in self.diagnostics],
        }


class AuditionMeasurement(Record):
    format: Literal["openscissors.scoring.audition_measurement/1"] = (
        "openscissors.scoring.audition_measurement/1"
    )
    requested: str
    instrument: str
    category: AuditionCategory
    engine: str
    adapter: str
    patch: str
    program: int | None = None
    bank: int | None = None
    bank_hash: str | None = None
    license: str = ""
    permissions: Permissions
    load_time_ms: float | None = Field(default=None, ge=0)
    estimated_memory_bytes: int = Field(default=0, ge=0)
    voices: int = Field(default=1, ge=1)
    frames: int = Field(ge=0)
    sample_rate: int = Field(gt=0)
    peak: float = Field(ge=0)
    rms: float = Field(ge=0)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    external_engine: bool = False
    original_synthesis: bool = True
    fallback_instrument: str | None = None
    fallback_differences: tuple[str, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()


def default_audition_instruments() -> tuple[str, ...]:
    return DEFAULT_AUDITION_INSTRUMENTS


def _license_label(permissions: Permissions) -> str:
    blocked = permissions.blocked_uses()
    status = "cleared" if not blocked else f"blocked:{','.join(blocked)}"
    parts = [
        f"{status}",
        f"engine={permissions.engine}",
        f"sample={permissions.sample}",
        f"preset={permissions.preset}",
        f"demo={permissions.demo}",
        f"rendered_output={permissions.rendered_output}",
    ]
    if permissions.notes:
        parts.append(permissions.notes)
    return "; ".join(parts)


def _fallback_differences(
    requested: InstrumentEntry,
    substitute: InstrumentEntry,
    missing: Sequence[str],
) -> tuple[str, ...]:
    differences: list[str] = [f"missing:{item}" for item in missing]
    if requested.engine != substitute.engine:
        differences.append(f"engine:{requested.engine}->{substitute.engine}")
    if requested.program != substitute.program:
        differences.append(
            f"program:{requested.program if requested.program is not None else 'none'}"
            f"->{substitute.program if substitute.program is not None else 'none'}"
        )
    if requested.bank != substitute.bank:
        differences.append(f"bank:{requested.bank}->{substitute.bank}")
    if requested.family != substitute.family:
        differences.append(f"family:{requested.family}->{substitute.family}")
    if requested.preview.kind != substitute.preview.kind:
        differences.append(
            f"timbre:{requested.preview.kind}->{substitute.preview.kind}"
        )
    requested_articulations = {item.name for item in requested.articulations}
    substitute_articulations = {item.name for item in substitute.articulations}
    lost = sorted(requested_articulations - substitute_articulations)
    if lost:
        differences.append(f"articulations-missing:{','.join(lost)}")
    extra = sorted(substitute_articulations - requested_articulations)
    if extra:
        differences.append(f"articulations-extra:{','.join(extra)}")
    if requested.velocity_layers != substitute.velocity_layers:
        differences.append(
            f"velocity-layers:{requested.velocity_layers}->{substitute.velocity_layers}"
        )
    if requested.round_robins != substitute.round_robins:
        differences.append(
            f"round-robins:{requested.round_robins}->{substitute.round_robins}"
        )
    return tuple(differences)


def _candidate_for_entry(
    requested_id: str,
    entry: InstrumentEntry,
    *,
    index: InstrumentIndex,
    environment: InstrumentEnvironment,
) -> tuple[AuditionCandidate, tuple[Diagnostic, ...], list[AuditionCandidate]]:
    available, missing, diagnostics = instrument_availability(entry, environment)
    if available and entry.engine == "builtin":
        candidate = AuditionCandidate(
            id=f"factory:{entry.id}",
            requested=requested_id,
            instrument=entry.id,
            category="factory",
            playable=True,
            engine=entry.engine,
            patch=entry.name or entry.id,
            program=entry.program,
            bank=entry.bank,
            bank_hash=None,
            bank_path=None,
            bank_bytes=0,
            entry_checksum=entry.checksum,
            license=_license_label(entry.permissions),
            permissions=entry.permissions,
            estimated_memory_bytes=entry.resource_budget.estimated_memory_bytes,
            voices=entry.resource_budget.polyphony,
            estimated_load_time_ms=entry.resource_budget.load_time_ms,
            load_time_ms=None,
            adapter=None,
            missing_dependencies=(),
            fallback_differences=(),
            source="engine",
            notes=entry.preview.description,
        )
        return candidate, diagnostics, []
    if available:
        asset_path = external_asset_path(entry, environment)
        bank_hash: str | None = None
        bank_bytes = 0
        effective_permissions = entry.permissions
        pack = next(
            (
                item
                for item in environment.packs
                if item.instrument_id == entry.id
                or (entry.engine == "soundfont" and entry.id.startswith("gm."))
            ),
            None,
        )
        if pack is not None:
            if not pack.permissions.blocked_uses():
                effective_permissions = pack.permissions
            bank_hash = pack.checksum
        if entry.engine == "soundfont" and environment.soundfont_permissions is not None:
            if not environment.soundfont_permissions.blocked_uses():
                effective_permissions = environment.soundfont_permissions
        if entry.engine in ("sfz", "sfizz") and environment.sfz_permissions is not None:
            if not environment.sfz_permissions.blocked_uses():
                effective_permissions = environment.sfz_permissions
        if asset_path is not None:
            asset = Path(asset_path)
            if asset.is_file():
                bank_bytes = asset.stat().st_size
                if entry.engine == "soundfont":
                    bank_hash = sha256_file(asset)
                elif bank_hash is None:
                    bank_hash = _sfz_bank_hash(asset)
        adapter_name = "fluidsynth" if entry.engine == "soundfont" else "sfizz"
        candidate = AuditionCandidate(
            id=f"installed:{entry.id}",
            requested=requested_id,
            instrument=entry.id,
            category="installed",
            playable=True,
            engine=entry.engine,
            patch=entry.name or entry.id,
            program=entry.program,
            bank=entry.bank,
            bank_hash=bank_hash,
            bank_path=asset_path,
            bank_bytes=bank_bytes,
            entry_checksum=entry.checksum,
            license=_license_label(effective_permissions),
            permissions=effective_permissions,
            estimated_memory_bytes=entry.resource_budget.estimated_memory_bytes,
            voices=entry.resource_budget.polyphony,
            estimated_load_time_ms=entry.resource_budget.load_time_ms,
            load_time_ms=None,
            adapter=adapter_name,
            missing_dependencies=(),
            fallback_differences=(),
            source="engine",
            notes=entry.preview.description,
        )
        return candidate, diagnostics, []
    reason_missing = missing or ("dependency-review",)
    missing_candidate = AuditionCandidate(
        id=f"missing:{entry.id}",
        requested=requested_id,
        instrument=entry.id,
        category="missing",
        playable=False,
        engine=entry.engine,
        patch=entry.name or entry.id,
        program=entry.program,
        bank=entry.bank,
        bank_hash=None,
        bank_path=external_asset_path(entry, environment),
        bank_bytes=0,
        entry_checksum=entry.checksum,
        license=_license_label(entry.permissions),
        permissions=entry.permissions,
        estimated_memory_bytes=entry.resource_budget.estimated_memory_bytes,
        voices=entry.resource_budget.polyphony,
        estimated_load_time_ms=entry.resource_budget.load_time_ms,
        load_time_ms=None,
        adapter="fluidsynth" if entry.engine == "soundfont" else (
            "sfizz" if entry.engine in ("sfz", "sfizz") else None
        ),
        missing_dependencies=tuple(reason_missing),
        fallback_differences=(),
        source="engine",
        notes="Requested program is unavailable without its pack, adapter and cleared permissions.",
    )
    fallback_id = fallback_instrument(entry, percussion=entry.percussion)
    fallback = index.find(fallback_id) or index.entry("osc.piano")
    differences = _fallback_differences(entry, fallback, reason_missing)
    substitute = AuditionCandidate(
        id=f"substitute:{requested_id}->{fallback.id}",
        requested=requested_id,
        instrument=fallback.id,
        category="substitute",
        playable=True,
        engine=fallback.engine,
        patch=fallback.name or fallback.id,
        program=fallback.program,
        bank=fallback.bank,
        bank_hash=None,
        bank_path=None,
        bank_bytes=0,
        entry_checksum=fallback.checksum,
        license=_license_label(fallback.permissions),
        permissions=fallback.permissions,
        estimated_memory_bytes=fallback.resource_budget.estimated_memory_bytes,
        voices=fallback.resource_budget.polyphony,
        estimated_load_time_ms=fallback.resource_budget.load_time_ms,
        load_time_ms=None,
        adapter=None,
        missing_dependencies=(),
        fallback_differences=differences,
        source="builtin-fallback",
        notes=f"Declared deterministic substitute for {entry.id}.",
    )
    return missing_candidate, diagnostics, [substitute]


def _sfz_bank_hash(path: Path) -> str | None:
    try:
        patch = parse_sfz(path.read_text(encoding="utf8"), base_dir=path.parent)
    except (OSError, UnicodeError, ValueError):
        return None
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    for relative in sorted(patch.sample_paths):
        sample = (path.parent / relative).resolve()
        if sample.is_file():
            digest.update(relative.encode("utf8"))
            digest.update(bytes.fromhex(sha256_file(sample)))
    return digest.hexdigest()


def _environment_available(environment: InstrumentEnvironment) -> dict[str, bool]:
    fluid_status = FluidSynthAdapter(
        environment.fluid_executable or environment.extra_paths.get("fluidsynth")
    ).probe(None)
    sfizz_status = SfizzAdapter(
        environment.sfizz_executable or environment.extra_paths.get("sfizz_render")
    ).probe(None)
    soundfont_ok = False
    if environment.soundfont_path is not None:
        soundfont_ok, _problems = validate_soundfont_file(environment.soundfont_path)
    return {
        "fluidsynth-executable": fluid_status.executable is not None,
        "sfizz-executable": sfizz_status.executable is not None,
        "soundfont": soundfont_ok and environment.soundfont_path is not None,
        "soundfont-cleared": bool(
            soundfont_ok
            and environment.soundfont_permissions is not None
            and not environment.soundfont_permissions.blocked_uses()
        ),
        "sfz-packs": any(pack.kind in ("sfz", "sfizz") for pack in environment.packs),
    }


def _dedupe_diagnostics(items: Sequence[Diagnostic]) -> tuple[Diagnostic, ...]:
    seen: set[tuple[str, str, str]] = set()
    result: list[Diagnostic] = []
    for item in items:
        key = (item.code, item.object, item.message)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return tuple(result)


def classify_auditions(
    requested: Sequence[str] | None = None,
    *,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
    measure: bool = False,
) -> AuditionInventory:
    """Classify requested programs into factory, installed, missing and substitutes."""
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    identifiers = tuple(requested) if requested is not None else DEFAULT_AUDITION_INSTRUMENTS
    if not identifiers:
        raise ValueError("At least one requested instrument is required")
    seen: set[str] = set()
    for identifier in identifiers:
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("Instrument identifiers must be non-empty strings")
        if identifier in seen:
            raise ValueError(f"Duplicate requested instrument: {identifier}")
        seen.add(identifier)
    factory: list[AuditionCandidate] = []
    installed: list[AuditionCandidate] = []
    missing: list[AuditionCandidate] = []
    substitutes: list[AuditionCandidate] = []
    diagnostics: list[Diagnostic] = []
    for identifier in identifiers:
        entry = idx.find(identifier)
        if entry is None:
            fallback = idx.entry("osc.piano")
            unknown_permissions = Permissions(
                engine="unknown",
                sample="not_applicable",
                preset="unknown",
                demo="unknown",
                rendered_output="unknown",
                notes="Unknown instrument; no declared bank or permissions metadata.",
            )
            missing.append(
                AuditionCandidate(
                    id=f"missing:{identifier}",
                    requested=identifier,
                    instrument=identifier,
                    category="missing",
                    playable=False,
                    engine="unknown",
                    patch=identifier,
                    license=_license_label(unknown_permissions),
                    permissions=unknown_permissions,
                    estimated_memory_bytes=0,
                    voices=1,
                    missing_dependencies=("unknown-instrument",),
                    source="engine",
                    notes="Instrument ID is not present in the index.",
                )
            )
            differences = _fallback_differences(entry or fallback, fallback, ("unknown-instrument",))
            substitutes.append(
                AuditionCandidate(
                    id=f"substitute:{identifier}->{fallback.id}",
                    requested=identifier,
                    instrument=fallback.id,
                    category="substitute",
                    playable=True,
                    engine=fallback.engine,
                    patch=fallback.name or fallback.id,
                    program=fallback.program,
                    bank=fallback.bank,
                    entry_checksum=fallback.checksum,
                    license=_license_label(fallback.permissions),
                    permissions=fallback.permissions,
                    estimated_memory_bytes=fallback.resource_budget.estimated_memory_bytes,
                    voices=fallback.resource_budget.polyphony,
                    estimated_load_time_ms=fallback.resource_budget.load_time_ms,
                    fallback_differences=differences,
                    source="builtin-fallback",
                    notes="Unknown instrument resolved to the default built-in piano.",
                )
            )
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="instrument.unknown",
                    message=f"Unknown instrument {identifier}; substitute {fallback.id} declared",
                    instrument=identifier,
                )
            )
            continue
        candidate, item_diagnostics, item_substitutes = _candidate_for_entry(
            identifier, entry, index=idx, environment=env
        )
        diagnostics.extend(item_diagnostics)
        if candidate.category == "factory":
            factory.append(candidate)
        elif candidate.category == "installed":
            installed.append(candidate)
        else:
            missing.append(candidate)
            substitutes.extend(item_substitutes)
    inventory = AuditionInventory(
        requested=identifiers,
        factory=tuple(factory),
        installed=tuple(installed),
        missing=tuple(missing),
        substitutes=tuple(substitutes),
        environment_available=_environment_available(env),
        diagnostics=_dedupe_diagnostics(diagnostics),
        measured=False,
    )
    if measure and inventory.installed:
        inventory = measure_installed(inventory, index=idx, environment=env)
    return inventory


def _audition_score(
    instrument_id: str, notes: Sequence[int], *, program: int | None = None
) -> tuple[Score, Performance]:
    midi_instrument = instrument_id
    if program is not None and not instrument_id.startswith("gm.program."):
        midi_instrument = f"gm.program.{program}"
    voice = Voice(
        id="audition",
        instrument=midi_instrument,
        notes=tuple(
            Note(
                id=f"audition-{index + 1}",
                onset=index,
                duration=1,
                pitch=Pitch.from_midi(int(note)),
                velocity=96,
            )
            for index, note in enumerate(notes)
        ),
    )
    score = Score(
        id="audition",
        title="Audition phrase",
        meter=MeterMap(),
        tempo=TempoMap(events=(TempoEvent(at=0, bpm=120),)),
        length=max(1, len(notes)),
        voices=(voice,),
    )
    return score, Performance(id="perf-audition", score_id=score.id)


def _external_adapter(
    entry: InstrumentEntry, environment: InstrumentEnvironment, asset_path: str
) -> tuple[FluidSynthAdapter | SfizzAdapter, str]:
    if entry.engine == "soundfont":
        adapter = environment.fluidsynth()
        return adapter, asset_path
    if entry.engine in ("sfz", "sfizz"):
        adapter = environment.sfizz()
        return adapter, asset_path
    raise AdapterUnavailableError(f"Unsupported external engine: {entry.engine}")


def _render_external_audition(
    candidate: AuditionCandidate,
    entry: InstrumentEntry,
    *,
    index: InstrumentIndex,
    environment: InstrumentEnvironment,
    sample_rate: int,
    seed: int,
    notes: Sequence[int],
) -> tuple[np.ndarray, float, bytes, str]:
    asset_path = external_asset_path(entry, environment)
    if asset_path is None:
        raise AdapterUnavailableError("No asset path is available for the requested bank")
    adapter, path = _external_adapter(entry, environment, asset_path)
    score, performance = _audition_score(entry.id, notes, program=entry.program)
    midi_bytes, _loss = export_midi(score, performance, index=index)
    started = time.perf_counter()
    if isinstance(adapter, FluidSynthAdapter):
        raw = adapter.render(
            midi_bytes, soundfont_path=path, sample_rate=sample_rate, gain=0.5
        )
    else:
        raw = adapter.render(
            midi_bytes, sfz_path=path, sample_rate=sample_rate, gain=0.5
        )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    audio = decode_audio_bytes(raw, sample_rate=sample_rate, channels=2)
    return audio, elapsed_ms, raw, asset_path


def _audio_checksum(audio: np.ndarray, sample_rate: int) -> str:
    return sha256_bytes(encode_audio(audio, format="wav", sample_rate=sample_rate))


def _measurement_from_candidate(
    candidate: AuditionCandidate,
    *,
    audio: np.ndarray,
    sample_rate: int,
    checksum: str,
    load_time_ms: float | None,
    external_engine: bool,
    fallback_instrument: str | None = None,
    diagnostics: Sequence[Diagnostic] = (),
) -> AuditionMeasurement:
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    rms = float(np.sqrt(np.mean(audio * audio))) if audio.size else 0.0
    return AuditionMeasurement(
        requested=candidate.requested,
        instrument=candidate.instrument,
        category=candidate.category,
        engine=candidate.engine,
        adapter=candidate.adapter or ("builtin-synth" if not external_engine else ""),
        patch=candidate.patch,
        program=candidate.program,
        bank=candidate.bank,
        bank_hash=candidate.bank_hash,
        license=candidate.license,
        permissions=candidate.permissions,
        load_time_ms=load_time_ms,
        estimated_memory_bytes=candidate.estimated_memory_bytes,
        voices=candidate.voices,
        frames=int(audio.shape[0]),
        sample_rate=sample_rate,
        peak=peak,
        rms=rms,
        checksum=checksum,
        external_engine=external_engine,
        original_synthesis=not external_engine,
        fallback_instrument=fallback_instrument,
        fallback_differences=candidate.fallback_differences,
        diagnostics=tuple(diagnostics),
    )


def _render_audition_details(
    instrument_id: str,
    *,
    articulation: str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
) -> tuple[np.ndarray, dict[str, object], AuditionMeasurement]:
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    if sample_rate <= 0:
        raise ValueError("Sample rate must be positive")
    inventory = classify_auditions([instrument_id], index=idx, environment=env)
    requested_candidate = next(
        (
            item
            for item in inventory.all_candidates()
            if item.requested == instrument_id and item.category != "substitute"
        ),
        None,
    )
    substitute_candidate = next(
        (item for item in inventory.substitutes if item.requested == instrument_id),
        None,
    )
    plan = audition_plan(
        instrument_id, index=idx, environment=env, articulation=articulation
    )
    notes = tuple(plan.notes or plan.preview.audition_notes or (60, 64, 67))
    if requested_candidate is not None and requested_candidate.category == "installed":
        entry = idx.find(requested_candidate.instrument)
        external_error: str | None = None
        if entry is not None:
            try:
                audio, elapsed_ms, raw, asset_path = _render_external_audition(
                    requested_candidate,
                    entry,
                    index=idx,
                    environment=env,
                    sample_rate=sample_rate,
                    seed=seed,
                    notes=notes,
                )
            except Exception as error:  # noqa: BLE001 - diagnose and fall back honestly
                external_error = f"{type(error).__name__}: {error}"
                audio = None
            else:
                instruction_record = next(
                    (
                        dict(item)
                        for item in plan.instructions
                        if item.get("instruction") == (articulation or "sustain")
                    ),
                    dict(plan.instructions[0]) if plan.instructions else {},
                )
                peak = float(np.max(np.abs(audio))) if audio.size else 0.0
                rms = float(np.sqrt(np.mean(audio * audio))) if audio.size else 0.0
                metadata: dict[str, object] = {
                    "requested_instrument": instrument_id,
                    "instrument": entry.id,
                    "fallback_instrument": None,
                    "requested_instruction": instruction_record.get(
                        "instruction", articulation or "sustain"
                    ),
                    "resolved_articulation": instruction_record.get(
                        "resolved_articulation", "sustain"
                    ),
                    "articulation_substituted": bool(
                        instruction_record.get("substituted", False)
                    ),
                    "controls": instruction_record.get("controls", {}),
                    "notes": list(notes),
                    "sample_rate": sample_rate,
                    "duration_seconds": float(audio.shape[0]) / sample_rate,
                    "substitutions": [dict(item) for item in plan.substitutions],
                    "diagnostics": [item.model_dump(mode="json") for item in plan.diagnostics],
                    "stats": {
                        "frames": int(audio.shape[0]),
                        "peak": peak,
                        "rms": rms,
                        "notes_rendered": len(notes),
                        "external_engine": True,
                        "load_time_ms": round(elapsed_ms, 3),
                    },
                    "original_synthesis": False,
                    "external_engine": True,
                    "adapter": requested_candidate.adapter,
                    "asset_path": asset_path,
                    "bank_hash": requested_candidate.bank_hash,
                    "license": requested_candidate.license,
                    "permissions": requested_candidate.permissions.model_dump(mode="json"),
                    "patch": requested_candidate.patch,
                    "program": requested_candidate.program,
                    "bank": requested_candidate.bank,
                    "category": requested_candidate.category,
                    "requested_category": requested_candidate.category,
                    "memory_estimate_bytes": requested_candidate.estimated_memory_bytes,
                    "voices": requested_candidate.voices,
                    "estimated_load_time_ms": requested_candidate.estimated_load_time_ms,
                    "load_time_ms": round(elapsed_ms, 3),
                    "fallback_differences": list(requested_candidate.fallback_differences),
                    "missing_dependencies": list(requested_candidate.missing_dependencies),
                    "wire_bytes": len(raw),
                    "candidate": requested_candidate.model_dump(mode="json"),
                }
                checksum = sha256_bytes(raw)
                measurement = _measurement_from_candidate(
                    requested_candidate,
                    audio=audio,
                    sample_rate=sample_rate,
                    checksum=checksum,
                    load_time_ms=round(elapsed_ms, 3),
                    external_engine=True,
                    diagnostics=plan.diagnostics,
                )
                return audio, metadata, measurement
        # External path failed; fall back to deterministic synthesis and record why.
        audio, metadata = audition_audio_for_plan(
            plan, sample_rate=sample_rate, seed=seed, index=idx
        )
        metadata["external_engine"] = False
        metadata["external_error"] = external_error
        metadata["category"] = "installed"
        metadata["requested_category"] = "installed"
        metadata["adapter"] = requested_candidate.adapter
        metadata["patch"] = requested_candidate.patch
        metadata["bank_hash"] = requested_candidate.bank_hash
        metadata["license"] = requested_candidate.license
        metadata["permissions"] = requested_candidate.permissions.model_dump(mode="json")
        metadata["memory_estimate_bytes"] = requested_candidate.estimated_memory_bytes
        metadata["voices"] = requested_candidate.voices
        metadata["estimated_load_time_ms"] = requested_candidate.estimated_load_time_ms
        metadata["load_time_ms"] = None
        metadata["fallback_differences"] = list(requested_candidate.fallback_differences)
        metadata["missing_dependencies"] = list(requested_candidate.missing_dependencies)
        metadata["candidate"] = requested_candidate.model_dump(mode="json")
        diagnostics = list(plan.diagnostics) + [
            Diagnostic(
                level="warning",
                code="audition.external-render-failed",
                message=(
                    f"External audition for {requested_candidate.instrument} failed; "
                    f"using deterministic synthesis: {external_error}"
                ),
                instrument=requested_candidate.instrument,
            )
        ]
        metadata["diagnostics"] = [
            item.model_dump(mode="json") if isinstance(item, Diagnostic) else item
            for item in diagnostics
        ]
        audio_checksum = _audio_checksum(audio, sample_rate)
        measurement = _measurement_from_candidate(
            requested_candidate,
            audio=audio,
            sample_rate=sample_rate,
            checksum=audio_checksum,
            load_time_ms=None,
            external_engine=False,
            fallback_instrument=str(metadata.get("instrument", "osc.piano")),
            diagnostics=diagnostics,
        )
        return audio, metadata, measurement

    audio, metadata = audition_audio_for_plan(
        plan, sample_rate=sample_rate, seed=seed, index=idx
    )
    category_candidate = requested_candidate or substitute_candidate
    if category_candidate is None:
        raise ValueError(f"Unable to classify audition instrument {instrument_id}")
    metadata["external_engine"] = False
    metadata["category"] = category_candidate.category
    metadata["requested_category"] = (
        requested_candidate.category
        if requested_candidate is not None
        else "missing"
    )
    metadata["adapter"] = None
    metadata["patch"] = category_candidate.patch
    metadata["bank_hash"] = category_candidate.bank_hash
    metadata["license"] = category_candidate.license
    metadata["permissions"] = category_candidate.permissions.model_dump(mode="json")
    metadata["memory_estimate_bytes"] = category_candidate.estimated_memory_bytes
    metadata["voices"] = category_candidate.voices
    metadata["estimated_load_time_ms"] = category_candidate.estimated_load_time_ms
    metadata["load_time_ms"] = None
    metadata["fallback_differences"] = list(category_candidate.fallback_differences)
    metadata["missing_dependencies"] = list(category_candidate.missing_dependencies)
    metadata["candidate"] = category_candidate.model_dump(mode="json")
    audio_checksum = _audio_checksum(audio, sample_rate)
    measurement = _measurement_from_candidate(
        category_candidate,
        audio=audio,
        sample_rate=sample_rate,
        checksum=audio_checksum,
        load_time_ms=None,
        external_engine=False,
        fallback_instrument=(
            str(metadata.get("instrument"))
            if metadata.get("fallback_instrument") is not None
            else None
        ),
        diagnostics=plan.diagnostics,
    )
    return audio, metadata, measurement


def render_audition(
    instrument_id: str,
    *,
    articulation: str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
) -> tuple[np.ndarray, dict[str, object]]:
    """Audition the requested patch, the real installed bank, or its substitute."""
    audio, metadata, _measurement = _render_audition_details(
        instrument_id,
        articulation=articulation,
        sample_rate=sample_rate,
        seed=seed,
        environment=environment,
        index=index,
    )
    return audio, metadata


def measure_audition(
    instrument_id: str,
    *,
    articulation: str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 1,
    environment: InstrumentEnvironment | None = None,
    index: InstrumentIndex | None = None,
) -> AuditionMeasurement:
    """Render one audition and return typed measurements and provenance."""
    _audio, _metadata, measurement = _render_audition_details(
        instrument_id,
        articulation=articulation,
        sample_rate=sample_rate,
        seed=seed,
        environment=environment,
        index=index,
    )
    return measurement


def measure_installed(
    inventory: AuditionInventory,
    *,
    index: InstrumentIndex | None = None,
    environment: InstrumentEnvironment | None = None,
    sample_rate: int = 8000,
    seed: int = 1,
) -> AuditionInventory:
    """Run the actual adapter for every installed candidate and record load time."""
    idx = index or build_default_index()
    env = environment or InstrumentEnvironment()
    updated: list[AuditionCandidate] = []
    diagnostics = list(inventory.diagnostics)
    for candidate in inventory.installed:
        audio, metadata, measurement = _render_audition_details(
            candidate.requested,
            sample_rate=sample_rate,
            seed=seed,
            environment=env,
            index=idx,
        )
        del audio
        errors = [
            item
            for item in metadata.get("diagnostics", [])
            if isinstance(item, dict) and item.get("code") == "audition.external-render-failed"
        ]
        if errors:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    code="audition.external-render-failed",
                    message=str(errors[0].get("message", "External adapter render failed")),
                    instrument=candidate.instrument,
                )
            )
        updated.append(
            candidate.model_copy(
                update={
                    "load_time_ms": measurement.load_time_ms
                    if measurement.external_engine
                    else None,
                }
            )
        )
    return inventory.model_copy(
        update={
            "installed": tuple(updated),
            "diagnostics": _dedupe_diagnostics(diagnostics),
            "measured": True,
        }
    )
