# OpenScissors development roadmap

**Development proposal.** The original editing baseline is b7f8139. Motion and scoring extend the plan at 6cfd922. This is an implementation order, with exit criteria instead of dates. [Field notes](IMPROVEMENTS.md) describe the production problems. [M4](M4.md) defines the component inventory. This roadmap changes the order in which we tackle them. New workflows and `tune` commands below are proposals.

## Product test

An editor cuts a mixed-rate campus promo. A four-camera grid isolates one subject, expands the selected angle on a musical accent, then pushes into a new scene. An interview begins under the outgoing picture. The next revision changes the beat, one caption and the brand palette. The editor should be able to retain the microphone, shot choices, a manually adjusted music envelope and a corrected tracking point.

Use a second, quieter interview to expose failures concealed by fast montage. Keep a bilingual lecture and a synchronized research comparison as transfer tests. Recruit editors to cut the same brief with their usual tools. Compare time to an acceptable revision, correction count and playback preferences. Record setup time separately from editing time.

## Dependency order

| Slice | Build | Evidence to advance |
| --- | --- | --- |
| A. Reproduce the friction | Save source manifests, portable projects, selected ranges and reference exports for the four briefs. Benchmark cold preview, single-edit preview and full delivery. Add exact handle shortfalls, job progress and opt-in overwrite. | Recreate each failure in the field notes. A fresh checkout can run synthetic substitutes. Real-media results are labeled separately. |
| B. Make iteration cheap | Add a before/after viewer with synchronized scrubbing, short loops, random A/B order, audio solo and gain-matched monitoring. Add disposable branches for candidate edits. Start the segmented renderer and cache accounting in parallel. | Generate three variants of a cut without touching the active revision. Save a selection, undo it once and reopen. Report the spans and cost of a one-caption change. |
| C. Remove promo workarounds | Native stills, solids, cards and reusable RGBA buffers. Add rounded PiP, shadows and layer blur. Reuse easing on transitions, add edge feather and a sequence-level transition between explicit layer groups. | Move from four-up to full-screen to the next shot without duplicating footage or moving the rest of V1. Reframe for vertical output without rebaking a static card. |
| D. Share observations and editable controls | Import timed words, speech regions, beats and shots. Detect onsets and cuts locally. Add editable sample-timed gain envelopes, protected ranges, linked range edits and resumable tracking with scale. | The same source used twice or reversed maps events to the correct occurrence. Replacing a shot invalidates only dependent observations. A manual correction survives a rerun. |
| E. Prove components | Build a minimal typed registry and field ownership alongside the first two components. Extend to six, then freeze the first package format. | Each component produces editable standard records, a versioned preset, a fallback and suggestions for optional inspection. Compare against held-out footage. |
| F. Expand the catalog | Add optional ASR, speaker attribution and visual search. Package the remaining families, workflow Skills and brand packs in [M4](M4.md). | An unfamiliar agent completes all four briefs. Publish evidence and known failure cases for each advertised component. Color variants do not count toward 48. |
| G. Finish the workstation | Live preview, shared timeline edits, relinkable project delivery, NLE interchange, managed color and platform packaging. | Round-trip a project with an independent editor. Report every lossy translation, unsupported effect and baked layer. |

### Rendering work in B

Partition the requested range at changes in layer visibility, rates, transitions and effects. Include transition handles and temporal context. Keep one continuous audio graph and a single final presentation clock. Apply subtitle burn-in downstream where possible. Compare the segmented path to the existing full compositor across cuts, fractional rates and partial requests. Measure frame counts, audio offsets, image differences and throughput. Provide a fallback for unsupported combinations.

Expose cache inventory and a dry-run cleanup first. Protect active jobs and current, undo and redo references. Treat motion-media as durable media. Keep deletion of durable media separate from cache eviction.

## Motion and music across A–G

Start both tracks in A. Use one project, transport, asset store, undo history and job system. Keep scores and compositions editable through the existing CLI and MCP surfaces. The viewer edits the same records as an agent. These tracks have their own acceptance criteria alongside the 48 M4 components.

| Slice | Motion | Scoring to picture | Shared evidence |
| --- | --- | --- | --- |
| A | Pin a Remotion release and inventory its public surface. Capture both bundled title examples and a nested project. | Collect a licensed test bank, a dry piano cue, a string phrase and a drum pattern. | Save reference frames, stems, dependencies and cold-start costs. |
| B | Seek and loop a composition with editable props. | Audition notes and loop bars against picture with a click. | Scrub in either view and measure seek cost, latency and drift. |
| C | Rebuild both titles as native, reusable scenes. | Edit notes, tempo and patches, then bounce a synchronized stem. | Run the 32-second test below on a machine without Node. |
| D | Bind a transition to a marker, beat or audio feature. | Fit a cue to picture edits and expose alternative tempo maps. | Moving a cut preserves protected keys, notes and dialogue. |
| E | Package typed scenes, migration rules and fallback renders. | Package playable instruments, articulations and editable arrangement recipes. | Reopen offline and replace a missing dependency explicitly. |
| F | Close coverage gaps with native implementations and managed adapters. | Expand orchestration, notation, recording, plug-ins and mixing. | Independent agents revise unseen projects using published Skills. |
| G | Deliver the studio, embeddable player and render workers. | Deliver session exchange, low-latency playback, stems and portable freezes. | Hand off a complete edit, revise it on another machine and document losses. |

### One clock and one revision test

Store picture events in the existing rational timeline and musical positions in rational quarter notes. Map bars through a meter map, then integrate the tempo map to obtain time. Specify the domain of tempo ramps. Start with constant sections. Convert to frames and samples only at output boundaries, with documented rounding. Preserve source MIDI resolution on import. Distinguish an observed beat in a recording from a beat authored in a score.

Write an original 16-bar cue in 4/4 at 120 BPM, starting at frame zero. At 30 fps and 48 kHz, bar 9 starts at frame 480 and sample 768000, and the cue lasts 32 seconds. Bind the grid expansion and string entrance to bar 9. Move that cut 12 frames later while keeping the ending fixed. A valid candidate fits the first eight bars into 16.4 seconds and the last eight into 15.6 seconds. Check the new hit at sample 787200 and the endpoint at 1536000. Compare a tempo change with rewriting the pickup. Preserve the violin dynamics, manual animation curve and microphone timing.

Store each lock as picture time, musical position or an explicit link between them. Show conflicting anchors and candidate changes before applying a reflow. Allow the editor to leave a conflict unresolved. Repeat with 7/8, a pickup, 30000/1001 fps, a sustained pedal across the cut and a seek into a reverb tail.

## Motion authoring and Remotion coverage

Today `motion init/list/bake` bridges external compositions to durable media. Keep existing projects working. Aim for complete workflow coverage and track native independence separately. OpenScissors should own scene authoring, preview, rendering and delivery. A clean core install must support native projects end to end.

**Native path.** Store typed, versioned scenes with stable layer IDs, parameters, assets and local clocks. Compile them into the existing planner and compositor. Evaluate a frame from its time, seed and declared inputs. Include parent offsets and clipping in nested sequences. Keep stateful simulations behind explicit preroll or checkpoints. Provide Python builders and a TypeScript authoring SDK that emits the same records. Let agents inspect and patch individual properties without rewriting source.

**Compatibility path.** Preserve original TSX, assets, lockfile and editable input props. Discover compositions and metadata through a managed, version-pinned React/Remotion worker with its own Node and browser dependencies. Offer explicit installation, environment diagnostics and a user-provided runtime. Treat discovery as code execution. Require trust for external projects, isolate the worker, restrict file and network access and keep secrets out of the environment. Never install or execute a downloaded example as a side effect of opening a project.

Translate supported constructs into editable native layers with a conversion report. Arbitrary React hooks, DOM measurements, shaders and third-party components can require their original runtime. Keep such subtrees live where separable, otherwise render the enclosing composition. Save alpha, audio, timing, source fingerprint and a durable fallback. Show stale renders and allow rebaking after edits. A frozen image provides playback only.

| Capability family | Deliverable and reference exercise |
| --- | --- |
| Composition and timing | Registration, folders, schemas, defaults, dynamic metadata, nested sequences, series, loops, freeze, trims, time remapping and transitions. Check negative offsets, overlaps and final frames. |
| Design and movement | Layout, transforms, masks, blending, gradients, paths, SVG, typography, font loading, text measurement, captions, interpolation, springs, easing, noise and seeded randomness. Compare bilingual titles across aspect ratios. |
| Media and data | Video, stills, animated images, audio, synchronized playback, waveform and spectrum, static assets, asynchronous inputs, cancellation and load failures. Test variable-rate sources and missing fonts. |
| Extensions | Exercise Lottie, Canvas, WebGL/Three.js, maps, charts and third-party packages. Publish the execution mode and editable boundary for each. |
| Studio and Player | Composition browser, prop inspector, timeline, frame stepping, responsive preview, hot reload, controls, thumbnails, embed API, events and error recovery. Drive two players independently. |
| Rendering and deployment | Still, frame sequence, transparent video, audio-only and muxed exports. Cover codec settings, bundling, local CLI, programmatic rendering, progress, cancellation, retries and distributed workers including cloud adapters. Compare chunk joins with a continuous render. |

Maintain a machine-readable inventory against the [API](https://www.remotion.dev/docs/api), [Player](https://www.remotion.dev/docs/player), [renderer](https://www.remotion.dev/docs/renderer), CLI, Studio and official packages. Each public item gets a version, test project, execution mode, editable fields, known differences and cost. Report native, managed, frozen and missing counts separately. Recheck on upgrades. Compare selected frames, glyph bounds, alpha edges, sample alignment, interactive events and failure behavior. Require a passing native or managed exercise for every in-scope item before claiming coverage. Publish exclusions. Review [upstream terms](https://www.remotion.dev/license) before distributing any runtime or code.

## Composition workstation

The composer can start from a blank score, MIDI file, played take or picture markers. Keep three linked representations. A score owns sections, motifs, chords, voices, pitches, rests, ties, dynamics and repeats. A performance owns timing offsets, velocity, articulations, continuous controllers, pedal, tuning, bends and seeded variation. A render plan resolves instruments, sample-timed events, processing and buses. Stable IDs allow a new arrangement to preserve a hand-played phrase. Regenerate only the selected bars and voices.

### Writing and performing

- Share selection, transport and undo across an arrangement view, piano roll, drum sequencer, staff view, chord lane and controller lanes. Support concert and written pitch, tempo and meter changes, tuplets, pickup bars, swing, groove templates, quantization strength and humanization with a repeatable seed.
- Provide step entry, keyboard and MIDI input, count-in, loop takes, punch recording, comping, latency calibration and audio recording. Let users edit a shared pattern or detach one occurrence. Support multitrack MIDI and MusicXML import and export with a loss report for notation, expression and plug-in state.
- Give agents operations for spotting hits, developing motifs, reharmonizing, voicing chords, writing counterlines, orchestrating and fitting endings. Generate several editable candidates. Offer range, voice-leading, breath, bowing and density hints on request. Keep rests and intentional dissonances editable.
- Map musical instructions to patch-specific performance controls. For example, use a violin slur, overlapping notes and expression curves for a connected phrase, then switch to spiccato for short accents. Let a performer override bow changes, vibrato or timing. Flag an unavailable articulation and audition a substitute.

### Instrument library

| Layer | Proposed scope | Acceptance exercise |
| --- | --- | --- |
| Immediate sound | Ship a small original synth, percussion and click. Target all 128 GM melodic programs and mapped drum kits through a redistributable SoundFont and FluidSynth adapter. | Browse by name or family, audition a common phrase, check drum maps, program changes, sustain and note release. Track coverage separately from sound quality. |
| Expressive acoustic packs | Use an SFZ adapter such as sfizz. Cover solo and section strings, winds, brass, piano, harp, guitars, bass, orchestral percussion and choir. Include legato, sustained, short, tremolo and pizzicato patches where available. | Compare a solo violin, quartet and ensemble with the same phrase. Check velocity transitions, repetition, release samples and missing mappings. |
| Additional palettes | Add electric keys, organs, drum machines, pads, leads, sampled textures, erhu, dizi, pipa, guzheng and other regional instruments with appropriate tunings and techniques. | Audition dry and in context. Publish playable ranges, technique demos and memory costs. |
| External instruments and effects | Add isolated CLAP and VST3 hosts, user banks, sampler zones, synthesis presets and multi-output routing. | Recover from a crashed plug-in, relink a bank and reopen on a computer without the plug-in using a frozen stem. |

Index packs by stable ID, version, checksum, family, range, transposition, tuning, articulation, controller map, velocity layers, round robins, dependencies, resource budget and preview. Record engine, sample, preset, demo and rendered-output permissions separately. Provide local import, explicit optional downloads, offline use and substitutions with a preview. Ship only cleared assets. Publish missing programs and packs until acquired and tested.

### Mixer and delivery

Use a low-latency audio worker for live playback. Keep Python on the control side. Share event ordering, routing and automation with the offline renderer. Support per-track inserts, sends, returns, subgroups, pan, solo, mute, sidechains, EQ, dynamics, reverb, delay, limiting, meters and plug-in delay compensation. Connect the score bus to the existing dialogue and effects mix. Handle preroll, held notes, pedal state, release tails and lookahead on seeks and range renders.

Export a stereo master, aligned dry and wet stems, MIDI, notation and a portable session manifest. Save instrument state and editable sources alongside freezes. Test stem reconstruction before nonlinear master processing with returns counted once. Compare live and offline timing, screen for dropouts at several buffer sizes and measure cold load, polyphony, peak memory and render speed. Label nondeterministic plug-ins. Preserve a playable freeze when exact regeneration is unavailable.

## Agent research and implementation decisions

Agents may inspect upstream projects, compare implementations and prototype adapters. Begin with these source locations. Pin the revision actually tested in each decision record.

| Reference | Question to resolve |
| --- | --- |
| [Remotion Sequence](https://github.com/remotion-dev/remotion/blob/d9e394fc688d35288814e18ed7c04a7fd596e373/packages/core/src/Sequence.tsx) | How do nested origin offsets affect a frame requested out of order? Build a three-level fixture. |
| [LMMS Song](https://github.com/LMMS/lmms/blob/fd73d5d585d4513d1f94ce37a3137e330d2e30e2/src/core/Song.cpp) and [DawDreamer RenderEngine](https://github.com/DBraun/DawDreamer/blob/d36abd99bd6d973ab4ada1bf325353595b3f2e11/Source/RenderEngine.cpp) | Compare interactive tempo changes with offline tempo automation. Test the same cue across block sizes. |
| [FluidSynth synth API](https://github.com/FluidSynth/fluidsynth/blob/60c84d7c4027cbf13df4c254fe96d5479a39d7d1/include/fluidsynth/synth.h) and [sfizz API](https://github.com/sfztools/sfizz/blob/950be0df7e98f06ef9e8fbda2e706b3b0024249b/src/sfizz.h) | Compare bank loading, note scheduling within blocks, controller handling and memory use on the same phrase. |
| [MuseScore](https://github.com/musescore/MuseScore) and [OpenSheetMusicDisplay](https://github.com/opensheetmusicdisplay/opensheetmusicdisplay) | Test notation exchange and rendering of transposing parts, tuplets, ties and slurs. |
| [CLAP](https://github.com/free-audio/clap) and [VST3](https://github.com/steinbergmedia/vst3sdk) | Compare host lifecycle, automation, state restoration, latency reporting and process recovery. |

For each choice, publish source paths, version, license constraints, alternatives, reproducible fixture, measurements, platform support and a recommendation to implement independently, depend on a library, use a worker or defer. Distinguish inspected code from executed experiments. Keep third-party code and media out of the repository until redistribution is cleared. Split accepted work into atomic changes with a fixture and a documented fallback.

Expose inventories through `discover`, score and scene selections through `query`, changes through `edit`, optional diagnostics through `inspect` and previews or bounces through `render` and `jobs`. Add Skills for porting a composition, spotting a cue, orchestrating a phrase and revising a locked cut. Each Skill should demonstrate a partial revision and a recovery path.

## The tuning workbench

Use Python functions and a thin CLI under a development namespace. Reuse the existing viewer, Store, planner, render, inspection and MCP jobs. Do not add a review gate to ordinary editing or a new MCP tool per effect.

| Proposed operation | Input and output |
| --- | --- |
| tune case | A project snapshot, selection, source fingerprints, reference, editorial intent and protected objects become a reproducible case. |
| tune sweep | Generate isolated candidate edits and render only changed windows plus context. Deduplicate identical settings. Include the current default and a manually edited reference. |
| tune compare | Synchronized A/B playback, split or wipe, frame stepping, waveform overlays, source-time plots, scopes, subtitle bounds and optional matched monitoring. Hide labels until the vote. |
| tune record | Record A/B/tie/reject-both, reason, manual parameter diff and active correction time. Keep the winning project editable. |
| tune report | Group by material, source session and editor. Show regressing examples, median and upper-tail correction time, discard rates, preview cost and uncertainty. |
| tune promote | Write a reviewed preset, its units and use conditions, a fallback, examples and a change summary. Preserve the preceding version for rollback. |

The minimum useful UI is a shared playhead, two synchronized variants, a small parameter panel and a saveable decision. Start with two seconds of context on each side of the selection. Extend it for long releases or narrative edits. Keep loudness matching on the monitor only. Use the original playback level as well when judging a mix.

## Turn a tutorial into a testable recipe

1. **Select the source.** Prefer a lesson with downloadable project media, a demonstrated before/after and an explanation of when the effect fails. A finished showreel supplies a visual target. It rarely identifies the underlying settings.
2. **Index evidence.** Keep the URL, title, creator, version, in/out times, access conditions and media provenance. For permitted local material, use transcript timestamps to locate instructions and sample the screen around parameter changes. Read the panel, timeline and resulting frames together. Verify OCR against the frame. Label each field observed, inferred or unknown.
3. **Translate intent.** Record input conditions, protected content, target event, operations, units and what the editor listened or looked for. Convert frame counts through the tutorial timebase. Preserve source seconds, normalized position, dB, BPM and color space. Match the response of a proprietary slider by observation when its scale is unknown.
4. **Rebuild a reference.** Reproduce the lesson with the practice material where permitted. Save an independent manual pass on owned footage. Keep external media outside Git unless redistribution is explicitly permitted. Store links and reproducible instructions with the recipe.
5. **Tune in stages.** Freeze the edit and vary one family of controls. Start with a coarse sweep, eliminate obvious failures, then compare the strongest two or three variants. Use measurements to identify timing or level problems. Let blinded editorial comparisons decide taste. Keep dissent and ties.
6. **Test transfer.** Separate development and evaluation sets by shoot, speaker, track and creator before tuning. Adjacent segments of a source stay together. Compare the old preset, new candidate and manual pass on unseen sources. Report results by scene class. If preferences reverse by class, ship named presets or narrow the supported use.
7. **Package the result.** A preset stores numeric defaults and validity conditions. A Skill explains selection, alternatives and repair. A missing control becomes a kernel issue. Model training is optional once repeated human corrections provide enough examples.

### Worked case · audio.duck

The current [mix graph](../src/openscissors/sound.py) uses a fixed sidechain compressor. Preserve that live option. Add an envelope builder producing editable gain keys independent of track gain. The following numbers are trial settings, not settings transcribed from Adobe or measured winners.

```json
{
  "component": "audio.duck",
  "selection": {"voice": "mic", "music": "score"},
  "protect": ["mic", "manual-music-keys"],
  "speech_seconds": [[1.0, 2.2], [2.35, 3.5]],
  "params": {"lead_ms": 100, "attack_ms": 80, "reduction_db": 8, "hold_ms": 250, "release_ms": 600}
}
```

Start the ramp at 0.90 s, reach −8 dB at 0.98 s, bridge the 150 ms speech gap, hold until 3.75 s and return to unity at 4.35 s. At 48 kHz the four boundaries are 43200, 47040, 180000 and 208800 samples. Clamp to available media and flag a missing lead-in. Preserve manual gain changes as a separate layer.

Try reductions of 5, 8 and 11 dB against releases of 300, 600 and 900 ms. Keep the speech regions fixed for this nine-way experiment. Compare a second run with automatic speech regions to isolate detection errors. Include quiet endings, breathing, rapid turn-taking, music with vocals and a deliberate pause. Listen for buried consonants, pumping and loss of musical phrasing. A consistently late onset calls for earlier detection or lead-in. A level jump between words calls for a longer hold or gap merging.

### Six initial calibration targets

| Order | Component | Measure or display | Editorial question |
| --- | --- | --- | --- |
| 1 | audio.duck | Speech regions, gain curve and stems | Are word endings clear without audible pumping? |
| 2 | motion.ramp | Source-time integral, velocity and beat markers | Does the action land on the accent without a visible speed kink? |
| 3 | dissolve.motion | Moving handles, blend curve and both sides of the cut | Do subjects double or endpoints freeze? |
| 4 | captions.bilingual | Glyph widths, reading time, occupied regions and word links | Can viewers read both lines without losing the subject? |
| 5 | dialogue.tighten | Breath regions, speaker turns and removed spans | Does the edit preserve emphasis and room continuity? |
| 6 | color.match | Reference patches, exposure, neutral balance, parade and vectorscope | Does the cut remain coherent while preserving intentional lighting? |

For the first experiment use three tutorial sources per technique where available and a small pilot of six development and six independent evaluation clips. These are planning quantities. Report counts and individual failures, and expand the sample before making general quality claims.

### Two additional tutorial studies

- **Motion.** Choose a lesson with a nested title and visible keyframes. Record the local frame, easing, spring parameters, font metrics and reveal endpoint. Compare the original runtime and native scene at entry, maximum overshoot, settle and exit. Retest with a longer Chinese title and a vertical crop. Keep the corrected baseline and line breaks.
- **Scoring.** Choose an orchestration lesson with a visible piano roll and isolated playback. Transcribe the technique onto an original eight-bar phrase. Compare timing overlap, expression curves and articulation independently while holding the patch constant. Then swap banks and adapt the controller mapping. Listen blind in solo and under dialogue. Record whether the attack hits picture, the bow changes sound plausible and the final release leaves space for speech.

### Reference lessons

- [Blackmagic Design training](https://www.blackmagicdesign.com/products/davinciresolve/training) pairs video training and project downloads for color and Fairlight mixing. Use comparable source and output transforms when evaluating shot matching.
- [Adobe automatic ducking tutorial](https://helpx.adobe.com/si/premiere-pro/how-to/automatic-audio-ducking.html) and [current control reference](https://helpx.adobe.com/premiere/desktop/add-audio-effects/adjust-volume-and-levels/automatically-duck-audio.html) demonstrate editable keys, detection and fade adjustments.
- [Adobe time remapping exercise](https://helpx.adobe.com/ph_fil/premiere-pro/how-to/slow-down-video.html) provides an action-footage exercise for locating speed keys and shaping a ramp. Use the supplied stock sample under its stated practice conditions.

Start with a reproducible comparison of one interview mix and one action cut. In parallel, capture the nested title and the original cue as shared fixtures. Publish the edit decisions, measured differences and unresolved failures with the presets. Keep checks advisory during normal use.

## Implementation status

This section is the living progress tracker. Each entry records what exists
in the repository and where its evidence lives. Dates are completion dates.
Synthetic fixtures are labelled as such; real-media results are kept separate
and are only claimed when recorded here with their source provenance.

### Slice A — Reproduce the friction (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Source manifests, portable projects, selections and reference exports for four briefs | Done | `examples/briefs.py`, `tests/test_briefs.py`; each brief writes `project.osc.json`, `sources.manifest.json`, `portable.osc.json`, `selection.json`, `reference.mp4`. Synthetic sources only. |
| Cold preview, single-edit preview and full-delivery benchmark | Done | `examples/benchmark_iteration.py`, `tests/test_briefs.py`; reports cache hits/misses and ms. Synthetic 320×180 fixture. |
| Exact transition handle shortfalls | Done | `src/openscissors/model.py` (`handle_error`), `tests/test_diagnostics.py`; messages report needed/available/short frames and seconds. |
| Job progress reporting | Done | `src/openscissors/media.py` progress callback and FFmpeg progress parsing; CLI `--progress` JSON lines; MCP `jobs` progress object; `tests/test_progress.py`. |
| Opt-in overwrite | Done | `overwrite=` on render/inspect/view, CLI `--overwrite` on render, preview, inspect, view; `tests/test_overwrite.py`. |
| Cache inventory and dry-run cleanup | Done | `src/openscissors/cache.py`, CLI `gc --dry-run [--durable]`, active-job guard, history protection; `tests/test_cache.py`. |

Real-media results for the four briefs are not collected in this repository
and remain separately labelled when added. Field-note failures are recreated
by the synthetic briefs and by focused tests; remaining workarounds are
addressed in slices B and C below.

### Slice B — Make iteration cheap (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Three disposable variants and saved selections | Done | `Store.branches`, `create_branch`, `branch_commit`, `promote`, `delete` in `src/openscissors/store.py`; persisted `Sequence.selections` and `Select` edit; `branch` CLI and MCP branch/promote/discard actions; `tests/test_branches.py`. Active revision and undo stack stay untouched until promotion. |
| Synchronized before/after compare viewer | Done | `src/openscissors/compare.py`, `compare.html`, CLI `compare`; shared scrub/step/loop with in/out range, side-by-side and wipe modes, monitor audio solo, monitor-only LUFS gain matching, blind randomized ordering with hidden labels, decision JSON; `tests/test_compare.py`. Commit `cbec0d5`. |
| Segmented hybrid renderer and fallback | Done | `src/openscissors/segmented.py`, `media.render(segmented=...)`, CLI `--segmented/--no-segmented`; partition at clip visibility and transition boundaries, native spans through FFmpeg cuts, remaining spans through the frame compositor, one continuous audio graph, captions burned downstream on the final graph, atomic publish; explicit preview forces the regular preview cache fallback; `tests/test_segmented.py`. Compares cuts, fractional 30000/1001 partial windows and transition+caption projects against the full compositor. |
| Cache change cost report | Done | `src/openscissors/cost.py`, `video.region_spec`, CLI `cost BEFORE AFTER`; compares content-addressed 2 s regions, caption cue spans and audio inputs. A one-caption change reports a 12-frame caption span, zero changed video frames, all 2 preview regions/96 frames reused as cache hits, and `requires_encode: true` (`tests/test_cost.py`). |
| Segmented benchmark: frames, offsets, images, throughput | Done | `examples/benchmark_segmented.py`, `tests/test_segmented.py`; synthetic 96-frame mixed cut (320×180, 24 fps): frame counts match 96/96, mean absolute image difference 0.33 levels (max 2), audio lag 0 samples and 0.0 PCM difference. Measured throughput: full compositor ~418 fps vs segmented ~233 fps on trivial solid-colour sources because the synthetic case pays fixed FFmpeg process and FFV1 intermediate overhead; the script reports per-run numbers for real projects. |

Synthetic measurements only; real-media throughput and image differences remain
to be collected and labelled separately.

### Slice C — Remove promo workarounds (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Native stills, solids, cards and reusable RGBA buffers | Done | `Asset.kind` media/image/solid/card with embedded solid and card definitions in `src/openscissors/effects.py`; Pillow probing with EXIF transpose and animated-image rejection in `src/openscissors/media.py`; normalized card rasterizer and content-keyed LRU RGBA buffers in `src/openscissors/layers.py`; manifest, portable, verify, library, cache and server paths handle embedded assets (`tests/test_native_layers.py`). Commit `47548fe`. |
| Aspect-independent cards and reframing | Done | The same card asset rasterizes at 160×90 and 90×160 without rebaking; raster signatures are aspect-specific and buffer reuse is verified by identity (`tests/test_native_layers.py::test_solid_and_card_render_and_cache_buffers_are_reusable`). |
| Rounded PiP, drop shadows and layer blur | Done | `Picture.corner_radius`, `Picture.drop_shadow` (`Shadow`) and `Picture.blur` in `src/openscissors/effects.py`; rounded alpha mask applied in source space, premultiplied canvas-space Gaussian blur, shifted/blurred alpha shadow composited beneath the layer in `src/openscissors/composite.py`; inset fast path disabled when polish is present (`tests/test_picture_polish.py`). Commit `9a0c5af`. |
| Eased and feathered transitions | Done | `Transition.ease` reuses `animation.Ease` (including Bezier and Spring) and `Transition.feather` softens wipe/push edges in canvas-space with exact endpoints in `src/openscissors/composite.py` and `video.compose`; `tests/test_transitions_advanced.py` verifies smooth easing, soft wipe/push seams and hard-wipe regression. |
| Sequence-level transitions between explicit layer groups | Done | `GroupTransition` on `Sequence.transitions` (`src/openscissors/model.py`) and `GroupTransitionEdit` (`group_transition`) in `src/openscissors/edit.py`; validation checks cut bounds, track membership, overlapping windows, crossing non-member layers, clip-transition overlap and exact outgoing/incoming handle shortfalls; `video.compose` builds outgoing/incoming group frames from anchor clips at `at-1`/`at`, applies eased/feathered transitions and adds group cache keys; native/segmented renderers treat group windows as software spans (`tests/test_transitions_advanced.py`, `tests/test_segmented.py`). A four-track grid crossfades to the next shot on V1 while V1's new clip keeps its original start and V2–V4 are untouched. |



### Slice D — Share observations and editable controls (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Source observations, imports, local analysis and timeline mapping | Done | `Observation`, `Project.observations` and `ProtectedRange` in `src/openscissors/model.py`; `ObservationEdit` and `AnalysisEdit` in `src/openscissors/edit.py`; JSON/SRT/VTT import and fingerprint/settings cache under `.osc/analysis` in `src/openscissors/analysis.py`; local speech VAD, spectral-flux onsets, beat-grid BPM/phase fit and PyAV shot-cut detection; stale-fingerprint query, manual-correction preservation across reruns, exact source-to-timeline mapping through repeated/reversed/retimed clips and ambiguity resolution in `src/openscissors/observations.py`; `observe import/query` and `analyze` CLI plus MCP `query` observations/analysis (`tests/test_observations.py`). Commit `9e00b9b`. |
| Sample-timed editable gain envelopes | Done | `GainKey`, `Mix.gain_keys` on clips, tracks and master, `sample_boundaries`, `gain_db_at` and `duck_envelope` (`DuckEnvelope`) in `src/openscissors/sound.py`; piecewise-linear dB envelopes quantize to absolute samples and render through one `aevalsrc` + `amultiply` node per bus while manual `gain_db` stays a separate filter layer; overlapping ducks merge by strongest reduction and media-edge clamping reports missing lead-in; the worked speech case produces keys at 0.90/0.98/3.75/4.35 s and sample boundaries 43200/47040/180000/208800 (`tests/test_gain_envelope.py`). |
| Protected ranges and linked range edits | Done | `Protect` (`protect`) and `RangeEdit` (`range`, `extract`/`lift`) in `src/openscissors/edit.py`; range extraction slices surviving clip pieces with exact source time, stable piece IDs and synchronized ripple across selected tracks; protected range coverage snapshots reject direct overlap as well as destructive clip edits, ripple shifts and linked track movements while leaving scoped other tracks editable; JSON schema round-trips through the shared batch interface (`tests/test_protected_ranges.py`). |
| Resumable scale-aware region tracking | Done | `Key` mask_w/mask_h channels with positive normalized bounds in `src/openscissors/effects.py` and animated mask dimensions in `src/openscissors/composite.py`; `track_region` in `src/openscissors/tracking.py` supports `uniform`, `center` and HSV histogram-backprojection weighting, RANSAC similarity scale estimation via `estimateAffinePartial2D`, multiple `--resume-at FRAME [X Y W H]` anchors that skip occlusion gaps, per-segment/resume metadata with compatible `lost_at`, and replacement of all mask_ keys in the tracked range; CLI and MCP expose weighting, scale, step and resume anchors (`tests/test_tracking_robustness.py`, `tests/test_media.py`). |

### Slice E — Prove components (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Minimal typed registry, frozen package format and declarative discovery | Done | `src/openscissors/components.py` (`Manifest`, `Registry`, `inspect_package`, `RegistryEntry`, `ComponentPlan`), `COMPONENTS.md`; bundled, `<root>/.osc/components` and search-path packages; manifest/preset/example/Skill reads never import package Python, and params/builder modules load lazily only for schema or build with isolated module cache/path guards; static preset packages supported (`tests/test_components.py`). Package format v1 frozen 2026-12-19. |
| Selection resolution, observations and proposal contract | Done | `BuildContext` (`tracks`/`track`/`track_for_role`/`clips`/`observations`/`token`/`own`/`current`/`original`/`existing_paths`/`existing_under`), selection shorthand roles, duplicate/role/occurrence validation, observation occurrence ambiguity errors, strict `Params` JSON schema on demand, `TaskRequest`/`InspectionHint`/`Proposal` validation and `handle_availability` in `src/openscissors/components.py` and `src/openscissors/model.py` (`tests/test_components.py`, `tests/test_component_surfaces.py`). |
| Field ownership, manual-edit preservation and component actions | Done | `OwnedField` and `ComponentInstance` in `src/openscissors/model.py`; slash paths with id/name selectors; apply/update/reapply/reset/detach/delete; manual current-vs-generated detection; reset path/prefix/`*`/all; delete restores unmodified fields/objects while preserving modified fields, referenced styles/clips and missing-parent cases; detach drops bookkeeping only; atomic `Store.commit_component`, no-op revision preservation, dry-run and expected-revision conflicts; override reports and live instance inspection (`src/openscissors/components.py`, `src/openscissors/store.py`, `tests/test_component_packages.py`, `tests/test_component_surfaces.py`). |
| Brand and style tokens with STUDIO.md precedence | Done | Token layers builtin manifest < preset < `STUDIO.md` < instance overrides; JSON/YAML-like front-matter/TOML/Markdown parsers with backtick unwrapping; caption color/font aliases and explicit secondary brand precedence (`src/openscissors/components.py`, `tests/test_components.py`, `tests/test_component_packages.py`). |
| CLI and MCP component surfaces | Done | CLI `components list/show/schema/skill/apply/update/reapply/reset/detach/delete` with selection flags, dry-run and expected revisions; MCP `discover` component intent/detail, `query` components/handles/instances-overrides, `edit` component actions, preserving exactly the six MCP tools (`discover`, `query`, `edit`, `inspect`, `render`, `jobs`); real stdio MCP and CLI tests (`src/openscissors/cli.py`, `src/openscissors/server.py`, `tests/test_component_surfaces.py`). |
| Core editing support for components | Done | Linear-light transition mixing with cached sRGB transfer tables and `Transition.blend="linear_light"` alias (`src/openscissors/composite.py`, `src/openscissors/effects.py`); `RetimeSegment`/`RetimeSegments` sibling replacement, optional ripple, property preservation and exact integral validation (`src/openscissors/edit.py`); `tests/test_component_core_edits.py`. |
| Six reference components with presets, examples, Skills, fallbacks and inspection hints | Done | Bundled packages under `src/openscissors/packages/` for `audio.duck`, `dialogue.tighten`, `dissolve.motion`, `motion.ramp`, `color.match`, `captions.bilingual`, each with `component.toml`, typed `params.py`, `build.py`, `presets/*.json`, `examples/*.json` and `SKILL.md`; tests cover example expected metadata, preset schemas, ownership flows, protected-range/handle fallbacks, missing translation/font/glyph behavior, media decode and multi-target matching (`tests/test_component_packages.py`); documentation in `COMPONENTS.md`. |

Synthetic fixtures and examples establish component behavior, ownership,
round-trips and fallback handling. The exit criterion's held-out real-footage
comparison has not yet been collected; no real-media quality or preference
claim is made here, and that evaluation remains pending alongside the Slice F
catalog expansion. Known limit: `dialogue.tighten` emits a destructive linked
`RangeEdit` record and owns no reversible fields, so undo—not component
delete—restores extracted frames.

### Slice F — Expand the catalog (complete, 2026-12-19)

The full M4 catalog, workflow Skills, brand packs and reproducible four-brief
workflow examples are implemented. Color variants do not count toward the
48-component target.

| Item | Status | Evidence |
| --- | --- | --- |
| Optional local ASR adapters | Done | `src/openscissors/providers.py` (`transcribe_analysis`) with explicit `whisper-cli` (whisper.cpp) and `whisper` (OpenAI Whisper CLI) adapters, mono 16 kHz FFmpeg extraction, segment/word JSON parsing, executable/model discovery without execution, reduced subprocess environment, timeout, fingerprint/settings cache under `.osc/analysis`, CLI `analyze --kind words` and MCP `query` analysis options; `tests/test_providers.py`. Real model transcription is environment-dependent and not claimed by synthetic adapter tests. |
| Speaker attribution | Done | Built-in deterministic `speaker-cluster` provider (`diarize_analysis`) over word spans, speech spans or local VAD, spectral features and silhouette-selected k-means with fixed-count option, merged speaker turns as `speech` observations and cached results; `tests/test_providers.py` verifies two alternating synthetic tones are attributed consistently. Neural diarization and real overlapping-speech evaluation are not claimed. |
| Visual retrieval and transcript search | Done | `src/openscissors/search.py` local HSV-histogram + DCT perceptual-hash frame descriptor index under `.osc/search`, project-local image queries, phrase/token transcript search, source context, handles and exact timeline occurrences through clip time maps; CLI `search index/query`, MCP `query` kind `search`; `tests/test_providers.py`. Handcrafted local descriptors do not provide semantic image understanding. |
| Dialogue catalog family | Done | Bundled packages `dialogue.pause_compress`, `dialogue.alternate_take`, `dialogue.j_cut`, `dialogue.l_cut` and `dialogue.room_tone_bridge` with typed params, presets, examples and Skills; shared ownership/audio/overlay helpers in `src/openscissors/component_support.py`; push transition `motion_blur` in `src/openscissors/effects.py` and `src/openscissors/composite.py`; tests cover examples, preset schemas, ownership restore/override/reset, handle/protected/marker fallbacks, explicit failures and quietest source-window decoding (`tests/test_catalog_dialogue.py`, `tests/test_catalog_core.py`). |
| Rhythm catalog family | Done | Bundled packages `rhythm.action_match`, `rhythm.beat_montage`, `rhythm.subject_follow`, `rhythm.stabilize_crop` and `rhythm.still_push_pull` with typed params, presets, examples and Skills; shared track-point parsing/smoothing and auto-tracking helpers plus clip-field ownership refinement in `src/openscissors/component_support.py`; track cleanup guards preserve manually edited clips in `src/openscissors/components.py`; tests cover example metadata, preset schemas, ownership update/delete/restore, protected/locked/handle/low-motion fallbacks, beat observations, referenced/auto tracking and validation failures (`tests/test_catalog_rhythm.py`). |

### Tuning workbench (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Reproducible tuning cases, sweeps, comparisons, recordings, reports and promotion | Done | `src/openscissors/tune.py` implements case snapshots with source fingerprints/reference/intent/protected objects, isolated deduplicated sweeps rendering changed windows plus context, overlay-rich blind comparisons reusing the synchronized viewer (waveforms, source-time plots, scopes, subtitle bounds), A/B/tie/reject recordings preserving editable winning projects, grouped correction-time/discard/preview-cost/uncertainty reports, and versioned preset promotion with units, use conditions, fallback, examples, change summary, history rollback and manifest validation; CLI `tune case/sweep/compare/record/report/promote`; `TUNING.md`; `tests/test_tune.py`. |

### Slice F catalog, workflow Skills, brand packs and example projects

The 48-component catalog is complete across the six reference components and
eight families. Reproducible end-to-end workflow example projects remain in
progress and are tracked below.

| Item | Status | Evidence |
| --- | --- | --- |
| Remaining catalog families to 48 components | Done | Six reference components plus five new family packages each for transitions, color/texture, audio, captions and six each for motion graphics and multiview: `src/openscissors/packages/` now contains 48 typed component packages with manifests, strict params, presets, examples and Skills; `tests/test_catalog_transitions.py`, `test_catalog_color.py`, `test_catalog_audio.py`, `test_catalog_captions.py`, `test_catalog_graphics.py`, `test_catalog_multiview.py` plus generic package/surface suites. Synthetic fixtures only; no real-footage quality claim. |
| Catalog evidence and failure-mode index | Done | `CATALOG.md` indexes all 48 components by family with default behavior, presets, explicit fallback/failure modes, package examples and Skill paths, plus family test evidence and synthetic-fixture scope; `tests/test_skills_brands.py` and family catalog tests keep the package inventory at 48. |
| Bundled workflow, craft and task Skills | Done | `src/openscissors/skills.py` + `src/openscissors/skills/`: base, interview, promo, music, lecture, research workflows, four craft guides and porting-composition/spotting-cue/orchestrating-phrase/revising-locked-cut task Skills; CLI `skills list/show`, MCP `discover(skill=...)`, `tests/test_skills_brands.py`, `SKILLS.md`. |
| Brand packs and STUDIO.md precedence | Done | `src/openscissors/brands.py` + four bundled packs (editorial, broadcast, cinematic, academic) with palette/type/safe/layout/audio tokens, local `.osc/brands` overrides, `brand.pack` layer precedence between presets and explicit STUDIO tokens, CLI `brands list/show`, MCP `discover(brand=...)`, `tests/test_skills_brands.py`, `SKILLS.md`. |
| Reproducible four-workflow example projects | Done | `examples/deliver_briefs.py`, `tests/test_workflow_examples.py`, `WORKFLOWS.md`: all four synthetic briefs (interview/editorial, promo/cinematic, lecture/academic, research/broadcast) author observations, apply the real component stacks through `Store.commit_component`, resolve brand tokens from `STUDIO.md`, exercise override/update/reapply/reset evidence, record fallbacks and render selected-range software previews; reports are deterministic and labelled synthetic. 6 tests passed with `tests/test_briefs.py`. |

### Slice G — Workstation delivery (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Opt-in live preview, local collaboration and managed color | Done | `src/openscissors/live.py` (loopback-only stdlib HTTP/SSE server over the existing planner/renderer with revision hot reload, range previews, frames/thumbnails, stale-preview invalidation, cache stats and security guards), `src/openscissors/collab.py` (single-host serialized session with durable JSONL replay, presence, optimistic submission, rebase/conflict/proposal resolution, advisory locks composing with protected ranges, owner-coordinated undo/redo and branch preservation), `src/openscissors/color_management.py` (explicit managed input/working/display transforms compiled to deterministic legal `.cube` LUTs through the existing `grade.lut` renderer stage, metadata inspection without auto-transform, clipping/warning diagnostics and verification helpers), CLI `live` wired in `src/openscissors/cli.py`; `LIVE.md`; `tests/test_live.py`, `tests/test_collab.py`, `tests/test_color_management.py` (33 passed, plus full CLI dispatch test). |
| NLE interchange, relinkable delivery, render workers, embeddable player and release packaging | Done | `src/openscissors/interchange.py` (CMX3600 EDL, FCPXML 1.9 and OpenTimelineIO JSON export/import/roundtrip with exact rational time, independent fixture validation, optional exact extension round trips and machine-readable loss reports), `src/openscissors/delivery.py` (deterministic content-addressed/relinkable directory and archive bundles, proxies/offline stubs, checksums, tamper and traversal guards, selection/preview manifests), `src/openscissors/workers.py` (frame-aligned chunk planning around transitions, persisted lease/retry/cancel protocol, local worker with fingerprinted cache, FFmpeg assembly and joined-vs-continuous comparison, cloud adapter contract and deterministic in-memory adapter), `src/openscissors/player.py` (self-contained offline HTML/JS/CSS preview package with `OpenScissorsPlayer.create`/state machine and validation), `src/openscissors/packaging.py` (completeness checks, deterministic directory/archive/wheel release artifacts, launchers and smoke verification), CLI `interchange`/`delivery`/`worker`/`player`/`release` wired in `src/openscissors/cli.py` and inventories exposed through MCP `discover`; `DELIVERY.md`; `tests/test_interchange.py`, `test_delivery.py`, `test_workers.py`, `test_player.py`, `test_packaging.py` (114 passed; real synthetic join comparison at 24 fps and 30000/1001 measured frame count/MAE/audio lag/RMS/correlation in `test_workers.py`). |

### Motion authoring and Remotion coverage (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| Native scene schema, authoring, evaluation and rendering | Done | `src/openscissors/scene/` provides the strict versioned scene schema (`schema.py`), Python authoring builders (`builders.py`), deterministic easing/springs/tracks/noise (`anim.py`), frame evaluator with nested sequences, clipping, series, loops, freeze, trims, time remap, transitions, simulations and preroll/checkpoints (`evaluate.py`), software rasterizer (`raster.py`), planner/compositor compile with content-addressed media (`compile.py`), still/frames/overlay/audio/video rendering and cancellation (`render.py`), property inspection/validation/patching (`patch.py`) and media helpers; TypeScript SDK and parity fixture in `sdk/`; CLI `motion scene ...` and legacy `motion init/list/bake` preserved; 15 deterministic tests in `tests/test_motion_native.py`; `MOTION_NATIVE.md`; `DECISIONS.md` record 1. |
| Remotion 4.0.549 inventory, translation, trust and compatibility worker | Done | `src/openscissors/scene/remotion_inventory.json` tracks 73 public items with 54 native, 9 managed, 5 frozen and 5 missing counts, per-item mode, evidence test refs, editable boundaries and exclusions; `remotion.py`/`remotion_translate.py` provide runtime diagnostics, explicit install planning, trust/fingerprints, static TSX translation with conversion reports, isolated worker protocol and sandboxing, extension boundaries and durable frozen fallbacks; 9 tests in `tests/test_remotion_coverage.py` include AST evidence validation and Node/bubblewrap stub checks; `REMOTION_COVERAGE.md`; `DECISIONS.md` record 1. |
| Studio, player, deployment and agent surfaces | Done | `studio.py` (browser/inspector/timeline/hot reload/thumbnails/embed), `sdk/player.js` (dependency-free runtime/DOM wrapper, two independent players), `deploy.py` (chunk jobs, local/HTTP queue adapters, retries, pixel-equal joins against continuous render, bundles), scene render/compile/chunked/bundle CLI, and six-tool MCP surfaces (`discover`, `query` scenes/remotion, `edit` scene_patch, `inspect` scene/remotion, `render` scene/remotion with untrusted-project rejection); `tests/test_mcp_motion_scoring.py`. |
| Authorization, migration, packaged assets and decision records | Done | `SceneRegistry` resolves project-local scenes, rejects path escapes and hashes/invalidates migrated documents; `pyproject.toml` packages scene assets/SDK and `src/openscissors/packaging.py` verifies them; `DECISIONS.md` pins Remotion `v4.0.549` (`d9e394fc...`) and separates inspected source from executed synthetic fixtures. |

### Scoring, composition and instrument ecosystem (complete, 2026-12-19)

| Item | Status | Evidence |
| --- | --- | --- |
| One clock, score, performance, locks, reflow and composition session | Done | `src/openscissors/scoring/` provides strict records (`models.py`), exact rational `MusicalClock` with meter/tempo maps, ramps, pickup bars and NTSC rounding (`clock.py`), authored/observed beats (`beats.py`), lock conflicts and reflow candidates (`reflow.py`), shared workstation selection/transport/undo/conversion/regeneration (`session.py`), seeded performance generation (`performance.py`), composition spotting/motifs/reharmonization/voicing/counterlines/orchestration/ending/hints (`compose.py`), executable acceptance evidence (`one_clock.py`) and five original exercises (`exercises.py`); 16-bar acceptance confirms bar 9 at frame 480/sample 768000 and moved hit at frame 492/sample 787200 with fixed endpoint 1536000; `SCORING.md`; `DECISIONS.md` record 2. |
| Instruments, synthesis, tuning, adapters and interchange | Done | `instruments.py` exposes 161 index entries (25 built-in original instruments, 128 GM program metadata slots, 8 GM drum-kit slots) with separate engine/sample/preset/demo/output permissions, SFZ parsing/import, pack scanning with path safety, explicit missing/blocked diagnostics, preview/audition, declared substitutions and SoundFont/sfizz protocol adapters; `synth.py` implements deterministic pitched/percussion/click synthesis with tuning, articulation, controllers, vibrato, bend, expression, pedal and polyphony/seek state; `midi.py` and `musicxml.py` import/export common constructs with source ticks and structured loss reports; synthetic fixtures only, no bundled banks/binaries; `DECISIONS.md` records 3–5. |
| Mixing, rendering, delivery, audio worker and agent surfaces | Done | `mixer.py` (inserts, EQ, dynamics, reverb/delay, sends/returns, subgroups, sidechains, PDC, solo/mute, meters and stem reconstruction), `render.py` (render plans, events, sample-accurate synthesis/mixing, preroll/held-note/pedal/tail seek state, frozen fallbacks, stereo master/stems, delivery manifest with MIDI/MusicXML and session manifest), `audio_io.py` (PCM24 WAV/FFmpeg FLAC), `audio_worker.py` (bounded blocks, seek metrics, lookahead/prebuffer, deterministic labels); block sizes 64–1024 match direct render to a measured 4.3e-14 max absolute difference; CLI `scoring` and six-tool MCP surfaces (`discover`, `query` score/instruments, `edit` score_patch, `inspect` score, `render` score); 41 tests in `tests/test_scoring*.py` plus `tests/test_mcp_motion_scoring.py`; `SCORING.md`; `DECISIONS.md` records 2–5. |

### Remaining roadmap work

Slices A–G, the tuning workbench, catalog expansion, workflow examples,
documentation and decision records are complete in this checkout; remaining
external validation that depends on licensed assets, real footage, third-party
binaries or human listening is listed as honest limitations in the linked
documents rather than claimed as done.
