"""Tests for instrument/pack protocols, instruction mapping, synths and audition."""

from __future__ import annotations

import hashlib
import json
import struct
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors.scoring import synth
from openscissors.scoring.clock import MeterMap, TempoMap
from openscissors.scoring.instruments import (
    AdapterInvocation,
    AdapterUnavailableError,
    ArticulationSpec,
    ControllerMapping,
    FluidSynthAdapter,
    InstrumentEntry,
    InstrumentEnvironment,
    MissingAssetError,
    PackManifest,
    Permissions,
    SfizzAdapter,
    articulation_plan,
    audition_plan,
    build_default_index,
    gm_coverage,
    import_sfz_patch,
    instruction_map,
    make_entry,
    map_instruction,
    parse_sfz,
    resolve_instruments,
    scan_local_packs,
    unavailable_articulations,
    validate_sample_file,
    validate_soundfont_file,
)
from openscissors.scoring.models import (
    InstrumentResolution,
    MidiRange,
    Note,
    Pitch,
    ResourceBudget,
    Score,
    Tuning,
    Voice,
)
from openscissors.scoring.synth import (
    RenderEvent,
    audition_audio,
    instrument_kind,
    patch_for,
    render_click,
    render_percussion_hit,
    synthesize_events,
    synthesize_note,
    tuning_offset_cents,
)


def _cleared_permissions() -> Permissions:
    return Permissions(
        engine="cleared",
        sample="cleared",
        preset="cleared",
        demo="cleared",
        rendered_output="cleared",
    )


def _fake_executable(path: Path, name: str) -> Path:
    target = path / name
    target.write_text("#!/bin/sh\nexit 1\n", encoding="utf8")
    target.chmod(0o755)
    return target


def _minimal_wav(path: Path, payload: bytes = b"\x00\x00\x00\x00") -> Path:
    data = b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WAVE" + payload
    path.write_bytes(data)
    return path


def _minimal_soundfont(path: Path) -> Path:
    # Only the container header is inspected; this is a generated test proxy,
    # not a bundled third-party SoundFont.
    path.write_bytes(b"RIFF" + struct.pack("<I", 4) + b"sfbk")
    return path


def _sfz_fixture(base: Path) -> tuple[Path, Path]:
    (base / "samples").mkdir(parents=True, exist_ok=True)
    sample = _minimal_wav(base / "samples" / "tone.wav")
    text = """<control>
default_path=samples/
<global>
ampeg_attack=0.01
<group>
lokey=60
hikey=72
seq_length=2
seq_position=1
cc1=1
<region>
sample=tone.wav
pitch_keycenter=60
loop_mode=loop_sustain
lovel=0
hivel=80
<region>
sample=tone.wav
pitch_keycenter=60
loop_mode=no_loop
lovel=81
hivel=127
keyswitch=36
"""
    patch = base / "patch.sfz"
    patch.write_text(text, encoding="utf8")
    return patch, sample


def _simple_score(voices: tuple[Voice, ...]) -> Score:
    return Score(
        id="instrument-score",
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(4),
        voices=voices,
    )


def _single_note_voice(voice_id: str, instrument: str, *, percussion: bool = False) -> Voice:
    return Voice(
        id=voice_id,
        instrument=instrument,
        percussion=percussion,
        notes=(
            Note(id=f"{voice_id}-n1", onset=0, duration=1, pitch=Pitch.parse("C4")),
        ),
    )


def test_index_entries_metadata_permissions_and_gm_coverage() -> None:
    index = build_default_index()
    summary = index.summary()
    assert summary["format"] == "openscissors.scoring.instruments/1"
    assert summary["entries"] == 161
    assert summary["gm_programs"] == 128
    assert summary["gm_drum_kits"] == 8
    assert summary["engines"] == {"builtin": 25, "soundfont": 136}
    assert len(index.gm_programs()) == 128
    assert len(index.gm_drum_kits()) == 8
    assert {entry.id for entry in index.gm_programs()} == {
        f"gm.program.{number}" for number in range(128)
    }
    piano = index.entry("osc.piano")
    assert piano.engine == "builtin"
    assert piano.family == "keys"
    assert piano.range.low == 21 and piano.range.high == 108
    assert [item.name for item in piano.articulations] == [
        "sustain",
        "legato",
        "staccato",
        "accent",
        "tenuto",
    ]
    assert len(piano.checksum) == 64
    assert piano.dependencies == ()
    assert piano.permissions.blocked_uses() == ()
    assert piano.permissions.is_cleared("engine")
    assert piano.permissions.is_cleared("sample")
    piano_meta = index.permissions_for("osc.piano")
    assert piano_meta["blocked_uses"] == []
    assert piano_meta["instrument"] == "osc.piano"
    assert index.preview_for("osc.piano")["preview"]["kind"] == "synth"
    gm = index.entry("gm.program.0")
    assert gm.engine == "soundfont"
    assert gm.program == 0
    assert gm.family == "Piano"
    assert "pack:sf2-gm-cleared" in gm.dependencies
    assert "adapter:fluidsynth" in gm.dependencies
    assert "engine" in gm.permissions.blocked_uses()
    kit = index.entry("gm.drum.standard")
    assert kit.percussion is True and kit.drum_kit == "standard"
    assert kit.dependencies[-1] == "drum-kit:standard"
    assert index.by_family("keys")
    assert len(index.by_engine("builtin")) == 25
    with pytest.raises(ValueError):
        index.entry("missing.instrument")
    assert index.find("missing.instrument") is None
    with pytest.raises(ValueError):
        build_default_index((piano,))
    with pytest.raises(ValueError):
        InstrumentEntry(
            id="bad",
            version="1",
            checksum="0" * 64,
            articulations=(
                ArticulationSpec(name="sustain"),
                ArticulationSpec(name="sustain"),
            ),
        )
    with pytest.raises(ValueError):
        ArticulationSpec(name="sustain", controls={"Bad Control": 1.0})
    # make_entry computes a deterministic content checksum and validates fields.
    entry = make_entry(
        id="test.synth",
        version="1.0",
        name="Test",
        family="keys",
        engine="builtin",
        range=MidiRange(low=24, high=96),
        resource_budget=ResourceBudget(polyphony=16, load_time_ms=2.5),
    )
    assert isinstance(entry, InstrumentEntry)
    assert len(entry.checksum) == 64
    assert make_entry(**entry.model_dump(exclude={"checksum"})) == entry
    coverage = gm_coverage(index)
    assert coverage["programs_declared"] == 128
    assert coverage["program_semantic_coverage"] == 128
    assert coverage["program_slots_complete"] is True
    assert coverage["missing_program_ids"] == []
    assert coverage["kits_declared"] == 8
    assert len(coverage["kits"]) == 8
    assert coverage["kits"][0]["notes"] > 0
    assert coverage["soundfont_pack"] == "sf2-gm-cleared"
    assert coverage["soundfont_present"] is False
    assert coverage["audio_available"] is False
    assert "sf2-gm-cleared" in coverage["missing_dependencies"]
    json.dumps(coverage)


def test_resolution_reports_missing_packs_and_uses_explicit_fallbacks(tmp_path) -> None:
    score = _simple_score(
        (
            _single_note_voice("v1", "gm.program.0"),
            _single_note_voice("v2", "gm.program.40"),
            _single_note_voice("v3", "gm.drum.standard", percussion=True),
            _single_note_voice("v4", "company.unknown-patch"),
            _single_note_voice("v5", "osc.violin"),
        )
    )
    default = resolve_instruments(score)
    by_voice = {item.voice: item for item in default.resolutions}
    assert by_voice["v1"].instrument == "osc.piano"
    assert by_voice["v1"].source == "fallback"
    assert by_voice["v1"].fallback_of == "gm.program.0"
    assert by_voice["v2"].instrument == "osc.strings"
    assert by_voice["v3"].instrument == "osc.drums"
    assert by_voice["v4"].instrument == "osc.piano"
    assert by_voice["v4"].source == "fallback"
    assert by_voice["v4"].fallback_of == "company.unknown-patch"
    assert by_voice["v5"].instrument == "osc.violin"
    assert by_voice["v5"].source == "engine"
    assert "sf2-gm-cleared" in default.missing_packs
    assert default.nondeterministic == ()
    assert {item.voice for item in default.substitutions} == {"v1", "v2", "v3", "v4"}
    assert all(item.source == "builtin-fallback" for item in default.substitutions)
    codes = [item.code for item in default.diagnostics]
    assert "instrument.unknown" in codes
    assert codes.count("instrument.fallback") == 3
    assert "instrument.adapter-missing" in codes
    assert "instrument.soundfont-missing" in codes
    result_without = resolve_instruments(score, environment=InstrumentEnvironment())
    assert result_without.environment_available["fluidsynth"] is False
    assert result_without.environment_available["sfizz"] is False
    assert by_voice["v5"].available is True

    soundfont = _minimal_soundfont(tmp_path / "cleared.sf2")
    fluid = _fake_executable(tmp_path, "fake-fluidsynth")
    cleared = InstrumentEnvironment(
        fluid_executable=str(fluid),
        soundfont_path=str(soundfont),
        soundfont_permissions=_cleared_permissions(),
    )
    with_assets = resolve_instruments(score, environment=cleared)
    resolved = {item.voice: item for item in with_assets.resolutions}
    assert resolved["v1"].instrument == "gm.program.0"
    assert resolved["v1"].source == "engine"
    assert resolved["v1"].engine == "soundfont"
    assert resolved["v2"].instrument == "gm.program.40"
    assert resolved["v3"].instrument == "gm.drum.standard"
    assert resolved["v4"].instrument == "osc.piano"  # unknown still falls back
    assert with_assets.environment_available["fluidsynth"] is True
    assert set(with_assets.nondeterministic) == {
        "engine:soundfont:gm.program.0",
        "engine:soundfont:gm.program.40",
        "engine:soundfont:gm.drum.standard",
    }
    assert [item.voice for item in with_assets.substitutions] == ["v4"]
    assert with_assets.missing_packs == ()
    assert any(item.code == "instrument.unknown" for item in with_assets.diagnostics)
    assert not any(item.code == "instrument.fallback" for item in with_assets.diagnostics)

    # Presence without cleared permission metadata is diagnosed, not silently used.
    unverified = InstrumentEnvironment(
        fluid_executable=str(fluid),
        soundfont_path=str(soundfont),
    )
    pending = resolve_instruments(score, environment=unverified)
    pending_map = {item.voice: item for item in pending.resolutions}
    assert pending_map["v1"].source == "fallback"
    assert any(
        item.code == "instrument.permission-review-required"
        for item in pending.diagnostics
    )
    assert "sf2-gm-cleared" in pending.missing_packs

    # Explicitly blocked built-in patches are refused with a diagnostic.
    blocked = make_entry(
        id="test.blocked",
        version="1",
        name="Blocked",
        family="keys",
        engine="builtin",
        permissions=Permissions(engine="blocked-by-license"),
    )
    blocked_index = build_default_index((blocked,))
    blocked_score = _simple_score((_single_note_voice("b", "test.blocked"),))
    blocked_result = resolve_instruments(blocked_score, index=blocked_index)
    assert blocked_result.resolutions[0].source == "fallback"
    assert blocked_result.resolutions[0].instrument == "osc.piano"
    assert any(
        item.code == "instrument.permission-blocked" for item in blocked_result.diagnostics
    )
    coverage = gm_coverage(environment=cleared)
    assert coverage["soundfont_present"] is True
    assert coverage["audio_available"] is True
    assert coverage["adapter_available"]["fluidsynth"] is True
    assert coverage["missing_dependencies"] == []


def test_sfz_parsing_import_pack_scanning_and_permissions(tmp_path) -> None:
    patch_path, sample_path = _sfz_fixture(tmp_path)
    text = patch_path.read_text(encoding="utf8")
    parsed = parse_sfz(text, base_dir=tmp_path)
    assert parsed.sample_paths == ("samples/tone.wav",)
    assert len(parsed.regions) == 2
    first, second = parsed.regions
    assert first.lokey == 60 and first.hikey == 72
    assert first.seq_length == 2 and first.seq_position == 1
    assert first.sample == "samples/tone.wav"
    assert first.keyswitch is None
    assert second.keyswitch == 36
    assert parsed.global_opcodes["ampeg_attack"] == "0.01"
    assert "control" in parsed.selected_headers
    with pytest.raises(ValueError, match="Invalid SFZ header"):
        parse_sfz("<region> lokey=60")
    with pytest.raises(ValueError, match="Invalid SFZ opcode"):
        parse_sfz("<region>\nbroken line")
    with pytest.raises(ValueError, match="traverse"):
        parse_sfz("<region>\nsample=../escape.wav")
    with pytest.raises(ValueError, match="default_path"):
        parse_sfz("<control>\ndefault_path=../x\n<region>\nsample=a.wav")
    with pytest.raises(ValueError, match="requires base_dir"):
        parse_sfz("#include other.sfz")

    entry, diagnostics, samples = import_sfz_patch(
        patch_path,
        pack_id="test-pack",
        pack_version="1.2",
        family="strings",
        name="Local Strings",
        engine="sfz",
        instrument_id="test.sfz.strings",
        program=48,
    )
    assert entry is not None
    assert diagnostics == ()
    assert entry.id == "test.sfz.strings"
    assert entry.engine == "sfz"
    assert entry.version == "1.2"
    assert entry.family == "strings"
    assert entry.program == 48
    assert entry.range.low == 60 and entry.range.high == 72
    assert any(item.cc == 1 for item in entry.controller_map)
    assert [item.name for item in entry.articulations] == ["keyswitch-36", "sustain"]
    assert entry.controller_map == (
        ControllerMapping(name="cc1", cc=1, default=0.0, description="SFZ ccN mapping"),
    )
    assert entry.dependencies == (
        "pack:test-pack",
        "sfz-patch:patch.sfz",
        "sample:samples/tone.wav",
    )
    assert entry.articulations[0].substitute == "sustain"
    assert entry.articulations[1].controls["loop"] == 1.0
    assert entry.permissions.blocked_uses()
    assert len(samples) == 1
    assert samples[0].relative_path == "samples/tone.wav"
    assert samples[0].exists is True
    assert samples[0].checksum == hashlib.sha256(sample_path.read_bytes()).hexdigest()
    assert entry.asset_path == str(patch_path)
    assert entry.resource_budget.load_time_ms > 0
    assert entry.preview.kind == "sfz"
    assert len(entry.checksum) == 64

    # Missing samples remain explicit; the entry is still inspectable metadata.
    sample_path.unlink()
    broken_entry, broken_diags, broken_samples = import_sfz_patch(
        patch_path, pack_id="test-pack", instrument_id="test.sfz.strings"
    )
    assert broken_entry is not None
    assert broken_samples[0].exists is False
    assert broken_samples[0].checksum is None
    codes = {item.code for item in broken_diags}
    assert {"instrument.sfz-missing-samples", "instrument.sfz-dependencies"} <= codes
    # A malformed sample header is also diagnosed.
    sample_path.write_bytes(b"not a valid sample")
    bad_entry, bad_diags, _ = import_sfz_patch(patch_path, pack_id="test-pack")
    assert bad_entry is not None
    assert any(item.code == "instrument.sfz-invalid-sample-header" for item in bad_diags)
    _minimal_wav(sample_path)
    # Empty patch reports no playable regions but still produces safe metadata.
    empty = tmp_path / "empty.sfz"
    empty.write_text("<region>\nsample=samples/tone.wav\n", encoding="utf8")
    empty_entry, empty_diags, _ = import_sfz_patch(empty, pack_id="empty-pack")
    assert empty_entry is not None
    assert [item.name for item in empty_entry.articulations] == ["sustain"]
    assert not any(item.code == "instrument.sfz-empty" for item in empty_diags)
    empty.write_text("// empty\n", encoding="utf8")
    empty_entry2, empty_diags2, _ = import_sfz_patch(empty, pack_id="empty-pack")
    assert empty_entry2 is not None
    assert any(item.code == "instrument.sfz-empty" for item in empty_diags2)
    missing_entry, missing_diags, _ = import_sfz_patch(
        tmp_path / "absent.sfz", pack_id="missing-pack"
    )
    assert missing_entry is None
    assert missing_diags[0].code == "instrument.sfz-file-missing"

    # Local pack manifests are data only; paths cannot escape the pack root.
    packs_dir = tmp_path / "local-packs"
    packs_dir.mkdir()
    pack_dir = packs_dir / "strings"
    pack_dir.mkdir()
    pack_sfz, _ = _sfz_fixture(pack_dir)
    manifest = PackManifest(
        id="local-strings",
        name="Local Strings",
        version="1.0",
        kind="sfz",
        engine="sfizz",
        path="strings/patch.sfz",
        instrument_id="local.strings",
        family="strings",
        permissions=_cleared_permissions(),
        description="Generated test patch",
    )
    (packs_dir / "local-strings.json").write_text(
        manifest.model_dump_json(), encoding="utf8"
    )
    (packs_dir / "bad.json").write_text("{not json", encoding="utf8")
    (packs_dir / "escape.json").write_text(
        PackManifest(
            id="escape",
            version="1",
            kind="sfz",
            engine="sfz",
            path="../outside.sfz",
            permissions=_cleared_permissions(),
        ).model_dump_json(),
        encoding="utf8",
    )
    scanned = scan_local_packs(packs_dir)
    assert len(scanned.packs) == 1
    assert len(scanned.entries) == 1
    scanned_diag = {item.code for item in scanned.diagnostics}
    assert "instrument.pack-manifest-invalid" in scanned_diag
    assert "instrument.pack-path-escape" in scanned_diag
    scan_entry = scanned.entries[0]
    assert scan_entry.id == "local.strings"
    assert scan_entry.engine == "sfizz"
    assert scan_entry.asset_path == str(pack_sfz)
    assert any(pack.id == "local-strings" and pack.verified for pack in scanned.packs)
    assert scan_local_packs(tmp_path / "does-not-exist").diagnostics[0].code == (
        "instrument.pack-directory-missing"
    )
    # Unverified manifests keep blocked permissions metadata and warn.
    unverified_dir = tmp_path / "unverified"
    unverified_dir.mkdir()
    (unverified_dir / "patch.sfz").write_text("// empty\n", encoding="utf8")
    (unverified_dir / "pack.json").write_text(
        json.dumps(
            {
                "id": "unverified-pack",
                "version": "1",
                "kind": "sfz",
                "engine": "sfz",
                "path": "patch.sfz",
            }
        ),
        encoding="utf8",
    )
    unverified_scan = scan_local_packs(unverified_dir)
    assert any(
        item.code == "instrument.pack-permissions-unverified"
        for item in unverified_scan.diagnostics
    )
    assert unverified_scan.entries[0].permissions.blocked_uses()

    # Resolution of an SFZ instrument requires adapter, samples and permissions.
    sfizz_exe = _fake_executable(tmp_path, "fake-sfizz")
    sfz_env = InstrumentEnvironment(
        sfizz_executable=str(sfizz_exe),
        packs=scanned.packs,
        sfz_permissions=_cleared_permissions(),
    )
    index = build_default_index(scanned.entries)
    sfz_score = _simple_score((_single_note_voice("sfz", "local.strings"),))
    resolved = resolve_instruments(sfz_score, index=index, environment=sfz_env)
    assert resolved.resolutions[0].instrument == "local.strings"
    assert resolved.resolutions[0].source == "engine"
    assert "engine:sfizz:local.strings" in resolved.nondeterministic
    assert resolved.substitutions == ()
    missing_env = InstrumentEnvironment()
    fallback = resolve_instruments(sfz_score, index=index, environment=missing_env)
    assert fallback.resolutions[0].instrument == "osc.strings"
    assert fallback.resolutions[0].source == "fallback"
    assert "local-strings" in fallback.missing_packs
    assert any(item.code == "instrument.missing-pack" for item in fallback.diagnostics)
    unverified_index = build_default_index(unverified_scan.entries)
    unverified_score = _simple_score(
        (_single_note_voice("unverified", "unverified-pack.instrument"),)
    )
    blocked_env = InstrumentEnvironment(
        sfizz_executable=str(sfizz_exe), packs=unverified_scan.packs
    )
    blocked_result = resolve_instruments(
        unverified_score, index=unverified_index, environment=blocked_env
    )
    assert blocked_result.resolutions[0].source == "fallback"
    assert any(
        item.code == "instrument.permission-review-required"
        for item in blocked_result.diagnostics
    )




def test_soundfont_and_sfizz_adapter_protocols_never_fake_assets(tmp_path) -> None:
    soundfont = _minimal_soundfont(tmp_path / "tone.sf2")
    invalid_sf = tmp_path / "bad.sf2"
    invalid_sf.write_bytes(b"not a soundfont")
    assert validate_soundfont_file(soundfont) == (True, ())
    ok, codes = validate_soundfont_file(invalid_sf)
    assert ok is False and codes == ("soundfont-invalid-header",)
    missing_ok, missing_codes = validate_soundfont_file(tmp_path / "none.sf2")
    assert missing_ok is False and missing_codes == ("soundfont-file-missing",)
    sample = _minimal_wav(tmp_path / "tone.wav", b"\x01\x02\x03\x04")
    assert validate_sample_file(sample) == (True, ())
    bad_sample = tmp_path / "bad.wav"
    bad_sample.write_bytes(b"garbagegarbage")
    assert validate_sample_file(bad_sample) == (False, ("sample-invalid-header",))

    fluid_exe = _fake_executable(tmp_path, "fake-fluidsynth")
    adapter = FluidSynthAdapter(str(fluid_exe))
    status = adapter.probe(soundfont)
    assert status.adapter == "fluidsynth"
    assert status.available is True
    assert status.executable == str(fluid_exe)
    assert status.asset_path == str(soundfont)
    assert status.missing == ()
    invocation = adapter.plan(
        soundfont_path=soundfont,
        midi_path=tmp_path / "in.mid",
        output_path=tmp_path / "out.wav",
        sample_rate=48000,
        gain=0.5,
    )
    assert isinstance(invocation, AdapterInvocation)
    assert invocation.format == "openscissors.scoring.adapter_invocation/1"
    assert invocation.adapter == "fluidsynth"
    assert invocation.available is True
    assert invocation.command[0] == str(fluid_exe)
    assert "-ni" in invocation.command and "-F" in invocation.command
    assert str(tmp_path / "out.wav") in invocation.command
    assert invocation.sample_rate == 48000
    seen: list[AdapterInvocation] = []
    runner_adapter = FluidSynthAdapter(
        str(fluid_exe),
        runner=lambda inv: (seen.append(inv), b"RIFF-fake-wav")[1],
    )
    rendered = runner_adapter.render(b"MThd-test", soundfont_path=soundfont)
    assert rendered == b"RIFF-fake-wav"
    assert len(seen) == 1
    assert seen[0].available is True
    assert seen[0].midi_bytes == len(b"MThd-test")
    assert seen[0].output_path and seen[0].midi_path

    absent = FluidSynthAdapter(str(tmp_path / "no-such-binary"))
    missing_status = absent.probe(None)
    assert missing_status.available is False
    assert "fluidsynth-executable" in missing_status.missing
    assert "soundfont-file" in missing_status.missing
    assert {item.code for item in missing_status.diagnostics} == {
        "instrument.adapter-missing",
        "instrument.soundfont-missing",
    }
    with pytest.raises(MissingAssetError):
        absent.render(b"MThd", soundfont_path=soundfont)
    bad_asset_status = FluidSynthAdapter(str(fluid_exe)).probe(invalid_sf)
    assert bad_asset_status.available is False
    assert "soundfont-invalid-header" in bad_asset_status.missing

    patch_path, sample_path = _sfz_fixture(tmp_path)
    sfizz_exe = _fake_executable(tmp_path, "fake-sfizz")
    sfizz = SfizzAdapter(str(sfizz_exe))
    sfizz_status = sfizz.probe(patch_path)
    assert sfizz_status.adapter == "sfizz"
    assert sfizz_status.available is True
    assert sfizz_status.executable == str(sfizz_exe)
    sfizz_invocation = sfizz.plan(
        sfz_path=patch_path,
        midi_path=tmp_path / "in.mid",
        output_path=tmp_path / "out.wav",
        sample_rate=44100,
        gain=-0.25,
    )
    assert sfizz_invocation.adapter == "sfizz"
    assert sfizz_invocation.available is True
    assert "--sfz" in sfizz_invocation.command
    assert str(patch_path) in sfizz_invocation.command
    assert str(tmp_path / "out.wav") in sfizz_invocation.command
    sfizz_seen: list[AdapterInvocation] = []
    runner_sfizz = SfizzAdapter(
        str(sfizz_exe),
        runner=lambda inv: (sfizz_seen.append(inv), b"RIFF-sfizz")[1],
    )
    sfizz_audio = runner_sfizz.render(b"MThd-test", sfz_path=patch_path)
    assert sfizz_audio == b"RIFF-sfizz"
    assert len(sfizz_seen) == 1
    assert sfizz_seen[0].adapter == "sfizz"
    no_patch = sfizz.probe(None)
    assert no_patch.available is False
    assert "sfz-patch" in no_patch.missing
    missing_sample = sfizz.probe(tmp_path / "missing.sfz")
    assert missing_sample.available is False
    sample_path.unlink()
    missing_sample_status = sfizz.probe(patch_path)
    assert missing_sample_status.available is False
    assert "sample:samples/tone.wav" in missing_sample_status.missing
    with pytest.raises(MissingAssetError):
        sfizz.render(b"MThd", sfz_path=patch_path)
    with pytest.raises(AdapterUnavailableError):
        sfizz.render(b"MThd", sfz_path=tmp_path / "absent.sfz")
    no_exe = SfizzAdapter(str(tmp_path / "unknown-sfizz"))
    no_exe_status = no_exe.probe(patch_path)
    assert no_exe_status.available is False
    assert "sfizz-executable" in no_exe_status.missing


def test_instruction_mapping_and_audition_fallbacks() -> None:
    index = build_default_index()
    piano = index.entry("osc.piano")
    spiccato = map_instruction(piano, "spiccato")
    assert spiccato["available"] is False
    assert spiccato["resolved_articulation"] == "staccato"
    assert spiccato["substituted"] is True
    assert spiccato["substitute_for"] == "spiccato"
    assert spiccato["controls"]["duration_scale"] == 0.28
    assert spiccato["controls"]["velocity_scale"] == 1.12
    assert spiccato["controls"]["accent"] == 0.25
    assert "audition substitute staccato" in str(spiccato["message"])
    sustain = map_instruction(piano, "sustain")
    assert sustain["available"] is True
    assert sustain["resolved_articulation"] == "sustain"
    assert sustain["substituted"] is False
    assert sustain["substitute_for"] is None
    expression = map_instruction(piano, "expression")
    assert expression["available"] is True
    assert expression["resolved_articulation"] == "sustain"
    assert expression["controls"]["controller"] == 11.0
    unknown = map_instruction(piano, "made-up-instruction")
    assert unknown["available"] is False
    assert unknown["resolved_articulation"] == "sustain"
    assert unknown["substituted"] is True
    assert unknown["substitute_for"] == "made-up-instruction"
    mapped = instruction_map(piano)
    assert len(mapped) >= 10
    assert all("instruction" in item and "resolved_articulation" in item for item in mapped)
    unavailable = unavailable_articulations(piano)
    assert "spiccato" in unavailable and "sustain" not in unavailable
    requested = articulation_plan(piano, ("staccato", "spiccato"))
    assert len(requested) == 2
    assert requested[0]["available"] is True
    assert requested[1]["resolved_articulation"] == "staccato"
    assert len(articulation_plan(piano, ())) == 1
    gm = index.entry("gm.program.0")
    assert "spiccato" in unavailable_articulations(gm)

    builtin_audition = audition_plan("osc.piano", articulation="spiccato")
    assert builtin_audition.playable is True
    assert builtin_audition.engine == "builtin"
    assert builtin_audition.substitute_instrument is None
    assert len(builtin_audition.instructions) == 1
    assert builtin_audition.instructions[0]["instruction"] == "spiccato"
    assert builtin_audition.instructions[0]["available"] is False
    assert builtin_audition.substitutions == (
        {
            "requested": "spiccato",
            "substitute": "staccato",
            "source": "articulation-substitute",
            "available": False,
            "note": builtin_audition.instructions[0]["message"],
        },
    )
    assert builtin_audition.diagnostics == ()
    assert builtin_audition.permissions.blocked_uses() == ()
    fallback_audition = audition_plan("gm.program.0")
    assert fallback_audition.playable is True
    assert fallback_audition.engine == "soundfont"
    assert fallback_audition.substitute_instrument == "osc.piano"
    assert fallback_audition.substitutions[0]["requested"] == "gm.program.0"
    assert fallback_audition.substitutions[0]["substitute"] == "osc.piano"
    assert fallback_audition.substitutions[0]["source"] == "builtin-fallback"
    assert fallback_audition.substitutions[0]["available"] is True
    fallback_codes = {item.code for item in fallback_audition.diagnostics}
    assert {
        "instrument.adapter-missing",
        "instrument.soundfont-missing",
        "instrument.missing-pack",
        "instrument.audition-fallback",
    } <= fallback_codes
    assert any(
        item.get("instruction") == "sustain" and item.get("available") is True
        for item in fallback_audition.instructions
    )
    unknown_audition = audition_plan("missing.instrument")
    assert unknown_audition.substitute_instrument == "osc.piano"
    assert unknown_audition.diagnostics[0].code == "instrument.unknown"
    assert unknown_audition.substitutions[0]["source"] == "builtin-fallback"
    assert unknown_audition.substitutions[0]["available"] is True

    audio, metadata = audition_audio(
        "osc.piano", articulation="spiccato", sample_rate=8000, seed=5
    )
    assert audio.ndim == 2 and audio.shape[1] == 2
    assert np.isfinite(audio).all()
    assert float(np.max(np.abs(audio))) > 0
    assert metadata["requested_instrument"] == "osc.piano"
    assert metadata["instrument"] == "osc.piano"
    assert metadata["fallback_instrument"] is None
    assert metadata["requested_instruction"] == "spiccato"
    assert metadata["substituted_from"] == "spiccato"
    assert metadata["resolved_articulation"] == "staccato"
    assert metadata["articulation_substituted"] is True
    assert metadata["original_synthesis"] is True
    assert metadata["sample_rate"] == 8000
    assert metadata["stats"]["notes_rendered"] >= 1
    audio2, metadata2 = audition_audio(
        "osc.piano", articulation="spiccato", sample_rate=8000, seed=5
    )
    assert np.array_equal(audio, audio2)
    assert metadata == metadata2
    fallback_audio, fallback_meta = audition_audio(
        "gm.program.0", sample_rate=8000, seed=5
    )
    assert np.isfinite(fallback_audio).all()
    assert float(np.max(np.abs(fallback_audio))) > 0
    assert fallback_meta["requested_instrument"] == "gm.program.0"
    assert fallback_meta["instrument"] == "osc.piano"
    assert fallback_meta["fallback_instrument"] == "osc.piano"
    assert fallback_meta["original_synthesis"] is True
    assert fallback_meta["substitutions"][0]["requested"] == "gm.program.0"
    assert fallback_meta["diagnostics"]
    _, unknown_meta = audition_audio("nonexistent.patch", sample_rate=8000)
    assert unknown_meta["instrument"] == "osc.piano"
    assert unknown_meta["fallback_instrument"] == "osc.piano"


def test_original_synth_patches_percussion_and_click() -> None:
    assert synth.DEFAULT_SAMPLE_RATE == 48000
    piano_patch = patch_for("osc.piano")
    violin_patch = patch_for("osc.violin")
    assert piano_patch.name != violin_patch.name
    assert patch_for("gm.program.0").name
    assert patch_for("gm.program.40").name
    assert patch_for("company.piano").name == "piano"
    assert patch_for(family="Strings").name
    piano = synthesize_note(
        60, 0.05, instrument_id="osc.piano", sample_rate=8000, velocity=90
    )
    assert piano.ndim == 2 and piano.shape[1] == 2
    assert np.isfinite(piano).all()
    assert piano.shape[0] > int(0.05 * 8000)
    assert float(np.max(np.abs(piano))) > 0
    piano_again = synthesize_note(
        60, 0.05, instrument_id="osc.piano", sample_rate=8000, velocity=90
    )
    assert np.array_equal(piano, piano_again)
    violin = synthesize_note(
        60, 0.05, instrument_id="osc.violin", sample_rate=8000, velocity=90
    )
    assert not np.array_equal(piano[: len(violin)], violin[: len(piano)]) or not np.allclose(
        piano[: min(len(piano), len(violin))], violin[: min(len(piano), len(violin))]
    )
    quiet = synthesize_note(
        60, 0.05, instrument_id="osc.piano", sample_rate=8000, velocity=30
    )
    assert float(np.max(np.abs(piano))) > float(np.max(np.abs(quiet)))
    phrase = synthesize_note(
        60,
        0.05,
        instrument_id="osc.violin",
        sample_rate=8000,
        articulation="staccato",
        vibrato_cents=20.0,
        vibrato_rate_hz=6.0,
    )
    assert np.isfinite(phrase).all() and float(np.max(np.abs(phrase))) > 0
    with pytest.raises(ValueError):
        synthesize_note(60, 0)
    assert render_percussion_hit(36, sample_rate=8000).shape[1] == 2
    kick = render_percussion_hit(36, sample_rate=8000, seed=2)
    hat = render_percussion_hit(42, sample_rate=8000, seed=2)
    assert np.isfinite(kick).all() and np.isfinite(hat).all()
    assert float(np.max(np.abs(kick))) > 0
    assert float(np.max(np.abs(hat))) > 0
    assert not (kick.shape == hat.shape and np.array_equal(kick, hat))
    kit_hit = render_percussion_hit(38, kit="brush", sample_rate=8000)
    assert np.isfinite(kit_hit).all() and float(np.max(np.abs(kit_hit))) > 0
    normal_click = render_click(sample_rate=8000)
    accent_click = render_click(accent=True, sample_rate=8000)
    assert normal_click.shape[1] == 2
    assert np.isfinite(normal_click).all() and np.isfinite(accent_click).all()
    assert float(np.max(np.abs(accent_click))) > float(np.max(np.abs(normal_click)))
    assert not np.array_equal(normal_click[: len(accent_click)], accent_click[: len(normal_click)])
    assert tuning_offset_cents(None, 69) == 0.0
    assert tuning_offset_cents(Tuning(id="tuning-a", a4_hz=440.0), 69) == 0.0
    assert tuning_offset_cents(Tuning(id="tuning-b", a4_hz=432.0), 69) < -30
    assert tuning_offset_cents(Tuning(id="tuning-c", temperament="just"), 64) != 0.0
    assert tuning_offset_cents(
        Tuning(id="tuning-d", temperament="custom", cents_offsets=(0.0,) * 4 + (7.0,) * 8), 64
    ) == 7.0
    # Resolution kinds route notes to pitched, drum or percussion synthesizers.
    def resolution(instrument: str, program: int | None = None, kit: str | None = None):
        return InstrumentResolution(
            voice="v",
            instrument=instrument,
            version="1",
            checksum="0" * 64,
            engine="builtin",
            program=program,
            drum_kit=kit,
        )

    assert instrument_kind(resolution("osc.piano")) == "pitched"
    assert instrument_kind(resolution("osc.drums")) == "drums"
    assert instrument_kind(resolution("gm.drum.standard", kit="standard")) == "drums"
    assert instrument_kind(resolution("osc.percussion")) == "percussion"
    assert instrument_kind(resolution("gm.program.112", program=112)) == "pitched_percussion"


def _piano_resolution() -> InstrumentResolution:
    return InstrumentResolution(
        voice="piano",
        instrument="osc.piano",
        version="1.0",
        checksum="0" * 64,
        engine="builtin",
        family="keys",
    )


def _drum_resolution() -> InstrumentResolution:
    return InstrumentResolution(
        voice="drums",
        instrument="osc.drums",
        version="1.0",
        checksum="0" * 64,
        engine="builtin",
        family="Drums",
        drum_kit="standard",
    )


def _on_off(
    *,
    voice: str = "piano",
    note_id: str = "n1",
    midi: int = 60,
    on: int = 0,
    off: int = 800,
    velocity: int = 90,
    articulation: str | None = None,
    vibrato: float | None = None,
) -> list[RenderEvent]:
    return [
        RenderEvent(
            id=f"{note_id}-on",
            kind="note_on",
            voice=voice,
            at_sample=on,
            note_id=note_id,
            midi=midi,
            velocity=velocity,
            articulation=articulation,
            vibrato_cents=vibrato,
            vibrato_rate_hz=6.0 if vibrato is not None else None,
        ),
        RenderEvent(
            id=f"{note_id}-off",
            kind="note_off",
            voice=voice,
            at_sample=off,
            note_id=note_id,
            midi=midi,
        ),
    ]


def test_event_synthesizer_expression_pedal_polyphony_and_seek() -> None:
    resolutions = {"piano": _piano_resolution()}
    size = 3200
    audio, stats = synthesize_events(
        _on_off(off=1600),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=size,
    )
    assert audio.shape == (size, 2)
    assert np.isfinite(audio).all()
    assert float(np.max(np.abs(audio))) > 0
    assert stats["frames"] == size
    assert stats["sample_rate"] == 8000
    assert stats["voices_rendered"] == ["piano"]
    assert stats["notes_rendered"] == 1
    assert stats["max_polyphony"] == 1
    assert stats["deterministic"] is True
    assert stats["unmatched_note_offs"] == 0
    same, _ = synthesize_events(
        _on_off(off=1600),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=size,
    )
    assert np.array_equal(audio, same)
    # Held notes from before the window start are rendered during a seek/preroll.
    seek_window, seek_stats = synthesize_events(
        _on_off(off=1600),
        resolutions,
        sample_rate=8000,
        start_sample=400,
        end_sample=1200,
    )
    assert seek_window.shape == (800, 2)
    assert float(np.max(np.abs(seek_window))) > 0
    assert seek_stats["notes_rendered"] == 1

    # Expression and volume controllers scale the audible output.
    loud, _ = synthesize_events(
        [
            *_on_off(off=1600),
            RenderEvent(
                id="cc11",
                kind="control",
                voice="piano",
                at_sample=0,
                controller=11,
                value=127,
            ),
        ],
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=size,
    )
    soft, _ = synthesize_events(
        [
            *_on_off(off=1600),
            RenderEvent(
                id="cc11",
                kind="control",
                voice="piano",
                at_sample=0,
                controller=11,
                value=25,
            ),
        ],
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=size,
    )
    assert float(np.max(np.abs(soft))) < float(np.max(np.abs(loud))) * 0.6

    # Sustained pedal holds a note past its note-off until pedal release.
    no_pedal, _ = synthesize_events(
        _on_off(off=400),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=4000,
    )
    pedal_events = [
        *_on_off(off=400),
        RenderEvent(
            id="ped-down", kind="pedal", voice="piano", at_sample=0, value=127
        ),
        RenderEvent(
            id="ped-up", kind="pedal", voice="piano", at_sample=2400, value=0
        ),
    ]
    with_pedal, pedal_stats = synthesize_events(
        pedal_events,
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=4000,
    )
    window = slice(1500, 2000)
    pedal_energy = float(np.sqrt(np.mean(with_pedal[window] ** 2)))
    dry_energy = float(np.sqrt(np.mean(no_pedal[window] ** 2)))
    assert pedal_energy > max(dry_energy * 5, 1e-4)
    assert pedal_stats["notes_rendered"] == 1

    # Bend, vibrato and per-note tuning alter pitch shape deterministically.
    base, _ = synthesize_events(
        _on_off(off=1200),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    bent, _ = synthesize_events(
        [
            *_on_off(off=1200),
            RenderEvent(
                id="bend",
                kind="bend",
                voice="piano",
                at_sample=0,
                value=12.0,
            ),
        ],
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    assert not np.allclose(base[: len(bent)], bent[: len(base)])
    vibrato, _ = synthesize_events(
        _on_off(off=1200, vibrato=35.0),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    assert not np.allclose(base[: len(vibrato)], vibrato[: len(base)])
    tuned_event = _on_off(off=1200)
    tuned_event[0] = tuned_event[0].model_copy(update={"tuning_cents": 25.0})
    tuned, _ = synthesize_events(
        tuned_event,
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    assert not np.allclose(base[: len(tuned)], tuned[: len(base)])
    staccato, _ = synthesize_events(
        _on_off(off=1200, articulation="staccato"),
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    assert not np.allclose(base[: len(staccato)], staccato[: len(base)])

    # Polyphony accounting and voice stealing.
    two_notes = [
        *_on_off(note_id="a", midi=60, off=1200),
        *_on_off(note_id="b", midi=67, off=1200),
    ]
    stacked, stack_stats = synthesize_events(
        two_notes,
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
    )
    assert float(np.max(np.abs(stacked))) > 0
    assert stack_stats["max_polyphony"] == 2
    stolen, steal_stats = synthesize_events(
        two_notes,
        resolutions,
        sample_rate=8000,
        start_sample=0,
        end_sample=2000,
        max_polyphony=1,
    )
    assert steal_stats["max_polyphony"] == 1
    assert steal_stats["voice_steals"] >= 1
    assert np.isfinite(stolen).all()
    # Drum resolution routes to the original percussion engine.
    drum_audio, drum_stats = synthesize_events(
        _on_off(voice="drums", note_id="d1", midi=36, off=400),
        {"drums": _drum_resolution()},
        sample_rate=8000,
        start_sample=0,
        end_sample=1600,
    )
    assert float(np.max(np.abs(drum_audio))) > 0
    assert drum_stats["percussion_rendered"] >= 1
    assert drum_stats["notes_rendered"] == 1
