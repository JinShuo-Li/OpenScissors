# Scoring-to-Picture, Composition and Instrument Ecosystem

This document describes the production package in `src/openscissors/scoring/`.
It is an original, deterministic score, performance, synthesis, mixing and
delivery engine that compiles into the existing OpenScissors audio pipeline.
No third-party samples, SoundFonts, SFZ libraries, binaries or downloaded code
are bundled with the repository.

## Sound palette

Start with a fresh output directory for every cue. Each preset generates ordinary
score and performance records, a 48 kHz stereo WAV, a MIDI file and a MIDI loss
report. The six original 4/4 sketches use factory voices. A seed varies the
performance without replacing the written pitches. The same voice IDs, onset
positions and velocities can be edited afterwards. To change the writing, edit
the score or MIDI and save the revision separately.

```sh
openscissors scoring palette
openscissors skills show score-documentary
openscissors scoring style documentary --bars 8 --bpm 75 --seed 17 --out lake
openscissors scoring sfx whoosh --seconds 0.6 --seed 7 --out pass.wav
```

At 75 BPM, eight bars take 25.6 seconds. The styles accept 1–32 bars and
48–180 BPM. Read the corresponding `score-<style>` Skill for spotting,
revoicing, alternate endings and space for dialogue.

| Style | BPM | Arrangement |
| --- | ---: | --- |
| documentary | 76 | Piano calls and intermittent harp replies |
| cinematic | 96 | Low strings, accelerating pulses, horn and drums |
| lofi | 82 | Offbeat electric piano, bass, soft backbeat and delayed hats |
| ambient | 60 | Staggered sustained pads with isolated harp notes |
| chamber | 108 | Violin and viola trade a figure over cello |
| electronic | 124 | Syncopated lead, offbeat bass and four-beat kick |

The `sound-design` Skill covers whoosh, impact, riser, click, chime, room, rain
and wind. These synthesized stereo effects accept a seed and 0.02–30 seconds.
Use different seeds across edits and crossfade longer beds. No field recordings
are bundled. Inspect the result in context before choosing a level.

### Dialogue and voice-over

Start with local takes recorded by a performer or exported from an authorized
speech tool. No microphone, online service, voice cloning or text-to-speech
engine is invoked. Store this example as `lines.json` beside the two recordings.

```json
{"lines": [
  {"speaker": "Host", "start": 0.3, "end": 2.7, "text": "Where does the path end?", "file": "host.wav"},
  {"speaker": "Guest", "start": 3, "end": 5.5, "text": "Just beyond the bridge.", "file": "guest.wav"}
]}
```

```sh
openscissors skills show voice-direction
openscissors scoring dub lines.json --out dialogue
openscissors scoring voice dialogue/dub.wav --profile narration --out voice.wav
```

- Use mono or stereo uncompressed PCM WAV takes at 8–48 kHz. Paths must stay
  under the sheet folder. The assembler resamples to 48 kHz, adds overlaps and
  shares peak attenuation across the mix and numbered speaker stems.
- `end` is an editorial target. An overrun keeps its tail and appears in the
  one-based `rerecord_lines` list in `report.json`. The SRT follows actual
  take lengths including recorded silence. It does not align individual words.
- Voice processing requires FFmpeg. Choose narration (−17 LUFS), lecture
  (−16) or intimate (−20). The chain applies a high-pass filter, presence EQ,
  de-essing, compression and two-pass normalization. Inspect measured levels
  and warnings. The 24-bit WAV preserves pauses. Offset the reported activity
  intervals by timeline placement before suggesting ducking. Background noise
  can trigger activity. Keep dry takes available.
- By default the commands refuse existing outputs. Only single-file SFX and
  voice exports accept `--overwrite`.

### Agent integration

The Python entry points are `scoring.styles.style_score`, `scoring.foley.synth_effect`,
`scoring.voiceover.process_voice` and `scoring.dubbing.assemble_dub` under
`openscissors`. In MCP, inspect `discover().scoring.palette` and send
`{"style":"chamber","style_bars":4,"bpm":108,"seed":2}` as options to
`query` or `render` with kind `score`. Use `style_bars` for cue length because
`bars` already selects edit-view ranges. Send `{"effect":"rain","seconds":4}`
to `render` with kind `sfx` and a project-local WAV output. Poll `jobs`.
Use CLI or Python for cue bundles, dialogue assembly and voice processing.

## Design principles

- **Strict records.** Scores, performances, render plans, mix sessions,
  instrument metadata and loss reports are frozen pydantic `Record` models that
  reject unknown fields, invalid states and non-finite numbers. Documents
  round-trip through JSON deterministically.
- **One clock.** Musical positions are exact rational quarter notes. Constant
  tempo sections and linear tempo ramps integrate exactly with rational
  arithmetic. Frames and samples are derived only at output boundaries with
  absolute half-even rounding. Picture frames and audio samples never define a
  separate parallel timeline.
- **Editable provenance.** Generated performances, composition candidates and
  orchestration assignments remain ordinary score records. Manual overrides,
  hand-played phrases, rests and intentionally marked dissonances survive
  selective regeneration. Materializing a candidate returns a normal editable
  score.
- **Shared engine.** The Python SDK, JSON CLI commands and the render plan all
  use the same `Score`, `Performance`, `RenderPlan` and `MixSession` records.
  A saved plan opens without rerunning generation or analysis.
- **Media stays external.** Audio is content-addressed (SHA-256) when frozen.
  Instrument packs are referenced by path and permission metadata, never
  copied into the repository. Invalid or unverified packs are diagnosed.
- **Explicit honesty.** Unavailable SoundFont, SFZ, FluidSynth or sfizz
  dependencies produce structured diagnostics and deterministic built-in
  substitutions. No coverage is claimed for absent binaries or media.

## Architecture

| Module | Responsibility |
| --- | --- |
| `models.py` | Strict records for score, performance, notation, instrument resolution, render plan, mix session, frozen references, substitutions, diagnostics and delivery reports. |
| `clock.py` | `MeterMap`, `TempoMap`, `MusicalClock`; exact rational position/seconds integration, ramps, pickup bars, meter changes, NTSC frame rates, frame/sample conversion and half-even boundary rounding. |
| `beats.py` | Authored beat grid and beat-location queries used for snapping and spotting hints. |
| `reflow.py` | Picture/music/link locks, conflict analysis, previews, unresolved handling, tempo/pickup reflow and preservation of manual curves, dynamics and microphone timing. |
| `session.py` | Shared workstation document: selections across score, piano-roll, drum, mixer, performance and picture views; transport; loop; undo/redo; note/rest/chord/tempo/meter/pickup/tuplet edits; concert/written pitch; deterministic selective performance regeneration. |
| `performance.py` | Seeded performance generation, humanization, swing, groove templates, quantize, dynamics and expression mapping. |
| `compose.py` | Picture-hit spotting, motif capture/development, reharmonization, chord voicing, counterlines, orchestration, ending fitting and advisory range/voice-leading/breath/bowing/density hints. |
| `synth.py` | Original deterministic synthesis: pitched instrument patches, percussion recipes, click track, tuning, vibrato, bend, expression, pedal and voice allocation. |
| `instruments.py` | Built-in instrument catalog, GM 128-program/8-kit metadata, SoundFont/FluidSynth protocol, SFZ parser/importer, sfizz protocol, pack scanning with path safety, permission metadata, instruction mapping, substitution and audition; `instrument_availability` and `external_asset_path` expose explicit environmental requirements. |
| `sf2.py` | Deterministic writer for an original, self-authored SoundFont 2.1 fixture (additive-waveform sample data, four default presets) used to exercise real FluidSynth without third-party assets. |
| `external_render.py` | Subprocess execution for installed FluidSynth and sfizz adapters, timing/load measurements, bounded failure diagnostics and fallback reporting. |
| `audition_inventory.py` | Typed audition classifier and measurement: playable factory patches, installed acoustic libraries, missing programs and declared substitutes with bank hash, license, engine/load time, memory, voice estimates and fallback differences. |
| `edit_to_picture.py` | Synchronized edit view (piano roll, meter/tempo lanes, notation, velocity/articulation/sustain/expression controls), linked score/performance/stem records, hand-played phrase preservation, picture-hit refit and lock-conflict choices/resolutions. |
| `listen.py` | Deterministic listening-comparison scenarios, objective labelled proxy metrics, blind-preference ballot records, aligned stem/interchange/loss-report/playable-freeze delivery and bank-free freeze reopen. |
| `midi.py` | Standard MIDI File import/export with source ticks, format 0/1, expression/controller transfer and structured loss reports. |
| `musicxml.py` | MusicXML import/export for pitched and percussion parts, pickup, meter, tuplets, chords, repeats, transposition, dynamics, directions and loss reporting. |
| `mixer.py` | Deterministic mixer graph: tracks, subgroups, returns, sends, pan, solo/mute, external inputs, inserts (gain, EQ, compressor, limiter, delay, reverb), sidechain ducking, meters and plug-in delay compensation. |
| `render.py` | Render-plan construction, event timing/articulation resolution, sample-accurate synthesis and mixing, preroll/held-note/pedal/reverb-tail seek state, frozen master/track fallbacks, stereo master and aligned dry/wet stems, delivery and session manifests. |
| `audio_io.py` | Deterministic PCM24 WAV encoding, FFmpeg-backed decoding and FLAC encoding/decoding, checksums and file writing. |
| `audio_worker.py` | Bounded-block data-level live audio worker protocol with seek state, held notes, pedal, lookahead/prebuffer metadata, deterministic labels, latency and performance metrics. |
| `one_clock.py` | Executable acceptance evidence for all one-clock requirements and audio seek cases. |
| `exercises.py` | Focused original examples: dry piano, string phrase, drum pattern, click and loop bars. |
| `cli.py` | `add_commands(commands)` registration and `execute(store, args)` JSON command dispatch. |

## Representations

### Score

`Score` contains a key, meter map, tempo map, rational length, sections,
motifs, chords, voices, dynamics and repeat markers. Notes are ordinary records
with stable IDs, rational onset/duration, pitch or rest flag, velocity,
articulations, and optional manual/intentional-dissonance flags. Half-open
spans are measured in rational quarter notes; MIDI ticks and MusicXML divisions
are preserved as source metadata.

### Performance

`Performance` is linked to a score by ID and holds `NotePerformance` records,
controller changes, pedal events, bends, tunings and hand-played phrase ranges.
Manual timing, duration, velocity and vibrato flags are explicit. Commands
such as regenerate, humanize, swing, groove and quantize operate selectively by
bar/voice and preserve manual or hand-played material.

### Render plan

`RenderPlan` fixes the score/performance digests, sequence, FPS, sample rate,
expanded length, cue-length samples, rendered window, preroll, seek state,
instrument resolutions, ordered sample-timed events, mix session, stems, bus
timing, compensations, diagnostics, substitutions, frozen references and worker
plan. Events are sorted by `(at_sample, kind_priority)` and receive stable IDs
`ev-000001`, `ev-000002`, and so on.

### Interchange and loss reports

MIDI and MusicXML exports return byte payloads plus a `LossReport` listing
source format, preserved source timing metadata, transferred features and any
unsupported features with reasons. Imports skip irrelevant MIDI meta events
while reporting them, and MusicXML imports validate structure and report
unsupported notation rather than silently dropping information.

## One-clock timing contract

`MusicalClock` is built from the score's `MeterMap` and `TempoMap` plus picture
FPS and audio sample rate. The same clock answers:

- musical position to seconds, frame and sample;
- seconds/frame/sample back to musical position;
- bar boundaries including pickup bars and meter changes;
- repeat-expanded musical length and authored beat locations.

Tempo maps support constant sections and linear ramp sections. Integration and
inverted lookup are exact for rational inputs (with bounded numerical inversion
only when seeking through ramps). Frame and sample conversion uses
`round(value)` with absolute half-even behavior, matching Python's rational
rounding semantics.

### Acceptance evidence

`one_clock_evidence()` and `openscissors scoring one-clock [--audio]` produce
the executable acceptance evidence:

- Original cue: 16 bars of 4/4 at 120 BPM, 32 seconds total, ending at
  position 64 quarters, frame 960, sample 1,536,000 at 30 FPS / 48 kHz.
- Bar 9 downbeat: position 32, frame 480, sample 768,000, time 16 seconds.
- Cut moved by +12 frames: new hit frame 492, time 16.4 seconds, sample
  787,200; ending remains frame 960 / sample 1,536,000.
- Tempo-change candidate: first half 16.4 s at 4800/41 BPM, second half 15.6 s
  at 1600/13 BPM; absolute-time-anchored objects remain aligned while
  dynamics, manual animation curves and microphone timing are preserved.
- Pickup rewrite candidate preserves bar-relative positions and exposes strict
  versus unresolved application results; conflicting picture/musical anchors are
  reported with previews and resolutions before any application.
- 7/8 meter, dotted pickup, repeat expansion and 30000/1001 NTSC timing are
  verified on the same rational clock with exact expanded frame/sample values.
- `sustained_pedal_case()` seeks across a moved cut with a note released before
  the cut; seek state reports the note as held by pedal, and rendered audio is
  nonzero across the window.
- `reverb_tail_case()` seeks into a 96,000-sample reverb tail decoupled from
  active held notes; preroll includes the tail history and output remains
  nonzero.

Run the focused clock and evidence tests with:

```bash
.venv/bin/python -m pytest -q tests/test_scoring_models_clock.py tests/test_scoring_render_mix_worker.py
.venv/bin/python -m pytest -q tests/test_scoring_cli.py -k one_clock
```

## Instruments, synthesis and adapters

The default index exposes 161 entries: 25 built-in original instruments, 128
GM program slots and 8 GM drum-kit slots. GM entries carry semantic metadata
only. Metadata includes family, program/kit number, engine, ranges, preview
description, articulation mapping and separate permissions for engine, sample,
preset, demo and rendered output.

### Original synthesis

Built-in patches (`osc.piano`, `osc.strings`, `osc.guitar`, `osc.bass`,
`osc.flute`, `osc.horn`, `osc.choir`, `osc.synth-pad`, `osc.percussion`,
`osc.drums` and related recipes) are generated programmatically with seeded
noise and envelopes. Percussion recipes map GM drum notes to kick, snare,
hats, toms, cymbals, claps and other synthesized hits. Click synthesis is
deterministic and sample-accurate. Synthesis honors expression controllers
(CC7/CC11/CC1), pedal sustain, pitch bend, vibrato, tuning, articulation
envelopes, bounded polyphony and voice stealing, and held-note state across
seek windows.

### SoundFont and SFZ protocols

- SoundFont plans resolve a cleared `.sf2` path and a FluidSynth executable,
  validate headers and permissions, and expose an adapter with a replaceable
  subprocess runner. Diagnostics cover missing executable, missing SoundFont,
  uncleared permissions, invalid headers and render failures.
- SFZ support parses `<control>`, `<global>`, `<master>`, `<group>` and
  `<region>` headers, inherits group/global opcodes, resolves `default_path`,
  tracks key/velocity ranges, sample references, controllers, keyswitches and
  articulation names, and validates referenced sample files. Pack scanning
  accepts only verified manifests under a packs root, rejects path traversal,
  checks checksums and emits diagnostics for invalid entries.
- sfizz follows the same adapter protocol with a replaceable runner.

When an engine is unavailable, resolution and audition fall back to a built-in
instrument with explicit diagnostics and substitution records. They never
pretend that a missing pack was rendered.

```bash
# Inspect GM metadata and missing dependencies
openscissors scoring instruments --coverage

# Audition a built-in substitute without external assets
openscissors scoring audition osc.piano --articulation staccato --write piano.wav

# With user-provided, redistribution-cleared assets (paths supplied by caller)
openscissors scoring instruments --soundfont /path/to/cleared.sf2 \
  --soundfont-cleared --fluidsynth /path/to/fluidsynth
```

Permissions are supplied by the caller and validated separately from file
presence; a file being readable is not treated as proof of redistribution
rights.

## R6 workflows: audition, edit to picture, listening and delivery

### Audition and classification

`audition_inventory.classify_auditions()` returns a strict `AuditionInventory`
whose four buckets never overlap:

- **factory** — deterministic original patches (`osc.piano`, `osc.harp`,
  `osc.violin`, `osc.strings`, etc.) that play without external assets;
- **installed** — entries backed by a discovered executable and a valid,
  permission-cleared SoundFont or SFZ pack;
- **missing** — requested GM/SFZ entries that cannot be played in the current
  environment, with explicit `missing_dependencies`;
- **substitutes** — declared fallbacks for missing requests, carrying
  `fallback_differences`, source and permission metadata.

`AuditionCandidate` records the requested entry, patch metadata, engine,
bank/path, SHA-256 bank hash, bank byte size, license/permission fields,
adapter, load time, estimated memory and voice count when measured, and
fallback differences. `classify_auditions(..., measure=True)`,
`measure_installed()`, `render_audition()` and `measure_audition()` run the
real adapter path when an `InstrumentEnvironment` supplies an executable and
cleared bank; otherwise they report structured missing dependencies. The
caller-supplied environment is never guessed from an unchecked path, and
`soundfont_permissions`/`sfz_permissions` must be explicitly cleared.

Baseline without external assets: **4 factory**, **0 installed**, **4 missing**
(`gm.program.0/40/46/48`) and **4 declared substitutes** (built-in fallback).
Supplying the original SoundFont path without an adapter reports the same
missing programs with `missing_dependencies` containing
`fluidsynth-executable`.

#### Original SoundFont fixture and real FluidSynth evidence

`sf2.py` writes an original, deterministic SoundFont 2.1 file from additive
waveforms computed in the module (`ifil` 2.1, `smpl`, sample headers/loops and
four presets: program 0 piano, 40 violin, 46 harp, 48 strings). It contains no
third-party samples or presets and is labelled with original permissions. The
default fixture is 283,690 bytes with SHA-256
`b47b14908beb6e0428db8b12de78ca4b9a7968e77903072c26762a6ce75da4da`;
repeated generation is byte-identical.

A host Debian package `fluidsynth_2.3.4-1build3_amd64.deb` was extracted
outside the repository to `/tmp/r6probe/root`, and a wrapper set
`LD_LIBRARY_PATH` for `/tmp/r6probe/root/usr/bin/fluidsynth`
(`FluidSynth runtime version 2.3.4`). Running
`examples/score_revision.py --sample-rate 8000 --fluidsynth <wrapper>` against
only the original self-authored bank produced (measurements are host timing
observations, not vendored evidence):

| Requested program | Adapter | Frames | Peak | RMS | Load time (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| `gm.program.0` piano | fluidsynth | 32,064 | 0.0879 | 0.0205 | 30.174 |
| `gm.program.40` violin | fluidsynth | 32,064 | 0.0938 | 0.0305 | 47.503 |
| `gm.program.46` harp | fluidsynth | 32,064 | 0.0859 | 0.0159 | 38.540 |
| `gm.program.48` strings | fluidsynth | 32,064 | 0.0912 | 0.0204 | 25.383 |

Every candidate reported the same bank hash, `external_engine=True`,
`original_synthesis=False`, a measured `load_time_ms`, adapter `fluidsynth`
and distinct nonzero audio checksums. No sfizz binary or licensed/cleared
acoustic sample bank was available on this host; sfizz and protocol edge
cases are exercised with deterministic stub executables and a generated
original SFZ pack in the test suite, explicitly labelled as protocol-stub
verification rather than acoustic quality evidence.

### Edit to picture

`edit_to_picture.py` provides synchronized, deterministic records around the
shared score/performance/render-plan data:

- `build_edit_view()` returns `EditToPictureView` with `piano_roll`,
  `meter_lane`, `tempo_lane`, simple `notation` (step/alter/octave, written
  pitch via transposition, duration name/dots/tuplet/beam groups), and
  velocity, articulation, sustain and expression lanes. Each entry carries
  rational musical time plus output seconds/frame/sample from the one
  `MusicalClock`. `ScorePerformanceStemLink` records score ID/digest,
  performance ID/digest, plan ID, voice/bus/stem/instrument links and
  frozen-reference checksums.
- Linked edits `set_velocity`, `set_articulation`, `set_expression_point`
  (CC11), `set_sustain_point` and `set_sustain_span` return a new
  `ScoreDocument` through `apply_to_document`, preserving undo/redo,
  revisions and strict JSON round-trips. Manual flags are explicit.
- `revise_bars_preserving_hand_played()` transposes/revises selected bars
  while snapshotting hand-played `PerformancePhrase` ranges. Only non-phrase
  pitched notes are transposed; phrase score and performance data are proven
  byte-for-byte unchanged (`score_unchanged`, `performance_unchanged`), while
  non-phrase notes can regenerate deterministically. The returned links refer
  to the fresh plan.
- `refit_hit_plan()` spots a picture hit and emits editable choices:
  exact/previous-downbeat/next-downbeat/nearest-beat snaps plus a
  `tempo_refit` choice in two constant segments that places the hit at the
  exact sample/frame while preserving the existing score ending and duration
  frame count. Conflicting picture/musical locks are surfaced as
  `LockConflictChoice` records for `follow_picture`, `follow_musical` and
  `unresolved`, with changing/preceding anchor previews.
  `apply_hit_refit_choice()` commits a candidate score through the shared
  edit history; `apply_lock_resolution()` updates dual-anchor/link locks and
  reports before/after `LockAnalysis` and `ending_unchanged`.

The synthetic example (`examples/score_revision.py`) edits a hand-played
two-bar phrase, verifies `p1..p4` remain unchanged after a two-semitone
revision, refits a hit at frame 45 to the 1.5 s position while ending at frame
120 / 4 s remains fixed (`tempo_refit`, zero-sample hit error), and shows the
`follow_picture` choice moving the ending versus `follow_musical` keeping it.

### Listening comparisons, blind protocol and delivery

`listen.py` defines four deterministic original scenarios:

| Scenario | Material | Labelled proxy observations (8 kHz fixture) |
| --- | --- | --- |
| `dry_duet` | Piano + harp, manual pedal 5.5–7.6 | 21 detected attacks, 10/10 scheduled attacks detected, mean attack rise 12.0 ms, pedal tail extension 550.0 ms, tail energy delta 8.83 dB |
| `lyrical_violin` | Legato violin with vibrato/expression | sustain continuity ratio 1.0, sustain floor -5.03 dB, transition dip 3.15 dB, dynamic range 5.03 dB |
| `fast_repeated_bows` | 16 spiccato repeated strokes | 16/16 repetitions/attacks detected, peak-to-dip separation 35.39 dB, min scheduled gap 125 ms / detected 120 ms, attack rise 27.5 ms |
| `cue_under_speech` | Declared `gm.program.0` cue + synthetic formant speech with sidechain ducking | speech-active ratio 0.6325, speech-band cue/speech -4.52 dB unducked vs -14.85 dB ducked (10.33 dB reduction), SNR 4.52→14.85 dB, ducking depth 10.31 dB, non-speech cue change -5.56 dB |

Every `ScenarioReport` is `proxy_only=True`,
`human_listening="not_performed"`, labels each `ProxyMetric` as
`kind="proxy"`, and explains its method and limitations. These are objective
DSP proxies (attack detection, repeated-note peak-to-dip contrast, sustain
dips, pedal tail extension, speech-band masking/ducking), **not** perceptual
quality scores and not a substitute for blind human listening. The cue
scenario's `gm.program.0` is explicitly reported as a fallback to
`osc.piano` when no cleared bank environment is supplied; the speech signal is
an original synthetic formant/noise signal, not real dialogue.

`BlindPreferenceBallot` and `record_ballot`/`load_ballots`/`summarize_ballots`
provide a strict local blind-preference protocol (`choice`: a/b/tie/reject_both,
confidence bounded, `source`: human/synthetic_fixture, blind order preserved).
The summary reports human ballots separately and refuses to claim human votes
when only synthetic protocol fixtures exist; no human listening or musician/
editor votes were possible in this environment.

`run_scenario()` renders a scenario, `deliver_scenario()` writes aligned
master/dry/wet audio, MIDI, MusicXML, session manifest, combined loss report,
report JSON and a playable freeze package with relative frozen paths;
`deliver_custom_render()` uses the same path for edited score/performance
deliveries. `reopen_freeze_package()` re-verifies all SHA-256 checksums and
renders with `environment=None` (no original bank):

- **`frozen_master`** — verified frozen master plays directly and its checksum
  matches the package;
- **`frozen_tracks`** — a tampered/missing master emits `frozen.invalid` and
  verified frozen track stems are mixed instead;
- **`rebuilt_fallback`** — if frozen audio is also unavailable, deterministic
  built-in synthesis rebuilds the audio with explicit diagnostics and
  fallback labelling.

A single-voice delivery can legitimately have identical master and track
checksums; frozen-reference identity includes kind and bus so the master
reference is not lost. Reopen results preserve score/performance/stem links
and, for packages with an external speech source, resolve relative sources
against the package directory.

Freeze package validation treats package JSON as untrusted input. `base_name`
must be a single safe filename component, and every frozen reference path
(and external session source path) must be package-relative with no absolute,
drive-letter, backslash, empty, `.` or `..` segments. Reopen resolves members
inside the package directory, rejects symlink escapes, and refuses unsafe
reopen output paths before any file is read or written.

Reproduce the full workflow (synthetic audio only, no external assets):

```bash
.venv/bin/python examples/score_revision.py --output-dir /tmp/score-revision-demo
# Optional host measurement with an explicitly supplied executable and original fixture:
.venv/bin/python examples/score_revision.py --output-dir /tmp/score-revision-real \
  --sample-rate 8000 --fluidsynth /path/to/fluidsynth
```

The default 8 kHz example run takes about 1.2 seconds; two fresh runs produced
byte-identical SF2 fixture, master audio, MIDI, MusicXML, loss report, freeze
package, session manifest, edit view, refit plan, refitted score and
performance files.

### R6 CLI commands

| Command | Purpose |
| --- | --- |
| `audition-inventory` | Classify requested/factory/GM auditions and optionally probe a supplied environment; emit typed inventory JSON. |
| `edit-view` | Emit synchronized piano-roll/meter/tempo/notation/control lanes and linked score/performance/stem metadata. |
| `edit-control` | Apply `set-velocity`, `set-articulation`, `set-expression`, `set-sustain-point` or `set-sustain-span` to an exercise/score document; `set-expression` defaults to controller 11 while preserving an explicit `--controller 0`. |
| `revise-bars` | Revise selected bars while preserving hand-played phrases, or add notes, with regenerated links. |
| `refit-hit` | Plan hit refits/conflict choices and optionally apply a chosen candidate or lock resolution. |
| `listen-compare` | Run one or more listening scenarios, deliver stems/interchange/loss report/freeze and optionally reopen without a bank. |
| `reopen-freeze` | Reopen/verify a freeze package with an explicit environment and report checksum/fallback mode. |

## Mixer, stems, delivery and freeze

`MixSession` is a routing graph of tracks, subgroups, returns and a master.
Tracks may carry score voices, external stem/project references or paths.
Sends feed return buses; returns are counted once. Inserts execute in order and
include gain, three-band EQ, compressor, lookahead limiter, feedback delay and
seeded reverb. Sidechains duck target tracks from a source bus. Solo/mute and
meters are computed per bus.

`compute_pdc` and the mixer compensate latency through the graph. Delivery
stereo dry and wet stems are aligned with each other and summed **before**
nonlinear master inserts; the reconstruction check (`dry + wet == premaster`)
must pass at the stated tolerance. Master limiter processing happens after
that check and preserves the reported ceiling. Latency-shifted direct and send
paths are compensated consistently.

`export_delivery` writes:

- stereo master in WAV or FLAC;
- aligned dry and wet stems in the same format;
- Standard MIDI File and MusicXML when score/performance are present;
- `*.session.json` manifest (`openscissors.scoring.session_manifest/1`)
  containing plan, file names, SHA-256 checksums, stem metadata, interchange
  loss reports, render/mix reconstruction summaries, instrument provenance,
  permissions, substitutions, missing packs and nondeterministic labels.

Frozen references (`freeze_audio`, `freeze_track_audio`) store audio as
content-addressed external files with SHA-256 and verify file existence and
checksum before use. A valid frozen master can play back directly; a missing
GM/SFZ instrument can fall back to a frozen track stem. Tampered or missing
frozen files produce `frozen.invalid` diagnostics and are never trusted.

## Audio worker

`AudioWorker` and `run_worker_range` execute the data-level live protocol:
bounded blocks, lookahead and prebuffer, `seek`, held-note/pedal state,
per-block summaries, latency, deterministic markers, cold-load and per-chunk
timing metrics, polyphony observations and deadline misses. Blocks rendered in
chunks match a direct contiguous render within the documented tolerance
because of state reconstruction at chunk boundaries. Nondeterministic plug-ins
and external instrument engines are labelled in plans, blocks and summaries so
callers can keep frozen stems for exact playback.

## CLI

`openscissors.scoring.cli` provides the integration helpers:

```python
from openscissors.scoring import cli as scoring_cli

scoring_cli.add_commands(commands)   # registers the ``scoring`` command tree
payload = scoring_cli.execute(store, args)  # returns deterministic JSON data
```

Timing measurements are stripped from CLI results so repeated calls with the
same inputs produce identical JSON. Commands:

| Command | Purpose |
| --- | --- |
| `score` | Inspect/create a score summary, optionally write score JSON; `--one-clock` loads the acceptance cue. |
| `perform` | Generate a seeded performance, optionally with vibrato, articulation variation, pedal, swing, groove and quantize. |
| `render-plan` | Build/save a sample-timed `RenderPlan`, including worker and substitution summaries. |
| `clock` | Convert between bars, positions, seconds, frames and samples; `--one-clock [--audio]` emits acceptance evidence. |
| `spot` | Spot frame/second/position picture hits onto musical positions with editable snap options. |
| `arrange` | Edit or compose: transpose, regenerate, humanize, swing, groove, quantize performance/score, set tempo/meter/pickup, hints, motif capture/development, reharmonize, voice chords, counterline, orchestrate, fit ending. |
| `instruments` | List/filter/query instrument metadata, permissions and GM coverage. |
| `render` | Render a plan/score/exercise and write a master file or full delivery directory. |
| `stems` | Render and report aligned master/dry/wet stems with reconstruction checks. |
| `session` | Write a delivery session, or verify a saved manifest and its checksums. |
| `sync` | Compare tempo/pickup reflow candidates, conflict/anchors, one-clock evidence or map frames/positions/bars. |
| `midi` | Import/export Standard MIDI Files with loss reports. |
| `musicxml` | Import/export MusicXML with loss reports. |
| `audition` | Plan and render an instrument/articulation audition, with fallback diagnostics. |
| `worker` | Run the bounded-block audio worker range and print block/summary data. |
| `one-clock` | Print acceptance evidence, optionally including audio seek cases. |
| `exercises` | List or render focused original exercises (`dry-piano`, `string-phrase`, `drum-pattern`, `click`, `loop-bars`). |

The R6 workflow commands (`audition-inventory`, `edit-view`, `edit-control`,
`revise-bars`, `refit-hit`, `listen-compare`, `reopen-freeze`) are described
in the R6 section above; all timing fields are stripped from CLI JSON output
the same way.

Example JSON workflow:

```bash
python -m openscissors.cli scoring score --exercise dry-piano --output score.json
python -m openscissors.cli scoring perform --score score.json --seed 7 --output perf.json
python -m openscissors.cli scoring render --score score.json --performance perf.json \
  --output-dir out --base-name cue --format wav
python -m openscissors.cli scoring session --manifest out/cue.session.json
```

## Focused exercises and tests

The test suite under `tests/test_scoring*.py` uses deterministic synthetic
fixtures and original programmatic audio only:

- `tests/test_scoring_models_clock.py` — strict record validation, rational
  clock integration, one-clock acceptance values, tempo/pickup preservation,
  locks/conflicts/reflow, 7/8 pickup/repeat/NTSC behavior and evidence JSON.
- `tests/test_scoring_session_performance.py` — shared view selection,
  transport/loop/undo, notation/concert pitch, tuplets, tempo/meter/pickup,
  selective regeneration preserving manual/hand-played/rest/dissonance data,
  humanize/swing/groove/quantize, hit spotting, motif/reharmonization/voicing/
  counterline/orchestration/ending candidates and hint categories.
- `tests/test_scoring_interchange.py` — MIDI export/import ticks/expression/
  loss reports, malformed input handling, MusicXML round-trips with pickup,
  tuplets, transposition, percussion, chords, repeats, dynamics and unsupported
  feature reporting.
- `tests/test_scoring_instruments_synth.py` — catalog permissions and GM
  coverage, explicit missing-pack diagnostics and fallback, SFZ parsing and
  pack scanning security, SoundFont/sfizz protocol adapters with fake
  executables/runners, instruction mapping and audition, original synth
  patches, percussion/click, tuning/expression/pedal/bend/vibrato/polyphony
  and seek state.
- `tests/test_scoring_render_mix_worker.py` — mixer PDC/sends/returns/
  subgroups/reconstruction/limiter/inserts/solo/mute/sidechain/missing
  external source, render plan events and audio, custom mix stems and nested
  delivery, WAV/FLAC round-trip, frozen master/track verification and
  tamper/missing handling, audio worker blocks/seek/metrics/nondeterministic
  labels, one-clock pedal/reverb audio cases, and all focused exercises.
- `tests/test_scoring_cli.py` — parser registration, deterministic JSON and
  audio output for every command, arrange operations, candidates and error
  paths, instrument/audition behavior, delivery/manifest verification, worker
  ranges, MIDI/MusicXML CLI round-trips, one-clock and exercises.
- `tests/test_scoring_workflow.py` — R6 audition classification and protocol
  adapters (stub executables + generated original SF2/SFZ fixtures), edit
  lanes/controls/undo, hand-played phrase revision, hit refit and lock
  conflicts, all four listening proxy scenarios, deterministic reports, blind
  ballot protocol, aligned delivery/loss report/freeze reopen with tamper
  fallbacks, new CLI commands and the reproducible `examples/score_revision.py`
  workflow.

Run the complete scoring suite and lint:

```bash
.venv/bin/python -m pytest -q tests/test_scoring*.py
.venv/bin/ruff check src/openscissors/scoring tests/test_scoring*.py
```

## Honest limitations and missing assets

- The repository bundles **no** SoundFont (`.sf2`), SFZ sample library,
  FluidSynth binary or sfizz binary. GM program/kit metadata is complete, but
  audio coverage of GM programs requires caller-supplied, redistribution-cleared
  assets and adapters. Missing packs are reported; built-in fallback audio is
  clearly labelled as a substitute and is not sample-accurate reproduction of a
  real instrument library.
- R6 real FluidSynth evidence used FluidSynth 2.3.4 extracted outside the
  repository under `/tmp/r6probe/root` and the original self-authored SF2
  fixture; it proves the real adapter/bank loading path and timing only. No
  licensed or acoustic third-party bank was available or downloaded, and no
  claim is made about acoustic piano/harp/violin/strings quality, sample
  fidelity, memory pressure or production load times from those fixtures.
- No sfizz binary was available in the host package sources. SFZ/sfizz
  classification, measurement and rendering are verified with generated
  original packs and deterministic protocol-stub executables; real sfizz
  binary execution remains unvalidated here and must be tested on a host that
  provides one with cleared samples.
- SoundFont and sfizz adapter protocols are tested with deterministic fake
  executables/runners. Real binary execution depends on the host installation
  and is not validated without the binary and cleared assets.
- R6 listening comparison evidence consists of deterministic original audio
  and labelled objective proxies only. Blind listening by musicians/editors
  and real preference voting were not performed in this environment; the
  ballot protocol is provided but synthetic fixture records are never counted
  as human ballots. The cue-under-speech comparison uses an original synthetic
  formant/noise speech signal, not recorded dialogue, and the ducking/masking
  numbers are proxy measurements rather than perceptual verdicts.
- R6 edit-to-picture and listening fixtures are synthetic and short. Real
  feature-length picture lock conflicts, large orchestral sessions, extreme
  polyphony, audio-device latency, recording, buffer underruns, isolated
  CLAP/VST3 hosting, plug-in delay and crash recovery remain separate
  validation work and are not claimed complete by these fixtures.
- FLAC encoding/decoding and general audio decoding require an FFmpeg
  executable. WAV encoding is pure Python; WAV encoding works without FFmpeg,
  while WAV decoding goes through the same FFmpeg decode path. If FFmpeg is
  absent, decoding and FLAC operations fail with a clear error rather than
  silently producing another format.
- MIDI and MusicXML support common score/performance features and report
  unsupported constructs in loss reports; they do not implement the entirety of
  every MIDI meta event or MusicXML engraving extension.
- Built-in mixer inserts and synthesis are original deterministic DSP
  implementations, not wrappers around arbitrary third-party plug-ins. External
  nondeterministic plug-ins are represented as labelled insert metadata and
  must be paired with frozen stems for exact playback.
- The audio worker is a data-level block/seek protocol with planning and
  metrics; it is not an OS-specific real-time audio device driver.
- Reverb uses a deterministic seeded algorithmic impulse/tail recipe rather
  than convolution with a measured room response.
- `scoring.cli` is wired into the top-level `openscissors scoring ...` CLI
  command, and the six-tool MCP server exposes scoring through `discover`,
  `query(kind=score|instruments)`, `edit(action=score_patch)`,
  `inspect(diagnostic=score)` and `render(kind=score)` with project-local path
  validation, non-finite JSON rejection and safe render options only. R6 adds
  MCP `query(kind="score", options={"action": "edit_view", ...})` for the
  synchronized edit view and `query(kind="instruments", options={"action":
  "auditions", "requested": [...]})` for audition classification; the full
  R6 edit/delivery workflows remain available through the scoring CLI and
  Python API.
- The audio worker renders concatenated blocks across buffer sizes 64, 128,
  256, 512 and 1024 that match the direct offline render to machine precision
  (measured max absolute difference 4.3e-14 on the pedal worker fixture);
  `tests/test_scoring_render_mix_worker.py::test_audio_worker_block_sizes_match_direct_render`
  records the check.
