# OpenScissors development roadmap

**Proposal based on main at b7f8139.** This is an implementation order, with exit criteria instead of dates. [Field notes](IMPROVEMENTS.md) describe the production problems. [M4](M4.md) defines the component inventory. This roadmap changes the order in which we tackle them. All commands prefixed with `tune` below are proposals.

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

The current [mix graph](src/openscissors/sound.py) uses a fixed sidechain compressor. Preserve that live option. Add an envelope builder producing editable gain keys independent of track gain. The following numbers are trial settings, not settings transcribed from Adobe or measured winners.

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

### Reference lessons

- [Blackmagic Design training](https://www.blackmagicdesign.com/products/davinciresolve/training) pairs video training and project downloads for color and Fairlight mixing. Use comparable source and output transforms when evaluating shot matching.
- [Adobe automatic ducking tutorial](https://helpx.adobe.com/si/premiere-pro/how-to/automatic-audio-ducking.html) and [current control reference](https://helpx.adobe.com/premiere/desktop/add-audio-effects/adjust-volume-and-levels/automatically-duck-audio.html) demonstrate editable keys, detection and fade adjustments.
- [Adobe time remapping exercise](https://helpx.adobe.com/ph_fil/premiere-pro/how-to/slow-down-video.html) provides an action-footage exercise for locating speed keys and shaping a ramp. Use the supplied stock sample under its stated practice conditions.

The first deliverable is a reproducible comparison of one interview mix and one action cut. Publish the edit decisions, measured differences and unresolved failures with the presets. Keep checks advisory during normal use.
