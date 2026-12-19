# Upstream research and implementation decisions

This file records the research required by `ROADMAP.md`. Each record pins the
revision that was actually inspected, separates static source inspection from
executed experiments, lists license constraints and alternatives, names the
OpenScissors fixture that reproduces the decision, and states the
recommendation and fallback.

No upstream code, binaries or media are included in the repository. Upstream
sources were read from their public repositories at the pinned commits. No
upstream runtime was executed in this environment; all executed measurements
come from OpenScissors-owned deterministic synthetic fixtures and are labelled
as such. Real-media and human-listening evaluations remain separate work.

## 1. Remotion sequence timing and compatibility boundary

**Pinned revision.** Remotion tag `v4.0.549`, commit
`d9e394fc688d35288814e18ed7c04a7fd596e373`. Inspected
`packages/core/src/Sequence.tsx` (47,836 bytes, key logic at lines 241–370 and
605–672) and `LICENSE.md`.

**License constraints.** The Remotion License is a custom two-tier license:
the Free License covers individuals, for-profit organizations with up to three
employees, non-profits and evaluation use; other for-profit organizations
require a paid Company License. Copying or modifying Remotion code to sell,
rent, license or relicense a derivative is disallowed. The starter's pinned
`4.0.549` packages are installed by the user with npm, never vendored here. Any
future redistribution of a Remotion runtime requires a separate license review.

**What was inspected (static).** `Sequence.tsx` resolves frame timing through
`createSequenceContext` rather than mounting every ancestor tree. A sequence
builds a frame mapping from parent clock, `from`, `trimBefore`, `playbackRate`
and loop duration/times/behavior. Nested sequences compose offsets with
`absoluteFrom = (parent?.absoluteFrom ?? 0) + relativeFrom`. The context exposes
lazy clocks built outside the render scope with the comment that a seek only
needs the prefix up to the current frame. `getAvailableFrames` clamps to the
parent's local frame end. `getLoopWindow` resolves a loop pass from timing
props alone without mounting the next tree, and returns null when a parent loop
window does not contain the requested frame. Negative offsets are tracked
through `cumulatedNegativeFrom`. The root frame mapping defaults to
`toLocal: t => (t - origin) * rate` and `toComposition: t => origin + t / rate`.
No Remotion or React code was executed.

**Alternatives.** (a) Bundle or fork Remotion core into OpenScissors — rejected:
license restrictions, Node/browser runtime, and weight for a clean Python core.
(b) Depend on a headless browser for every preview — rejected for the native
path because ordered frame evaluation is deterministic pure arithmetic.
(c) Keep the optional external Remotion CLI bridge and build an independent
native scene evaluator — chosen.

**Fixture.** `tests/test_motion_native.py` and `tests/test_remotion_coverage.py`
exercise OpenScissors native scenes against deterministic synthetic timelines:
a three-level nested sequence requested out of order (including negative
offsets, `trimBefore`/trim, playback rate and final-frame boundaries), loop
windows and freeze behavior, plus composition inventory and conversion reports.

**Measurements (executed, OpenScissors synthetic fixture).** The 15 tests in
`tests/test_motion_native.py` pass, covering Python/TypeScript record parity,
three-level nested sequences with out-of-order evaluation, negative offsets,
clipping, burns, loops/freeze/trims/time remap, bilingual titles across aspect
ratios and missing-font fallbacks, media sync/VFR/GIF, simulations with
preroll/checkpoints, studio/player events and independent players, cancellation,
still/frame/overlay/audio/muxed renders, pixel-equal chunk joins against the
continuous render, retries, queue adapters and bundles. The 9 tests in
`tests/test_remotion_coverage.py` pass and parse the inventory AST: 73 items
total = 54 native (all cited test refs resolve), 9 managed, 5 frozen
(fallback verified), 5 missing; tests use deterministic TSX fixtures, stub
`.mjs` workers, fake package managers and Node.js v24.18.1 with bubblewrap on
Linux, plus monkeypatched `subprocess.run` for runtime diagnostics. No upstream
Remotion package, browser or network font loader was executed; managed items
remain `runtime-absent` and the static TSX translator exercises the supported
subset plus explicit runtime/frozen boundaries.

**Platform support.** The native scene evaluator and renderer use only the
existing Python/FFmpeg/Pillow/PyAV stack and work wherever OpenScissors does.
The compatibility bridge remains opt-in and requires user-installed Node.js and
Chromium; it is not required to open, edit or render native projects.

**Recommendation and fallback.** Implement native typed/versioned scenes and
frame evaluation independently in Python; keep the managed Remotion worker as
an explicit, trust-gated compatibility adapter with version-pinned environment
diagnostics, isolated execution, restricted environment, source fingerprints
and durable fallback renders. If Node or a trusted project is unavailable,
native scenes and previously baked fallback media still play and edit; stale
baked renders are reported rather than silently reused.

## 2. Tempo changes: interactive versus offline automation

**Pinned revisions.** LMMS commit
`fd73d5d585d4513d1f94ce37a3137e330d2e30e2` (`src/core/Song.cpp` lines 158–179
and 207 onward; `LICENSE.txt`); DawDreamer commit
`d36abd99bd6d973ab4ada1bf325353595b3f2e11` (`Source/RenderEngine.cpp` lines
64–187, 251 and 641; `LICENSE`).

**License constraints.** LMMS is GPL-2.0; DawDreamer is GPL-3.0. Neither
project's code was copied into OpenScissors. Their implementations were studied
only for timing semantics and engine architecture.

**What was inspected (static).** In LMMS `Song.cpp`, `setTempo` enters a model
change request, iterates live `NotePlayHandle`s and resizes them for the new
tempo, updates `Engine::updateFramesPerTick()`, updates VST sync and emits
`tempoChanged`. This is an interactive live model: changing tempo during
playback immediately affects sounding notes. `processNextBuffer` advances in
sub-blocks bounded by `framesUntilNextTick` and `framesPerPeriod`, updates
tick/frame offsets, handles loop/export paths and runs automation contexts and
the metronome per tick. In DawDreamer `RenderEngine.cpp`, `render` computes
sample or PPQ length from `numberOfBuffers = ceil(samples / bufferSize)`, reads
`getBPM(ppq)` from an automation array (clamped by integer index into
`m_BPM_PPQN`), applies parameter automation at each buffer, calls
`processBlock`, then advances time by the buffer size and PPQ by
`stepInMinutes * bpm`; a final block sends note-offs after playback stops.
Offline tempo automation is buffer-quantized and the render block size
participates in when changes take effect.

**Alternatives.** (a) Copy or embed either GPL engine — rejected by license and
architecture. (b) Adopt block-quantized tempo automation as the core clock —
rejected because OpenScissors keeps exact rational quarter-note positions until
output and requires block-size-independent renders. (c) Build an independent
rational meter/tempo/PPQ clock with constant sections and an explicit ramp
domain, converting to frames and samples only at output boundaries, while
documenting live tempo edits as applying from the next rendered block — chosen.

**Fixture.** `tests/test_scoring*.py` covers the roadmap's 16-bar 4/4 cue at
120 BPM from frame zero: at 30 fps and 48 kHz, bar 9 lands on frame 480 and
sample 768000, the cue is 32 seconds long, moving the bar-9 cut 12 frames later
with a fixed ending fits bars 1–8 into 16.4 s and bars 9–16 into 15.6 s, and
checks the moved hit at sample 787200 and endpoint at 1536000. Additional
fixtures cover 7/8 with a pickup, 30000/1001 fps, a sustained pedal across a
cut, seeking into a reverb tail, and rendering the same cue at multiple block
sizes.

**Measurements (executed, OpenScissors synthetic fixture).** The 16-bar cue
evaluates to 64 quarter notes, 32 seconds, frame 960 and sample 1,536,000 at
30 fps / 48 kHz; bar 9 is position 32, frame 480, sample 768,000. Moving the cut
+12 frames yields a new hit at frame 492, 82/5 s and sample 787,200 with the
ending fixed at frame 960 / sample 1,536,000. The accepted tempo candidate fits
the first half into 82/5 s at 4800/41 BPM and the second into 78/5 s at 1600/13
BPM while preserving violin dynamics (`p`/`f` at positions 32/48), the
manual animation curve at frames 0/240/492/960 and microphone timing; the
pickup-rewrite candidate and unresolved conflicting-anchor case are reported
separately before application. The 7/8 dotted-pickup fixture at 30000/1001 fps
has expanded length 43/2 quarters, 43/4 s, frame 322 and sample 516,000.
Sustained-pedal seek at sample 787,200 (note-on 720,000, note-off 726,000,
pedal-up 816,000) renders a nonzero 52,800-sample window; reverb-tail seek into
a 96,000-sample tail renders a nonzero 12,000-sample window. Concatenated
worker blocks over buffer sizes 64–1024 match the direct render to a measured
maximum absolute difference of 4.3e-14 (peak 0.237; assertion threshold 1e-9).
No LMMS or DawDreamer binary was executed.

**Platform support.** Pure Python rational arithmetic plus the existing
FFmpeg/numpy audio path; identical on all supported platforms and independent
of audio device buffer size.

**Recommendation and fallback.** Implement the one-clock score/performance/
render-plan model independently and render offline with block-independent
sample accuracy. When a live tempo gesture is needed, apply it only to future
blocks and keep the committed tempo map editable; if a reflow candidate
conflicts with a protected key, note or dialogue range, show the conflict and
leave it unresolved rather than forcing a rewrite.

## 3. Sample-bank instruments: FluidSynth and sfizz comparison

**Pinned revisions.** FluidSynth commit
`60c84d7c4027cbf13df4c254fe96d5479a39d7d1`
(`include/fluidsynth/synth.h`, e.g. lines 69, 138, 357–385); sfizz commit
`950be0df7e98f06ef9e8fbda2e706b3b0024249b` (`src/sfizz.h`, e.g. lines
144, 393, 444, 462, 839 and 1053).

**License constraints.** FluidSynth is LGPL-2.1; sfizz is BSD-2-Clause. Neither
library, nor any SoundFont/SFZ bank, is bundled. Optional adapters must detect
explicitly installed system libraries and assets without executing or
downloading anything during project reads.

**What was inspected (static).** FluidSynth's `synth.h` exposes bank/SoundFont
loading (`sfload`, `sfreload`, `sfunload`, `sfont_select`, `bank_select`),
channel events (`noteon`, `noteoff`, `cc`, `sysex`, `pitch_bend`,
`pitch_wheel_sens`, `program_change`, channel/key pressure), reset/all-notes-off,
gain and polyphony controls, `write_float`/`s16`/`s24`/`s32` and `process`. Its
documentation warns that event calls made concurrently with a large render
block have unspecified or quantized effective timing and recommends small
chunks or a sequencer/MIDI player. The file also documents `audio_period-size`
and voice counting. sfizz's `sfizz.h` exposes synth create/free, file/string
loading, Scala and KBM tuning loads, region/group/master/curve counts, MIDI
name XML export, sample-rate setup, delay-ordered block events (`send_note_on`,
`send_hd_note_on`, `send_note_off`, `send_hd_note_off`, `send_cc`,
`send_hdcc`, `program_change`, `automate_hdcc`, pitch-wheel, channel/poly
aftertouch), stereo `render_block`, voice/buffer sizing queries, freewheeling,
reload checks, reset, key/CC labels and external definitions. The sfizz API
requires a stereo block shape and documents delay-ordered events inside a block.

**Alternatives.** (a) Depend on FluidSynth/sfizz binaries by default —
rejected: adds platform and asset burdens to a clean core install and FluidSynth
event timing depends on chunk size. (b) Bundle sample banks — rejected until
redistribution rights are cleared and bank quality is tested. (c) Ship an
original deterministic synth, percussion and click implementation with a typed
instrument/preset/articulation model and explicit adapter protocols for
SoundFont/SFZ/SFZ-style packs, keeping optional external engines behind
diagnostics and fallbacks — chosen.

**Fixture.** `tests/test_scoring*.py` exercises the original synth, percussion
and click on a shared phrase, deterministic event scheduling inside a block,
controller and articulation handling, model diagnostics for unavailable
SoundFont/SFZ assets, substitution/preview and frozen stems when an external
bank or engine is missing.

**Measurements (executed, OpenScissors synthetic fixture).** The default index
exposes 161 entries: 25 original built-in instruments plus 128 GM program
metadata slots and 8 GM drum-kit slots (semantic coverage counted separately
from sound quality). Tests exercise deterministic pitched/percussion/click
synthesis, articulation and controller mapping, polyphony and voice stealing
(`max_polyphony` observed 1 and 2, limit 1 stealing enforced), `seek()` state
with held/pedal notes, block-size invariance across 64–1024 sample buffers,
and explicit fallbacks/diagnostics for missing or unverified packs. The 8-sample
insert-latency PDC fixture reconstructs stems with `max_abs_error == 0.0`.
SoundFont/sfizz protocol and worker paths are verified with deterministic fake
executables/runners and stub assets; no real FluidSynth/sfizz binary, sample
bank or memory measurement was executed here.

**Platform support.** The original instruments and zone adapters are pure
Python/numpy and portable. Optional external engine adapters are platform-
specific through system libraries; projects remain openable without them.

**Recommendation and fallback.** Implement the immediate original instruments
and deterministic event scheduler independently. Keep external engines and
sample banks optional, explicitly configured and locally supplied with
permission metadata. When an engine, bank or articulation is unavailable, emit a
diagnostic, offer a declared fallback patch/preview and preserve a playable
frozen stem; never auto-download or silently substitute.

## 4. Notation exchange: MuseScore and OpenSheetMusicDisplay

**Pinned revisions.** MuseScore repository commit
`2de5a45a9277a1352bf3312845ebd47d57f8c07b` (default branch at inspection);
OpenSheetMusicDisplay commit
`3bfed9f002360c06ee036272fb412d4e2d2edb83`.

**License constraints.** MuseScore is GPL-3.0 (`LICENSE.txt`); its code and
binaries are not bundled or linked. OpenSheetMusicDisplay is BSD-3-Clause; its
source layout and option surface were used as reference only and it is not
bundled.

**What was inspected (static).** MuseScore's repository layout includes
`src/importexport/musicxml/` (`internal`, `schema`, `tests`) alongside
`src/notation` and `src/engraving`; the MusicXML module handles import/export
against the MusicXML schema. OpenSheetMusicDisplay's source is organized under
`src/Common`, `src/MusicalScore`, `src/OpenSheetMusicDisplay`, `src/Plugins`,
`src/Util`, `src/VexFlowPatch` and `src/index.ts`. This inspection covered
layout, module roles and licensing; it did not execute either upstream project
or copy any code.

**Alternatives.** (a) Bundle MuseScore CLI — rejected: GPL binary size, external
process, installation burden. (b) Depend on OpenSheetMusicDisplay/VexFlow in the
viewer — rejected for the core path: browser JavaScript dependency and notation
rendering scope; retained as a reference for future optional web notation
display. (c) Implement a documented subset MusicXML and MIDI exchange layer
with explicit loss reporting for transposition, tuplets, ties, slurs, repeats,
dynamics and expression, and keep score data editable and round-trippable —
chosen.

**Fixture.** `tests/test_scoring*.py` covers transposing parts, tuplets, ties,
slurs and a loss report on round trips, including unsupported notation or
plug-in state surfaced rather than dropped silently.

**Measurements (executed, OpenScissors synthetic fixture).** The MIDI fixture
(480 ticks/quarter, four exported tracks) re-imports as 3 voices (piano,
percussion channel 10, violin), 7 notes with all source ticks/durations
preserved, 2 tempo events, controllers 7/11, pitch bends and sustain pedal,
and re-exports preserving ticks; its loss report flags `notation`, `tuplets`,
`ties`, `vibrato-and-tuning` and `tick-rounding` while preserving
`tempo_map`, `sustain_pedal` and `pitch_bend`. Malformed files are rejected;
skipped SysEx/aftertouch are reported. The MusicXML fixture round-trips pickup
(1 quarter), three parts (flute, transposed clarinet, drums), 2 chords,
dynamics `mf`/`pp`, transpose metadata and a repeat from bars 1–5 played twice,
preserving `note_pitch_spelling`, `tuplets`, `repeats` and `transposition`; its
loss report flags `performance-data`, `sections-and-motifs`, `chord-durations`
and `transposed-spelling`, plus unsupported articulations and tempo ramps in
separate cases. No MuseScore CLI or OpenSheetMusicDisplay renderer was
executed.

**Platform support.** Pure Python XML/MIDI parsing and generation, portable
across platforms.

**Recommendation and fallback.** Implement standard MusicXML/MIDI subset
interchange independently with a machine-readable loss report; never claim full
engraving compatibility. If a file uses an unsupported construct, preserve an
attached original source reference, list every loss and keep the editable
performance/score intact rather than blocking import.

## 5. Plug-in hosting: CLAP and VST3

**Pinned revisions.** CLAP commit
`e0657772aac32bb40ab383d9bc2e342ee77aab6a` (`include/clap/`, MIT);
VST3 SDK commit `3cdf9ca5d1f5b1b21e0a86832aa4abe55607bd96` (`README.md`,
`LICENSE.txt`, `pluginterfaces`, `public.sdk`).

**License constraints.** CLAP is MIT. The VST3 SDK license text is MIT
(Copyright 2026 Steinberg), accompanied by VST 3 usage guidelines and the VST
trademark; proprietary plug-in binaries have their own licenses and are never
bundled. Hosting third-party binaries also carries crash, security and license
risk, so isolation and explicit user configuration are mandatory.

**What was inspected (static).** CLAP's `entry.h` defines the DSO entry
`init`/`deinit` matched-pair contract, default `.clap` search paths plus
`CLAP_PATH`, and recursion over `.clap` bundles; `plugin.h` defines the
`clap_plugin` lifecycle (`init` on the main thread, `destroy` requiring
deactivation, `activate`/`deactivate` establishing constant sample-rate and
frame bounds, `start_processing`/`stop_processing` and `process` on the audio
thread with no allocation/IO in the audio path, `reset`, `get_extension`, and
`on_main_thread`). The `ext/` directory exposes latency, state, tail, params,
render, thread-check, note/audio ports and related extensions. The VST3 SDK
README describes version 3.8.x, platform builds for Windows/macOS/Linux and
plug-in/component concepts; repository directories include `pluginterfaces`,
`public.sdk`, `doc` and `tutorials`. No plug-in binary or SDK code was loaded
or executed.

**Alternatives.** (a) Load CLAP/VST3 libraries in-process — rejected for the
core default: a crashing or blocking plug-in would take down editing/rendering
and in-process vendor state is hard to sandbox. (b) Reimplement vendor plug-in
formats — rejected. (c) Keep plug-in instruments/effects behind an isolated
out-of-process worker contract with explicit enablement, state restore,
latency reporting, timeout/crash recovery and frozen stems as fallback —
chosen. Real binary hosting remains an explicit optional extension boundary,
not a core opening requirement.

**Fixture.** `tests/test_scoring*.py` and `tests/test_workstation_*.py`
exercise the worker boundary and recovery behavior with deterministic synthetic
adapters: lifecycle ordering, state save/restore, latency compensation, timeout
or crash recovery to a frozen/declared fallback, deterministic-source labeling
and no execution during project load.

**Measurements (executed, OpenScissors synthetic fixture).** Synthetic adapter
tests verify lifecycle/state restore via the worker protocol, 8-sample PDC
(`max_abs_error == 0.0`), sends/returns counted once with reconstruction error
within `1e-9`, deterministic versus nondeterministic insert labels propagated
to worker blocks (including a labelled SoundFont engine and a third-party
plug-in), and frozen master/track/stem verification with stale/tamper/missing
handling. Audio worker tests cover bounded blocks, seek/held-note/pedal state,
lookahead/prebuffer metadata, cold-load and per-block/chunk timing metrics, and
fallback to frozen stems. No CLAP or VST3 library or third-party plug-in
binary was loaded, executed or benchmarked.

**Platform support.** OpenScissors' worker boundary and frozen-stem fallback
are platform-neutral. Any eventual binary adapter would be platform- and
architecture-specific and must be installed and trusted explicitly by the user;
it is shipped as an optional integration, not a core dependency.

**Recommendation and fallback.** Defer in-process CLAP/VST3 hosting; define
and test the isolated worker/state/latency/recovery contract, label
nondeterministic plug-ins and freeze stems. Projects keep offline editable
sources plus explicit fallback when the plug-in is absent, and never execute a
project-supplied plug-in just by opening the project.
