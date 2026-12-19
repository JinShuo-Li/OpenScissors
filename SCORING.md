# Scoring-to-Picture, Composition and Instrument Ecosystem

This document describes the production package in `src/openscissors/scoring/`.
It is an original, deterministic score, performance, synthesis, mixing and
delivery engine that compiles into the existing OpenScissors audio pipeline.
No third-party samples, SoundFonts, SFZ libraries, binaries or downloaded code
are bundled with the repository.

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
| `instruments.py` | Built-in instrument catalog, GM 128-program/8-kit metadata, SoundFont/FluidSynth protocol, SFZ parser/importer, sfizz protocol, pack scanning with path safety, permission metadata, instruction mapping, substitution and audition. |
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
- SoundFont and sfizz adapter protocols are tested with deterministic fake
  executables/runners. Real binary execution depends on the host installation
  and is not validated without the binary and cleared assets.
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
  validation, non-finite JSON rejection and safe render options only.
- The audio worker renders concatenated blocks across buffer sizes 64, 128,
  256, 512 and 1024 that match the direct offline render to machine precision
  (measured max absolute difference 4.3e-14 on the pedal worker fixture);
  `tests/test_scoring_render_mix_worker.py::test_audio_worker_block_sizes_match_direct_render`
  records the check.
