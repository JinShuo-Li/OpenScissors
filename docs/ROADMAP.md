# OpenScissors roadmap · From first cut to final revision

**Active plan · baseline [aa6e6dc](https://github.com/JinShuo-Li/OpenScissors/commit/aa6e6dc7909c5971f1d9d5b683a491b31d01178095be1c9c31fc86a93c6b1006).** Work advances on demonstrated results, without calendar deadlines. The [A–G roadmap](ROADMAP-v1.md) records the prototype phase. Its unresolved validation work carries forward here. Keep the [session log](PROGRESS.md) short and link to evidence from this page.

## What editing Waterline taught us

[Waterline](../examples/waterline.py) is a useful revision benchmark. The 32-second cut combines a 30 fps aerial film, a three-panel sequence, a 75 BPM piano and harp score, a local picture repair and hand-drawn [title lettering](../examples/waterline.svg). The original film already had professional photography and editing. A second benchmark must start with unsorted rushes.

| What happened during the edit | Product decision |
| --- | --- |
| Choosing shots required separate contact sheets, timestamps and manual source-frame arithmetic. | Make source browsing and source-to-timeline lookup available to both the editor and the agent. |
| A location caption was burned into the trees. A feathered copy of adjacent foliage worked, but the first attempt exposed a few letters during the fade. | Make a repair an editable layer. Show the entire affected interval with handles, including the disappearance of the text. |
| A title revision involved drawing SVG paths, rasterizing externally, finding fonts and rendering the whole film again. | Keep vector masters linked, make type replaceable and reuse unchanged picture and sound. |
| The example expects a fresh folder, regenerates music on build and explicitly passes `segmented=False`. | Separate creating a project from revising it. Measure before changing renderer defaults. |
| The project depended on an external film and local fonts. Reopening required manual packaging. | A recipient needs a precise, actionable relink report and an offline path. |
| The original duet rendered locally. The instrument index also lists many sounds that need external banks. | Let the user hear the actual patch, see substitutions and preserve a playable freeze. |

**First release exercise.** A reviewer opens a saved cut, marks the incorrect caption, approves a repair, changes the opening and closing lettering and exports a second version. A fresh agent must complete the same work through public interfaces without reading implementation files, reconstructing the project or writing a one-off renderer. A human can interrupt, adjust a key and resume. Keep checks advisory in ordinary editing. Run the stricter comparisons below in development.

## Work board and parallel execution

All entries below are **open** at this baseline. Change a row to active, blocked, partial or done as work lands. Each completed row links to a commit, reproducible command and observed result. Record external dependencies and remaining failures separately. Never infer product readiness from the number of files, registered components or passing fixture tests.

| ID | Deliverable | Start condition | Status |
| --- | --- | --- | --- |
| R0 | Reproducible installation and failure triage | Now | Done (Linux host; Windows CI configured, not executed): queue atomicity/claims/recovery ([3f865a3](https://github.com/JinShuo-Li/OpenScissors/commit/3f865a3f4457ea9d8ba451942c21acd50b510cf6582efb776e9d0ebecc68271f), `tests/test_queue_publication.py`, 100-job stress), sandbox capability/enforcement split ([0c8d38e](https://github.com/JinShuo-Li/OpenScissors/commit/0c8d38e2d5af21aebbab6fbf79751ccc1d6fadb6e27a25fa20d2121019e51a22), `tests/test_remotion_isolation.py`), clean install 16/16 ([1b03dc8](https://github.com/JinShuo-Li/OpenScissors/commit/1b03dc8ac900955ac3720bcb4f2ac18f8925b3ac2df6632f1ada9cc1c27cf37a), `examples/verify_install.py`, [CI.md](CI.md), `.github/workflows/ci.yml`). |
| R1 | Revision fixtures and cost baseline | Now | Done (synthetic fixture; real film external by fingerprint): [50dd159](https://github.com/JinShuo-Li/OpenScissors/commit/50dd159), `examples/revision_fixture.py`, `examples/benchmark_revision.py`, `tests/test_revision_fixture.py` (7 tests), [REVISION.md](REVISION.md). 960-frame / 1,536,000-sample invariants, five revisions, 20 warm samples p50/p95, reuse on/off, pre-encode/PCM checks and undo/redo evidence recorded. Re-run after R2 lands to refresh warm-reuse numbers. |
| R2 | Incremental preview and safe delivery reuse | Prototype now, measure against R1 | Done (synthetic fixture; targets met on declared host; real-media and non-H.264 transcode not claimed): [395c78f](https://github.com/JinShuo-Li/OpenScissors/commit/395c78f), `docs/PREVIEW.md`, `examples/benchmark_incremental.py`, `tests/test_incremental_preview.py` + `tests/test_segment_reuse.py` (related suites 24 passed). Six dependency classes and content/factor keys with engine version, cache miss reasons, range preview, `cost` reuse/miss explanations, safe segment reuse with codec/keyframe/timebase/audio/effect/caption checks and structured full-render reasons; `PreviewService` cancellation/staleness; CLI/MCP `cost` query and opt-in `--segment-cache` (defaults unchanged). Measured: warm 720p proxy seek p95 2.89 ms (<250 ms), changed 2 s loop p95 669.37 ms (<2 s), warm title revision speedup p50 3.08×/p95 3.14× (13 segments, 11 reused, 2 encoded, cached audio mix reused). Transitions crossing split boundaries conservatively fall back to full render. |
| R3 | Agent editing, repair and type tools | Now, use R1 for acceptance | Open |
| R4 | Browser review desk | Prototype now, integrate R2 and R3 | Open |
| R5 | Native motion authoring and real Remotion compatibility | Now, share isolation fixes with R0 | Open |
| R6 | Playable instruments and score editing | Now | Done (original fixtures plus host-measured real FluidSynth 2.3.4 on an original self-authored SF2; no licensed acoustic bank, sfizz binary or human listening): [e844dc7](https://github.com/JinShuo-Li/OpenScissors/commit/e844dc72a0198809aa4d698678c20b95d98134c707f7aa70276786b691289132), `docs/SCORING.md`, `examples/score_revision.py`, `tests/test_scoring_workflow.py` (5 tests; scoring suites 46 passed). Audition classification (factory/installed/missing/substitute), piano roll/meter/tempo/notation/control lanes, hand-played phrase preservation, hit refit with lock conflicts, DSP-proxy listening comparisons with human ballot protocol, aligned stems/MIDI/MusicXML/loss report/freeze reopen (`frozen_master`/`frozen_tracks`/`rebuilt_fallback`). Real acoustic banks, sfizz binary, audio device/CLAP/VST3 and human blind votes remain external. |
| R6a | [Style cues, sound effects and timed voice-over](SCORING.md#sound-palette) | R6 | Implemented for local rendering. [CLI](../tests/test_studio_commands.py) and [MCP](../tests/test_mcp_motion_scoring.py) exercises cover the public paths. Human listening and real speech calibration remain open. |
| R7 | Rushes, reference lessons and preset calibration | Now, reuse R3 and R4 as available | Done (synthetic shoot and calibration; human votes, correction timings, real footage and third-party tutorials blocked/uncollected): [376330a](https://github.com/JinShuo-Li/OpenScissors/commit/376330a), `docs/RUSHES.md`, `docs/LESSONS.md`, `docs/CATALOG_EVIDENCE.md`, `examples/rushes.py`, `examples/rushes_cut.py`, `examples/tune_calibration.py`, `examples/catalog_evidence.py`, tests (10 passed with `test_tune`). 17 rushes (11 usable/6 unusable/1 repair), 7 selected/10 excluded with reasons; first cut 11 corrections → revised 0 corrections, 0 meaning errors, audio covered, 0 artifact pixels, byte-identical revised/reference render (3.28 s scripted time-to-acceptable-revision); calibration 4 cases/12 blind comparisons/24 deterministic proxy-policy decisions split by shoot/speaker/creator with disagreements and regressions preserved, real preset promotion with rollback history and failure probe; 48 components, 49 examples, 166 recipes with schema/synthetic vs real-media/editorial evidence separated (165 complete, 1 deterministic component failure recorded). WebSearch unavailable and third-party pages blocked; only Apple guide pages inspected; `--speaker` tuning metadata added. |
| R8 | Portable handoff, packaging and release evidence | Start relink tests now, finish after integration | Done (local Linux host; real independent NLE/OTIO editor external): [0706247](https://github.com/JinShuo-Li/OpenScissors/commit/0706247e610a9c67a75b237ff60fdc6e14707823e1081047e28a9bfcee8ae5e4), `docs/HANDOFF.md`, `examples/handoff.py`, `tests/test_handoff.py` + `tests/test_portable_release.py` (11 tests), CLI `handoff` registered. Manifest/preflight/include-reference-freeze policies/checksum relink/reseal/license notices/redaction/rebuild recipe/preview/package archive, installed-wheel release in a path with spaces and Unicode, font/bank removal, original-film relink, closing-credit revision render, mixed-rate and vertical exports, EDL/FCPXML/OTIO loss audit with honest external-editor absence. Measured example run 6.15s. Windows CI and real NLE/cross-machine transfer remain external. |

**Parallel work is the default.** At kickoff and after each merge, dispatch subagents whenever concurrent work can reduce elapsed time. Keep available workers busy with independent implementation, fixture creation, profiling, review or reproduction. Split a large row when ownership is separable. Do not make one worker wait for an unrelated row. When slots are limited, prioritize the revision path R0–R4 and start independent motion, audio and footage work as capacity opens.

| Initial owner | Writable scope | First useful output |
| --- | --- | --- |
| Integrator | Shared schemas, CLI/MCP registrations, dependencies, shared docs and main | Freeze minimal request/response examples, run the baseline, integrate and resolve conflicts. |
| Reliability | Queue code and queue tests, runtime diagnostics shared by agreement with R5 | Reproduce a partial result read and document the isolation matrix. |
| Rendering | Planner, cache and segmented renderer | Trace a one-title edit, including repeated work and cache misses. |
| Editorial tools | Repair, typography and selection modules | Produce an editable patch and title swap against a synthetic clip. |
| Review UI | Browser assets, preview integration and interaction tests | Scrub a real saved cut and make a time-bound annotation. |
| Motion | Scene authoring, translator, SDK and parity fixtures | Compare a nested scene against a pinned real runtime where available. |
| Music | Scoring, instrument adapters and audio fixtures | Audition and bounce a phrase, then reopen it without the bank. |
| Independent QA | Benchmarks, original fixtures, hosted test jobs and editorial trials | Build the rights-safe R1 fixture and test a clean installation. |

Give each worker a base SHA, explicit file ownership, acceptance test and return format. Use separate worktrees or branches when available. With a shared checkout, enforce disjoint paths and stage only owned files. Designate one writer for integration files. Workers send atomic commits or scoped patches, verification commands, measured results and unresolved limitations. Push commits to GitHub as they land. The integrator owns merges into main, tests the combined result and updates the board. Reassign finished workers immediately. If subagents are unavailable, record that constraint and continue locally.

## R0 · Establish a trustworthy baseline

- Install from a clean checkout and a built wheel outside the source tree. Exercise CLI discovery, MCP stdio, packaged assets, FFmpeg, fonts and a short render. Test Linux and Windows first. Record versions and the exact environment for each result.
- During the initial demo run, 574 of 581 tests passed on the first full run. Three MCP failures cleared after editable installation and targeted reruns. Four failures persisted in that environment. Reproduce against current main before attributing causes. Preserve the original failures in the log.
- Investigate [directory queue publication](../src/openscissors/scene/deploy.py). A consumer saw invalid JSON. Exercise done, failed and cancelled results with concurrent readers, delayed writes, interrupted producers and retries. Check atomic publication and exclusive claims. Repeat the stress case at least 100 times with no partial reads, duplicate completion or orphaned output.
- Three [Remotion tests](../tests/test_remotion_coverage.py) expected bubblewrap and observed unshare-net. Test capability detection separately from enforcement. Run a strict isolation job on a capable host and a restricted-host job with explicit diagnostics. Preserve trust checks and fail closed when required isolation is unavailable. Never broaden execution permissions merely to turn a test green.
- Publish CI results for each supported environment, including skips. Keep slow media and external-runtime checks identifiable. Exit when the default suite has no unexplained failure, both isolation paths have evidence and a clean install can reopen a demo.

## R1 · Make the edit measurable

Build a small, redistributable synthetic twin of Waterline with moving texture, a fading embedded label, bilingual type, the 24-frame panel entrances, a stereo score and a corrected key. Keep the real film external and fingerprinted. Add named revisions for the original cut, the repair at frames [768, 840), and the brush title swap at [0, 96) and [864, 960). Also exercise an audio-only change and a no-op save.

Collect cold and warm timings, time to first correct frame, loop readiness, cache hits, decoded and recomposited frames, memory, disk, final export duration and agent tool calls. Report hardware, media, proxy size, codec and run count. Use at least 20 warm samples for p50 and p95. Compare the same checkout and machine with reuse enabled and disabled. Keep synthetic and real results distinct.

Use 960 frames, 1,536,000 samples at 48 kHz and the original timeline boundaries as invariants. Compare pre-encode frames outside the dependency windows, allowing declared handles and temporal effects. Compare decoded PCM after accounting for codec delay. Preserve manual overrides, unrelated tracks, source identities, undo and redo. Keep the separate [one-clock exercise](SCORING.md) for moving a hit by 12 frames.

## R2 · Make one change cheap

Extend the existing [segment planner](../src/openscissors/segmented.py), preview cache and job system. Distinguish invalidation for source reads, rasterized layers, compositions, subtitles, mix buses and encoded segments. Key dependencies by content, render settings, fonts, time mappings and engine version. Explain each miss. Cancel obsolete requests and never display an old revision as current.

1. Ship range preview and a change-cost query first. A title change reuses the score. A gain edit reuses picture. A no-op revision reuses both.
2. Reuse finished segments only when codec, keyframe, timebase, audio continuity and effect boundaries are safe. Show why a full render is needed otherwise. Preserve one continuous audio clock and protect active jobs and undo history during cache cleanup.
3. Exercise cuts through nested sequences, fractional frame rates, speed ramps, transitions, long tails, missing assets and mid-render cancellation. Compare against a continuous reference.

Initial engineering targets on a declared reference laptop are a warm 720p proxy seek under 250 ms p95 and a changed two-second loop ready within two seconds p95. Aim for at least 3× faster warm title revision than the measured full rebuild. Report misses honestly and separate proxy readiness from final export. These are proposed targets, not measured results.

## R3 · Give agents practical editing controls

Build on the existing six MCP tools and the same Python and CLI records. Start from a saved revision. Return stable IDs, human-readable labels, source and timeline coordinates, affected ranges, proposed changes and optional inspection hints. Support a scoped dry run, apply with expected revision, undo and reapply with protected user changes. Reject ambiguous destructive edits. Make ordinary reversible changes easy.

- **Find a moment.** Generate timestamped contact sheets, short synchronized audio excerpts, cut neighborhoods and source-to-occurrence maps. Let an agent select an object by frame, region, source range or transcript. Distinguish a title layer from text baked into the picture.
- **Repair a region.** Provide a tracked, feathered patch from the same or a nearby frame. Expose source offset, perspective, track corrections, opacity and handles. Show before/after loops through the full fade. Test parallax, moving foliage, occlusion and a crossing subject. When tracking loses the target, keep manual keys and offer a narrower range or another source.
- **Replace typography.** Preserve the SVG and font references, inspect actual glyph coverage, apply a reusable title style and preview at multiple aspect ratios. Cache rasterization by source and scale. Expose external rasterizer requirements and a durable fallback. A user must be able to move only the closing signature without changing the opening.
- **Prove discovery.** Have a fresh coding agent perform the repair and both title edits from a short brief with public tools and bundled Skills alone. Log calls, errors, source-code lookups, correction time and final project diff. Turn repeated workarounds into small documented operations.

## R4 · Build a review desk around the cut

Start with the [local preview service](LIVE.md), existing synchronized comparison viewer and revision store. A local browser should open the active project from one CLI command. Keep headless editing fully usable. Defer a desktop shell until browser latency and interaction data identify a need.

1. Show a large monitor, timecode, filmstrip, waveform, zoomable tracks and active revision. Support frame stepping, shuttle, loop, keyboard shortcuts and instant selection of the corresponding clip or layer.
2. Let a reviewer draw a region, pin a comment to a range and give the agent a compact reference with the frame, geometry, object ID and revision. Maintain coordinates across proxy scaling, crop, rotation and vertical reframing.
3. Preview candidate edits side by side or by wipe. Accept, reject or fine-tune a single change. Support trim, gain, text, transform and keyframe edits through the shared engine. Preserve playhead and selection across updates. Show progress, stale previews, conflicts and recovery after reconnect.
4. Test with two clients editing the same clip and another editing a disjoint track. No silent overwrites. Record a human-to-agent handoff and back, reopen it from CLI and verify identical records. Keep annotations local unless the user explicitly shares them.

## R5 · Finish motion workflows by example

Keep [the compatibility inventory](REMOTION_COVERAGE.md) tied to a pinned version. The baseline classifies 73 selected items as 54 native, 9 managed, 5 frozen and 5 missing. This is an internal inventory, not a percentage of all upstream capabilities. Separate claimed support, stub tests and real runtime comparisons.

- Start with a title, a chapter card, a lower third and a nested composition. Match frame origins, spring timing, alpha edges, CJK layout, asset loading, trims, audio sync and error behavior. Include out-of-order seeks, cancellation and offline reopening. Make the common cases editable without Node.
- Run trusted fixtures through an actual pinned browser worker. Exercise load delays, failed loads, fonts, explicit asset permissions and fallback refresh. Preserve arbitrary TSX and report translation boundaries. Never run project code on ordinary discovery.
- Add native controls for layer hierarchy, anchors, paths, masks, easing curves and reusable props in the review desk. Verify parity between the TypeScript authoring SDK, Python and saved scenes. Track Studio, player events, extensions and cloud providers separately. Keep unresolved A–G parity items visible until demonstrated or explicitly deferred with a reason.

## R6 · Make the music usable by ear

- **Audition.** Separate playable factory patches, installed acoustic libraries, missing programs and substitutes. The baseline indexes 25 built-ins, 128 GM programs and eight kits. Test piano, harp, a solo violin and a section against real cleared banks through FluidSynth and sfizz. Record patch, bank hash, license, load time, memory, voices and fallback differences.
- **Edit to picture.** Add a synchronized piano roll, meter and tempo lanes, simple notation, velocity, sustain, articulation and expression controls. Keep the score, performance and stem linked. Revise two bars while preserving a hand-edited phrase. Refit a hit without moving the ending and show the choices when locks conflict.
- **Listen and deliver.** Compare a dry duet, lyrical violin line, fast repeated bows and a cue under speech. Listen for attacks, repeated samples, bow changes, pedal tails and pumping. Collect blind preferences from musicians and editors. Export aligned stems, MIDI, MusicXML, a loss report and a playable freeze. Reopen without the original bank.
- **Expand after proof.** Validate a real audio device, round-trip latency, recording, buffer underruns, isolated CLAP/VST3 hosting, plug-in delay and crash recovery independently. Add orchestral, electronic and Chinese instruments by tested patch quality. A catalog entry alone cannot close these tasks.

## R7 · Cut unfamiliar footage and tune the defaults

Use footage with permission for the intended evaluation. Keep source media and private votes out of Git. Assemble at least one unsorted shoot with alternate takes, room tone, unusable footage and conflicting visual cues. Retain the interview, promo, bilingual lecture and synchronized research briefs as transfer cases.

1. Have an unfamiliar agent log rushes, select ranges, explain exclusions and make a first cut. Compare with a human cut of the same brief. Track time to an acceptable revision, manual corrections, errors in meaning, audio continuity and preference. Include ties and reject-both.
2. Start with dialogue ducking, pause compression, shot matching, action cuts, title legibility and local repair. For each technique, inspect multiple permitted tutorial examples. Record URL, creator, timestamp, visible settings, input conditions, what was heard or seen and what remains inferred. Rebuild on owned material.
3. Run the existing [tuning workbench](TUNING.md) against the old default, candidates and a manual reference. Split by shoot, speaker and creator. Blind comparisons and preserve disagreements. Publish named presets only for demonstrated material classes, with failure examples and rollback. Report actual counts and uncertainty. A synthetic test cannot establish aesthetic quality.
4. Revisit the [48 components](CATALOG.md) by frequency of use and correction cost. Maintain separate evidence for schema validity, real-media behavior and editorial preference. Give every promoted recipe an example, a recovery path and an editable output.

## R8 · Deliver a project another person can revise

Generate a portable manifest for media, source art, fonts, external tools, effects, sound banks, frozen audio and exact engine versions. Provide an offline preflight, checksum-aware relink and an explicit choice to include, reference or freeze each dependency. Prevent accidental overwrites and disclosure of local paths. Preserve license notices. Include a single rebuild recipe and a small redistributable preview when permitted.

Test an installed release in a new directory with spaces and Unicode paths. Move the project between machines, remove a font and a bank, relink the original film, revise the closing credit and render. Check the NLE exchange loss report against an independent editor. Test a long mixed-rate project and a short vertical export. Publish hardware, timings, known losses, reproduction commands and remaining exceptions.

## Release decisions

| Review | Required evidence |
| --- | --- |
| Revision workflow | R0–R4 exercised together. A reviewer marks the label, a fresh agent repairs it, a human adjusts the lettering and the final export preserves unrelated content. |
| Creative tools | R5–R7 demonstrate native and managed scenes, real instrument playback, an unseen rushes edit and at least one evaluated preset. Label unavailable dependencies explicitly. |
| Portable release | R8 succeeds on a clean host. Publish supported workflows, measured costs and unresolved limitations alongside the build. |

Use these reviews to plan releases. They never block a normal edit. A missing asset or external service blocks only the work that depends on it. Continue independent work and record the smallest reproducible next step in the session log.
