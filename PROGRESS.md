# Implementation progress log

This log records what each working session completed and what comes next.
`ROADMAP.md` remains the authoritative status tracker.

## Session 2026-12-19

### Done
- Created `AGENTS.md` with the durable development contract (commit `b876ca7`).

### Active sequence
1. Slice A: exact handle shortfalls, opt-in overwrite, job progress, cache
   inventory/GC, portable manifests, synthetic brief fixtures and iteration
   benchmarks.
2. Slice B: branches, before/after viewer, segmented renderer and cache
   accounting.
3. Slice C: stills/solids/cards, rounded PiP/shadows/blur, eased and feathered
   transitions, sequence-level group transitions.
4. Slice D: observations, local analysis, gain envelopes, protected ranges,
   linked range edits and robust tracking.
5. Slice E: component registry, field ownership and six reference components.
6. Slice F: full 48-component catalog, Skills, brand packs and MCP integration.
7. Motion and scoring tracks, tuning workbench and Slice G workstation work.

### Next actions
- Implement and test Slice A items in dependency order, committing atomically
  and pushing each commit to `main`.

### Completed in this session
- Slice A: exact transition handle shortfalls (`ed54a22`), opt-in overwrite,
  progress reporting through CLI and MCP `jobs`, cache inventory + `gc`
  with active-job/history protection, source manifests + `portable` +
  `verify`, synthetic briefs generator and iteration benchmark.
- Evidence: `tests/test_diagnostics.py`, `tests/test_overwrite.py`,
  `tests/test_progress.py`, `tests/test_cache.py`, `tests/test_manifest.py`,
  `tests/test_briefs.py`; `examples/briefs.py`,
  `examples/benchmark_iteration.py`.

### Next actions
- Slice B: disposable branches in `Store`, A/B compare viewer, segmented
  renderer with cache accounting, and a one-caption change cost report.


### Session 2026-12-19 — Slice B completion
- Branches and saved selections: `Store` candidate branches, conflicts and
  branch-only commits; `promote` publishes with undo history; persisted
  selections survive undo and reopen; CLI and MCP branch actions
  (`f2f0156`).
- Compare viewer: synchronized A/B HTML with loop/range, wipe, solo, blind
  ordering, monitor-only LUFS gain matching and decision JSON
  (`cbec0d5`).
- Segmented renderer: partition at visibility/transition boundaries, native
  and software spans, continuous audio graph, downstream captions, fallback
  to the regular preview path for unsupported combinations; CLI flag and
  `tests/test_segmented.py`.
- Change cost: content-addressed region comparison, caption span and audio
  change reporting, CLI `cost`; one-caption change reuses cached video
  regions and reports its 12-frame caption span (`tests/test_cost.py`).
- Throughput benchmark: `examples/benchmark_segmented.py` reports frame
  counts, audio lag/sample difference, image difference and fps. Synthetic
  results are labelled; real-media runs still need collection.
- Removed accidentally committed `.osc/frames` preview caches and ignored
  `.osc/` (`d24e953`).

### Next actions
- Slice C: native stills, solids and cards; rounded PiP, shadows and layer
  blur; eased and feathered transitions; sequence-level group transitions.

### Session 2026-12-19 — Slice C completion
- Native stills, solids and cards with Pillow rasterization, reusable RGBA
  buffer LRU and content-addressed signatures; probing, manifest, portable,
  verify, library, cache and server handling for embedded assets
  (`tests/test_native_layers.py`, commit `47548fe`).
- Rounded picture corners, layer blur and canvas-space drop shadows
  (`tests/test_picture_polish.py`, commit `9a0c5af`).
- Transition easing reused from `animation.Ease`, feathered wipe/push edges
  and sequence-level `GroupTransition` cuts between explicit video-track
  groups with `GroupTransitionEdit`, anchor-clip handle validation, cache keys
  and soft-segment rendering (`tests/test_transitions_advanced.py`,
  `tests/test_segmented.py`). Group transitions compose outgoing and incoming
  layers from clips at `at-1` and `at`, so moving from a four-up grid to a
  full-screen next shot does not duplicate footage or move unrelated layers.

### Session 2026-12-19 — Slice D completion
- Source observations, JSON/SRT/VTT import, local speech/beat/onset/shot
  analysis, staleness and manual-correction handling, exact source-to-timeline
  mapping, CLI `observe`/`analyze` and MCP query/edit integration
  (`tests/test_observations.py`, commit `9e00b9b`).
- Sample-timed gain envelopes: `Mix.gain_keys` on clip, track and master layers
  with exact sample boundaries rendered through `aevalsrc`/`amultiply`, manual
  gain kept separate, and `duck_envelope` shape/overlap/edge-clamp builder
  (`tests/test_gain_envelope.py`).
- Protected ranges and linked `range` edits (`extract`/`lift`) with exact
  piece slicing, stable IDs and coverage-safe guards for destructive edits,
  ripple and linked movement (`tests/test_protected_ranges.py`).
- Tracking robustness: center/histogram weighting, scale estimation emitting
  animated `mask_w`/`mask_h`, multiple resume anchors with segment metadata,
  mask-key replacement and CLI/MCP options (`tests/test_tracking_robustness.py`).
- Full suite: 165 passed.

### Next actions
- Slice E: typed component registry and package format, selection resolution,
  field ownership/reapply preserving manual edits, brand/style tokens, CLI and
  MCP surfaces, and the six reference components with presets and Skills.
- Then Slice F full 48-component catalog and the motion, scoring, tuning and
  Slice G tracks in dependency order.
