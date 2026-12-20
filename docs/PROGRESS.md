# Implementation progress log

This log records what each working session completed and what comes next.
`ROADMAP.md` remains the authoritative status tracker.

## Session 2026-12-20 · R6 sound palette

- Added [six editable styles, eight effects and voice workflows](SCORING.md#sound-palette).
  Four-bar bounces for all six styles were rendered at 48 kHz. CLI coverage
  includes score and MIDI output, SFX, overrun reporting and voice processing.
  MCP tests exercise score queries and queued music and effect bounces.
- The voice tests use generated signals. Record dry speech, review consonants
  and room noise, compare two edits under dialogue and collect listener votes.
  Real acoustic instrument packs and plug-in validation remain open.

## Session 2026-12-20 · R0–R8 implementation

### R0 complete (Linux host)
- Directory queue publication made atomic (fsynced temp + replace), with
  exclusive claims, heartbeats, stale-claim recovery, idempotency-key dedupe,
  safe cancellation and orphan cleanup (`3f865a3`,
  `tests/test_queue_publication.py`: 100-job stress with concurrent readers,
  interrupted producers and retries; 18 R0 targeted tests pass).
- Remotion isolation split into capability diagnostics (`sandbox_diagnostics`)
  and fail-closed enforcement (`strict` bubblewrap vs explicit `network`
  unshare-net with honest host-visible policy); capability-aware sandbox
  assertions plus restricted-host tests (`0c8d38e`).
- Added `.github/workflows/ci.yml` (Linux/Windows matrix, markers, JUnit
  reports), `examples/verify_install.py` (wheel build, fresh venv install, CLI,
  packaged assets, MCP stdio, media diagnostics, short render; 16/16 checks,
  byte-identical repeat output) and `docs/CI.md` (`1b03dc8`).
- Remaining for R0: Windows/macOS CI execution evidence and real pinned
  Remotion browser execution (R5).

### R1 complete (synthetic fixture)
- Synthetic Waterline twin + five named revisions (`original`, `repair`
  [768,840), `brush-title` [0,96)/[864,960), `audio-only`, `noop`), structural
  invariants, benchmark with 20 warm samples p50/p95, reuse enabled vs disabled,
  pre-encode frame window checks, decoded PCM checks and undo/redo evidence
  (`50dd159`, `examples/revision_fixture.py`, `examples/benchmark_revision.py`,
  `docs/REVISION.md`, 7 tests passing). Real Waterline film remains external and
  fingerprinted. Warm-reuse numbers will be refreshed after R2 integration.

### R6 complete (original fixtures + host FluidSynth measurement)
- `scoring/audition_inventory.py`, `sf2.py`, `edit_to_picture.py`, `listen.py`,
  `external_render.py` and scoring CLI commands `audition-inventory`,
  `edit-view`, `edit-control`, `revise-bars`, `refit-hit`, `listen-compare`,
  `reopen-freeze` (`e844dc7`, `docs/SCORING.md`). Audition buckets distinguish
  factory/installed/missing/substitutes; edit-to-picture lanes link score,
  performance and stems, preserve hand-played phrases on two-bar revision and
  refit hits to exact samples without moving the ending; listening scenarios
  are explicitly DSP proxies with a human ballot protocol (no human votes
  claimed); delivery writes aligned stems, MIDI, MusicXML, loss report and
  playable freeze that reopens without the bank. Host Debian FluidSynth 2.3.4
  extracted outside the repo rendered all four programs of the original
  self-authored SF2 fixture. `tests/test_scoring_workflow.py` (5 tests);
  scoring suites 46 passed. Remaining external: licensed acoustic banks,
  sfizz binary, real audio device/CLAP/VST3, human blind listening.

### R8 complete (local Linux host; NLE exchange external)
- `handoff.py` with CLI `handoff` subcommands manifest/package/verify/preflight/
  relink/reseal/audit; deterministic manifest format `openscissors.handoff/1`,
  include/reference/freeze dependency policies with non-redistributable
  refusal, license notices, local-path redaction, checksum verification/tamper
  detection, relink by map/project/portable path/hash/size search, rebuild
  recipe, small redistributable preview, deterministic zip/tar archives, and
  EDL/FCPXML/OTIO exchange loss audit (`0706247`, `docs/HANDOFF.md`,
  `examples/handoff.py`, `tests/test_handoff.py` +
  `tests/test_portable_release.py`: 11 passed). Example measured 6.15s:
  installed wheel in a path with spaces/Unicode, font/bank removal, original
  film relink, closing-credit revision render, long mixed-rate project and
  short vertical export. Remaining external: real independent NLE/OTIO editor,
  cross-machine transfer and Windows CI run.

### R2 complete (synthetic fixture)
- Incremental preview dependencies, content keys, cache miss explanations,
  range preview, cost reuse reporting, safe encoded-segment reuse
  (`preview.py`, `cost.py`, `segmented.py`, `cache.py`; `395c78f`,
  `docs/PREVIEW.md`, `examples/benchmark_incremental.py`,
  `tests/test_incremental_preview.py` + `tests/test_segment_reuse.py`).
  CLI/MCP wiring: `cost` query kind, opt-in `--segment-cache`/`segment_cache`
  through `media.render` (defaults unchanged), `PreviewService` cancellation
  and stale-request isolation.
- Review hardening (`d7247f2`): content-addressed identity across LUTs,
  images/cards/fonts, video originals/proxies (`video.region_spec` and preview
  keys), audio mixes and segments, including a content-keyed compositor LUT
  LRU; frame metadata `sources` verification (`content_changed`/`missing_media`);
  `seek_frame(preview=...)` cold-population consistency; `PreviewService` reuse
  publications update `current()`/generation and supersede running work.
  Regression tests mutate bytes while restoring size/mtime and assert both key
  misses and changed pixels/PCM.
- Re-measured after content keys (20 warm / 3 full samples): warm 720p proxy
  seek p50 2.69/p95 3.12 ms (cold 577.23 ms; <250 ms target); changed 2 s loop
  p50 612.10/p95 665.60 ms (<2 s); title revision warm p50 1530.01/p95 1550.06
  ms vs full p50 4773.74/p95 4894.27 ms, speedup 3.12×/3.16× (13 segments, 11
  reused, 2 encoded, cached audio mix reused). Five preview/cache suites: 30
  passed in 18.88s. Remaining: real-media measurements and other codecs.

### R3 complete (editorial tools + fresh-agent discovery proof)
- Editorial moments, repair and typography modules plus CLI/MCP wiring
  (`0ea780e`, `docs/EDITORIAL_TOOLS.md`, `examples/waterline_revision.py`,
  `tests/test_editorial_{moments,repair,typography}.py`: 10 passed in 7.07s;
  CLI/MCP surface integration included). All inspection stays optional and
  edits commit through the shared `Store`/operations engine.
- Fresh-agent discovery proof: a new agent using only public CLI/docs/Skills
  (0 source lookups) took 1104 s across 45 calls with 7 corrected interface
  errors to apply the repair (`[768,840)` feathered patch with 8-frame fades),
  closing art replacement preserving the SVG master, and closing text
  replacement with real coverage/fallback plus saved style and 3 aspect
  previews (final revision 3). Full log/diff committed at
  `docs/evidence/r3-discovery-proof.json`; artifacts under
  `/tmp/osc-discovery-proof`.
- Integrator export checks: rev 0 vs rev 3 pre-encode frames outside the
  changed windows are byte-identical, decoded PCM is byte-identical
  (6,144,000 bytes), repaired label dark pixels drop 341→0, and decoded H.264
  frames in the same GOP as changed windows show only small lossy-prediction
  differences (mean <1/255; reported honestly).
- Discovery friction fixed in `4a05bdc`: `RepairRequest.span` accepts two-int
  lists, `typography preview --aspect` accepts ratio-style colon names,
  `save_title_style` reports `defaults_filled`, and request JSON examples plus
  CLI conventions are documented. Remaining external: real Waterline media,
  human usability study, real browser automation; synthetic fonts are box
  outlines and previews are aspect/layout previews, not timeline renders.

### R5 complete (native motion + external pinned Remotion validation)
- Native scene engine, TS authoring SDK, static TSX translator, workflow fixtures and
  pinned-Remotion compatibility completed and wired (`6efc8ef`,
  `docs/MOTION_NATIVE.md`, `docs/REMOTION_COVERAGE.md`): anchor-pivot transform
  parity, masks/paths/springs/easing, sequences/trim/nested clocks/audio alignment,
  translation boundaries and frozen fallback, `native_controls()` schema v1, CLI
  `motion scene controls`, MCP scene query action `controls`, and loopback desk
  `/api/desk/scenes` + `/api/desk/controls` + Controls tab with digest/revision
  conflict checks and atomic patching.
- Verification: motion suites `41 passed, 1 skipped in 11.67s`; CLI/MCP/desk wiring
  suites `28 passed in 9.26s`; ruff and extracted `desk.html` `node --check` clean.
  Opt-in external pinned runtime fixture independently rerun `1 passed in 41.07s`
  (shape IoU min 0.9481, non-text alpha mean max 1.630/255, CJK +5.17px baseline
  offset; missing-asset/network-block failures and frozen refresh exercised).
  Runtime/browser/font staged only at `/tmp/r5-remotion-runtime`, not shipped; A–G
  unresolved items (real starter projects, arbitrary TSX, JS layout, marker bindings,
  component presets, extensions/Studio/cloud, shared timeline scene UI) kept visible
  in `docs/REMOTION_COVERAGE.md`.

### R4 complete (local review desk)
- Loopback-only browser desk on the shared live server and edit engine
  (`desk.py`, `desk.html`, CLI `desk`, commit `dc53a73`, `docs/DESK.md`):
  monitor/timecode/filmstrip/waveform/timeline zoom and selection, coordinate
  mapping across proxy scaling/crop/rotation/vertical reframing, region
  annotations with local-vs-shared visibility, candidate edits with
  side-by-side/wipe previews, fine-tune/accept/reject and stale/conflict
  recovery, durable human/agent handoffs, SSE replay and reconnect, two-client
  collaboration conflict/no-overwrite plus disjoint-track rebase.
- Tests: `tests/test_review_desk.py` (8, including R5 scene controls) + `tests/test_review_collab.py` (2);
  coordinated live/collab/viewer/compare/desk suites 28 passed in 10.74s; Node
  syntax/DOM-stub checks on `desk.html`; ruff clean. Remaining: real desktop
  browser automation and visual review are not in CI; single-user local tool
  without auth/TLS.

### R7 complete (synthetic shoot and calibration)
- Rushes fixture/logging/selection/exclusion explanations, component-driven
  first cut vs reference evaluation, scripted revision, vote-file protocol;
  tuning calibration over shoot/speaker/creator groups with blind comparisons,
  preserved disagreements/regressions, real preset promotion with rollback and
  failure probe; 48-component catalog evidence separating schema, synthetic
  behavior, real media (uncollected) and editorial preference (uncollected)
  (`376330a`, `docs/RUSHES.md`, `docs/LESSONS.md`,
  `docs/CATALOG_EVIDENCE.md`, `examples/rushes.py`, `examples/rushes_cut.py`,
  `examples/tune_calibration.py`, `examples/catalog_evidence.py`,
  tests/test_rushes.py, test_tune_calibration.py, test_catalog_evidence.py).
  Found and fixed card-graphics `fade_frames=1` duplicate keyframes
  (`component_support.fade_opacity_keys`, four builders, regression in
  `tests/test_catalog_graphics.py`); `dialogue.alternate_take/earlier-audio`
  still requires source handle on the `single_take` example (`source_in before
  zero`) and is recorded as a deterministic prerequisite failure. Remaining
  external: human votes/timings, real footage, third-party tutorial collection
  (WebSearch unavailable, pages returned CAPTCHA/403/TOC only; Apple guide
  pages recorded honestly).

### R0–R8 work in progress
- Parallel workstreams active for R1–R8 with disjoint ownership; each result is
  reviewed, tested and committed atomically to `main` as it lands.

## Session 2026-12-20 · Revision roadmap

- Preserved [A–G](ROADMAP-v1.md) as a historical snapshot. Use the
  [R0–R8 board](ROADMAP.md) for all new implementation work.
- [Waterline](../examples/waterline.py) exercised original scoring, split
  screen, region repair and custom title art. The three exports had the same
  960-frame duration. The repair and brush revisions preserved the audio stream.
- Planning change only. No R0–R8 acceptance results are claimed. Begin by
  reproducing the queue and isolation failures, building the revision fixture
  and assigning the ready parallel tasks in the active board.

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

### Session 2026-12-19 — Slice E completion
- Frozen component package format v1 and declarative registry: `component.toml`
  manifests, typed strict `Params` models, lazy isolated params/builder module
  loading only on schema/build, bundled + local + search-path discovery, path
  guards, static preset packages, preset/example/Skill data, selection
  shorthand/roles/occurrences, `TaskRequest`, `InspectionHint` and `Proposal`
  validation (`src/openscissors/components.py`, `tests/test_components.py`).
- Field ownership and actions: generated/original path records with id/name
  selectors, manual edit detection, apply/update/reapply/reset/detach/delete,
  path/prefix/`*`/all reset patterns, modified-object and style/clip reference
  preservation, single-revision atomic commits, dry-run and expected-revision
  conflicts, live override reports (`inspect_instances`), source handle
  availability query (`tests/test_component_packages.py`,
  `tests/test_component_surfaces.py`).
- Brand and style tokens: builtin < preset < `STUDIO.md` < instance overrides,
  JSON/front-matter/TOML/Markdown STUDIO parsing with backtick unwrapping,
  caption color/font aliases with explicit secondary precedence.
- Core editing primitives for components: linear-light transition blend
  (`composite._mix_linear`, `Transition.blend="linear_light"` alias) and
  `RetimeSegments`/`RetimeSegment` (sibling replacement, optional ripple,
  property preservation, exact integration validation)
  (`tests/test_component_core_edits.py`).
- Six reference packages with presets, examples and Skills:
  `audio.duck`, `dialogue.tighten`, `dissolve.motion`, `motion.ramp`,
  `color.match`, `captions.bilingual`; fallbacks/tasks/hints, protected-range
  and handle handling, missing translation/font/glyph fallbacks, media decode
  for color matching, glyph-measured wrapping and style collision checks.
- CLI `components list/show/schema/skill/apply/update/reapply/reset/detach/delete`
  and MCP discovery/query/edit integration while preserving the six existing
  MCP tools; real stdio MCP coverage (`src/openscissors/cli.py`,
  `src/openscissors/server.py`, `tests/test_component_surfaces.py`).
- Documentation: `COMPONENTS.md`; README link and examples.
- Full suite: 204 passed; ruff checks passed on all changed files.
- Known limits: `dialogue.tighten` emits a destructive linked `RangeEdit` and
  therefore records no reversible owned fields (undo, not delete, restores
  extracted frames); held-out real-footage comparisons for the six components
  remain to be collected and are labelled as pending in `ROADMAP.md`; exact
  font fallback families and shaping quality depend on installed host fonts.

### Session 2026-12-19 — Slice F analysis providers
- Optional local ASR adapters (`whisper-cli`/whisper.cpp and `whisper`/OpenAI
  CLI) with explicit executable/model selection, mono 16 kHz extraction,
  segment/word parsing, cache reuse, reduced environment, timeouts and
  `analyze --kind words` CLI/MCP integration (`src/openscissors/providers.py`,
  `tests/test_providers.py`).
- Deterministic speaker attribution (`speaker-cluster`) over word/speech/VAD
  spans with spectral features, silhouette-selected k-means or fixed speaker
  count, merged speaker turn observations and cache reuse
  (`tests/test_providers.py`).
- Local visual and transcript search: HSV histogram + perceptual hash frame
  indexing under `.osc/search`, project-local query image matching, text phrase
  scoring, source context, handles and timeline occurrence mapping; CLI
  `search index/query` and MCP `query` kind `search`; `gc` includes `.osc/search`;
  `PROVIDERS.md`; `tests/test_providers.py`.
- Known limits: synthetic protocol and tone tests establish adapter/provider
  mechanics; no real ASR model or licensed-footage diarization/visual-quality
  benchmark is claimed yet. Visual search is handcrafted feature similarity,
  not semantic image retrieval.
- Full suite: 209 passed.

### Next actions
- Slice F catalog: add the remaining 37 components across the eight M4
  families with typed manifests, presets, examples, Skills, fallbacks and
  failure-case tests; color variants do not count toward 48.
- Workflow Skills and brand packs for interview, music-led promo, bilingual
  lecture and research comparison, with reproducible example projects.
- Motion and scoring tracks: Remotion API inventory/coverage, native scenes,
  composition runtime/worker boundaries, synth/sampler/mixer, score/performance
  representation, one-clock mapping and tuning workbench (`tune` commands).
- Slice G: live preview, shared timeline edits, relinkable delivery, NLE
  interchange, managed color and platform packaging.

### Session 2026-12-19 — Slice F dialogue catalog family and shared component support
- Added shared builder support module `src/openscissors/component_support.py` for
  source-window audio decoding, clip frame sampling, asset/cue/style/track/clip
  ownership, overlay track/clip planning, asset registration, font-aware card
  wrapping, caption token styles and cut-transition planning.
- Added deterministic push-transition motion blur (`Transition.motion_blur`),
  deepest-first ownership cleanup ordering, audio/caption/card polish fields
  from the prior catalog core batch, and asset reference preservation on
  component cleanup/delete (`tests/test_catalog_core.py`,
  `tests/test_catalog_dialogue.py`).
- Added five bundled dialogue packages: `dialogue.pause_compress`,
  `dialogue.alternate_take`, `dialogue.j_cut`, `dialogue.l_cut` and
  `dialogue.room_tone_bridge`, each with typed params, presets, examples,
  Skill and ownership/fallback/failure tests. Full suite: 222 passed.

### Next actions
- Implement the remaining catalog families (rhythm, transitions, color, audio,
  captions, graphics, multiview), then workflow Skills/brand packs, tuning,
  motion/scoring tracks and Slice G.

### Session 2026-12-19 — Slice F rhythm catalog family
- Added five bundled rhythm packages: `rhythm.action_match`,
  `rhythm.beat_montage`, `rhythm.subject_follow`, `rhythm.stabilize_crop` and
  `rhythm.still_push_pull`, each with typed params, presets, examples, Skill
  and tests covering examples, ownership, fallbacks, observations, tracking
  and validation failures (`tests/test_catalog_rhythm.py`).
- Extended `src/openscissors/component_support.py` with manual track-point
  parsing, temporal smoothing and recorded-clip auto-tracking helpers; refined
  generated track ownership to keep scalar track fields separate from clip
  fields and added cleanup/delete guards so tracks holding remaining clips are
  preserved (`src/openscissors/components.py`).
- Full suite: 231 passed; ruff checks passed on changed files. 16 of 48
  catalog components are now committed across the six reference, dialogue and
  rhythm families.

### Next actions
- Integrate the remaining catalog families (transitions, color, audio,
  captions, graphics, multiview), then workflow Skills/brand packs, tuning,
  motion/scoring tracks and Slice G.

### Session 2026-12-19 — Tuning workbench
- Added `src/openscissors/tune.py` and CLI `tune case/sweep/compare/record/
  report/promote` with reproducible case snapshots and source fingerprints,
  deduplicated isolated candidate sweeps rendered only in the affected window
  plus context, blind synchronized comparisons with waveform/source-time/scope/
  subtitle-bound overlays, decision records with editable winning projects,
  grouped uncertainty/regression reports and versioned preset promotion with
  rollback history (`TUNING.md`, `tests/test_tune.py`).
- Extended `compare` with a root override and post-render extra overlay data;
  updated `compare.html` with tuning waveform, source-time, scope and subtitle
  bound panels while preserving existing A/B behavior.
- Targeted tests: `tests/test_tune.py`, `tests/test_compare.py`,
  `tests/test_cli.py` passed; ruff clean on changed files.

### Next actions
- Integrate completed catalog families as their agents finish, then workflow
  Skills/brand packs, motion/scoring tracks and Slice G.


### Session 2026-12-19 — Catalog families, workflow Skills and brand packs
- Integrated the final six catalog families to reach all 48 bundled
  components: transitions, color/texture, audio, captions, motion graphics and
  multiview packages with their family tests (119 family tests, 355 total
  passing at integration).
- Added bundled workflow Skills (`base`, `interview`, `promo`, `music`,
  `lecture`, `research`), craft guides (color, typography, motion, sound) and
  task Skills (porting-composition, spotting-cue, orchestrating-phrase,
  revising-locked-cut) with CLI `skills list/show` and MCP `discover(skill=...)`.
- Added four declarative brand packs (`editorial`, `broadcast`, `cinematic`,
  `academic`) with palette/type/safe/layout/audio tokens, local
  `.osc/brands` packs, `STUDIO.md` `brand.pack` layer precedence, CLI
  `brands list/show`, MCP `discover(brand=...)`, `SKILLS.md` and
  `tests/test_skills_brands.py`.

### Next actions
- Finish reproducible four-workflow example projects and end-to-end tests.
- Integrate motion/Remotion native + compatibility coverage, scoring engine,
  and Slice G workstation delivery modules from parallel workstreams.

### Session 2026-12-19 — Four reproducible brief workflows
- Added `examples/deliver_briefs.py` and `WORKFLOWS.md`: each synthetic brief
  authors ordinary observations, applies its real bundled component stack
  through `Store.commit_component`, resolves `STUDIO.md` brand tokens, records
  override/reapply/reset/fallback evidence and renders a selected-range
  software preview. Reports are deterministic, relative and labelled
  synthetic.
- Added `tests/test_workflow_examples.py`: opens each project without running
  builders, checks the expected component instances, edits the result further,
  verifies revisions/spans/observation metadata/selection manifests/brand
  changes/override evidence/preview frame counts and CLI no-render,
  overwrite and determinism behaviors. `tests/test_workflow_examples.py` +
  `tests/test_briefs.py`: 6 passed; ruff clean.

### Next actions
- Verify and integrate the remaining four parallel workstreams (motion native
  + Remotion coverage, scoring/music engine, delivery/interchange/player/
  workers/packaging, live/collab/color), then wire CLI/MCP surfaces and update
  decision-record measurements and status tables.

### Session 2026-12-19 — Live preview, collaboration and managed color
- Integrated `src/openscissors/live.py` (loopback-only opt-in HTTP/SSE server
  using the existing planner/renderer with revision hot reload, range/frame/
  thumbnail artifacts, stale-preview invalidation and security guards),
  `src/openscissors/collab.py` (local serialized collaboration with durable
  JSONL replay, presence, optimistic edits, rebase/conflict/proposal handling,
  advisory locks with protected-range enforcement, undo/redo ownership and
  branch preservation) and `src/openscissors/color_management.py` (explicit
  managed transforms compiled to deterministic legal `.cube` LUTs through the
  existing `grade.lut` stage; metadata inspection never auto-transforms).
- Wired the `live` CLI command in `src/openscissors/cli.py` and added a full
  parser/dispatch test; documented `LIVE.md`; targeted tests
  `tests/test_live.py`, `tests/test_collab.py`,
  `tests/test_color_management.py`, `tests/test_cli.py`: 36 passed; ruff clean.

### Checkpoint — pause requested (2026-12-19)
- `main` is at `25fede7`; committed work (catalog, Skills, brand packs, tuning,
  workflow examples, live/collab/managed color) is pushed to origin.
- Three parallel workstreams were still running when paused. Their work exists
  only as untracked working-tree files and must be reviewed, verified and
  committed on resume:
  - motion/Remotion: `src/openscissors/scene/` (incl. `remotion*.py`,
    `remotion_inventory.json`, `sdk/`), `tests/test_motion_native.py`;
    Remotion coverage tests and docs pending.
  - scoring: `src/openscissors/scoring/` (clock, models, performance, reflow,
    session, compose, instruments, midi, musicxml, synth, mixer, audio_io,
    render, loss_report, patch, beats); tests/docs pending.
  - delivery/interchange: `src/openscissors/{interchange,delivery,workers,player,packaging}.py`,
    `tests/test_interchange.py`, `tests/test_delivery.py`,
    `tests/test_workers.py`; player/packaging tests and `DELIVERY.md` pending.
- `DECISIONS.md` is drafted from pinned upstream inspection; executed fixture
  measurements still need to be added once tracks complete.
- Resume actions: inspect agent outputs/status (ListAgents), verify remaining
  tests and lint, wire CLI/MCP surfaces, update package data/ROADMAP/README,
  fill DECISIONS.md measurements, run full pytest/ruff, commit atomically and
  push each track to `main`.
- Pause update: all three remaining subagents were explicitly stopped mid-work
  (motion/Remotion, scoring, delivery). Their partial output remains in the
  working tree: tracked `src/openscissors/motion.py` has uncommitted additions
  (+838 lines), and the untracked files listed above (plus
  `tests/test_player.py`) are preserved for review on resume. They are not
  verified and must not be committed without tests, lint and review.

### Session 2026-12-19 — Interchange, delivery, workers, player and packaging
- Integrated `interchange.py` (EDL/FCPXML/OTIO export, import, roundtrip,
  validation and loss reports), `delivery.py` (deterministic relinkable
  bundles/archives with tamper/traversal guards), `workers.py` (chunk planning,
  persisted protocol, local worker/cache/assembly and comparison plus cloud
  adapter contract), `player.py` (self-contained offline player package) and
  `packaging.py` (completeness checks, deterministic wheel/archive releases and
  smoke verification).
- Wired CLI commands `interchange`, `delivery`, `worker`, `player` and
  `release` in `src/openscissors/cli.py`; exposed their inventories through
  MCP `discover` while preserving exactly six MCP tools; documented
  `DELIVERY.md`.
- Verification: `tests/test_interchange.py`, `tests/test_delivery.py`,
  `tests/test_workers.py`, `tests/test_player.py`, `tests/test_packaging.py`
  (114 passed), plus `tests/test_cli.py` and `tests/test_skills_brands.py`
  (9 passed); ruff clean on changed files.
- Known limits: lossless interchange round trips require the OpenScissors
  extension block; cloud workers are an adapter contract plus deterministic
  in-memory adapter; player browser DOM playback was not automated; release
  verification ran on Linux/WSL2 with other platform launchers statically
  checked.

### Session 2026-12-19 — Native motion, Remotion coverage and scoring integration
- Motion/Remotion workstream verified and integrated: `src/openscissors/scene/`
  (schema, builders, anim, evaluate, raster, compile, render, deploy, studio,
  patch, media, `remotion.py`, `remotion_translate.py`,
  `remotion_inventory.json`, TypeScript SDK/player/worker assets),
  `src/openscissors/motion.py`, `tests/test_motion_native.py` (15 tests),
  `tests/test_remotion_coverage.py` (9 tests), `MOTION_NATIVE.md` and
  `REMOTION_COVERAGE.md`. Inventory totals 73 items: 54 native, 9 managed,
  5 frozen, 5 missing. Scene assets/SDK now ship through
  `[tool.setuptools.package-data]` and release completeness checks.
- Scoring workstream verified and integrated: `src/openscissors/scoring/`
  (clock, models, performance, reflow, session, compose, instruments, midi,
  musicxml, synth, mixer, audio_io, audio_worker, render, one_clock,
  exercises), 41 tests in `tests/test_scoring*.py`, `SCORING.md`. One-clock
  acceptance values match (bar 9 at frame 480/sample 768000, moved hit at
  frame 492/sample 787200, endpoint 1536000); instrument index has 161 entries
  (25 built-in, 128 GM programs, 8 drum kits).
- Fixed chunked synthesis invariance: `_band_noise` now sums deterministic
  seeded sinusoids indexed by absolute note sample instead of length-dependent
  FFT peak-normalized noise. Concatenated worker output across block sizes
  64/128/256/512/1024 matches the direct render to 4.3e-14 max absolute
  difference; added
  `test_audio_worker_block_sizes_match_direct_render`. Result: block-size
  independence holds to machine precision.
- Wired host integration: `scoring` top-level CLI command in
  `src/openscissors/cli.py`; six-tool MCP `discover/query/edit/inspect/render`
  surfaces for scenes, Remotion diagnostics/trust and scoring in
  `src/openscissors/server.py` with project-root path validation, non-finite
  JSON rejection, safe render options and no execution of untrusted Remotion
  projects; `tests/test_mcp_motion_scoring.py` (2 tests).
- Updated `ROADMAP.md` (Slices A–G and motion/scoring tables complete),
  `README.md`, `WORKSTATION.md`, `DECISIONS.md` (executed fixture
  measurements for all five records), `MOTION_NATIVE.md`,
  `REMOTION_COVERAGE.md` and `SCORING.md`.
- Verification: full `pytest -q` passed; changed-file ruff clean. Pre-existing
  lint findings remain only in untouched files (`segmented.py` and older test
  files).
- Next actions: implementation roadmap complete; remaining external validation
  (licensed SoundFont/SFZ packs, real footage, Node/browser Remotion runtime,
  third-party plug-in binaries and human listening) is tracked as explicit
  limitations in `SCORING.md`, `REMOTION_COVERAGE.md`, `DELIVERY.md` and
  `WORKSTATION.md`.

### Session 2026-12-20 — Resumption check

- Pulled `main` through `aa6e6dc` (docs moved under `docs/`, Waterline example
  and original piano/harp score added in `examples/waterline.py`).
- Baseline verified: full suite `581 passed, 75 warnings` in 130.44s; working
  tree clean.
- No incomplete in-repository roadmap items remain; next work is external
  validation listed in the documented limitations.

### Session 2026-12-20 — Default test suite runtime under 150 seconds

- Kept all 678 tests and the same single opt-in skip; reduced the default full
  suite from `193.36s` to `134.74s` (`135.38s` wall, 75 warnings), with
  `pytest -q` run only once at the end. Development used targeted modules only.
- Performance work (no behavior or coverage removed):
  - `workers.compare_renders` audio lag search now uses FFT cross-correlation
    with the same tolerance and tie-breaking; `tests/test_workers.py` dropped
    from ~24s to `18 passed in 2.76s`.
  - Packaging smoke checks run their three Python subprocesses concurrently,
    disable bytecode/thread oversubscription in the isolated environment, and
    use deflate level 6 while preserving deterministic archives;
    `tests/test_packaging.py`: `26 passed in 14.47s` (was ~23.8s).
  - Queue publication takes lock-free fast paths for fresh claims, skips
    locking paired done artifacts, and runs orphan cleanup only when the
    incoming queue is empty; `tests/test_queue_publication.py`:
    `5 passed in 4.67s`.
  - Bundled component registry scans are cached by directory while local
    registries rescan; synthetic rushes generation runs independent FFmpeg
    synthesis jobs concurrently and reads audio metrics through PyAV;
    `tests/test_rushes.py`: `2 passed in 2.70s` (was ~8.6s).
  - Raw frame/audio test decoding in `test_segment_reuse.py` and
    `test_segmented.py` uses PyAV instead of spawning FFmpeg per assertion;
    `tests/test_segment_reuse.py`: `7 passed in 7.90s` (was 11.35s).
  - Workflow brief generation runs independent briefs concurrently;
    `tests/test_workflow_examples.py`: `4 passed in 8.09s` (was ~9.3s).
  - Render/segment/pipe wait loops poll at 5 ms bounds for prompt cancellation
    without changing encoder graph or output.
  - `openscissors` and `openscissors.scoring` package exports are lazy
    (PEP 562), CLI command modules import per command, and CLI startup has
    exact-shape fast paths for `schema` and `mcp`; MCP server tool dependencies
    are lazy proxies and the instrument index builds on demand. `import
    openscissors` dropped from ~112 ms to ~7 ms and server import from
    ~576 ms to ~242 ms; MCP/schema subprocess tests remain green.
- Verification: `ruff check src tests examples` clean; final full
  `.venv/bin/python -m pytest -q`: `678 passed, 1 skipped, 75 warnings in
  134.74s`. Targeted post-change suites (`test_packaging`,
  `test_portable_release`, `test_handoff`, `test_scoring_workflow`,
  `test_workflow_examples`, `test_branches`, `test_observations`,
  `test_progress`, `test_skills_brands`, `test_compare`, `test_tune`,
  `test_revision_fixture`, `test_editorial_repair`,
  `test_editorial_typography`, `test_cli`, `test_server`,
  `test_component_surfaces`, `test_mcp_motion_scoring`) all passed.

### Session 2026-12-20 — Lightweight CI and Windows smoke verification

- Replaced the full pytest CI matrix with a lightweight workflow: `lint`
  (Ubuntu Python 3.12 Ruff) plus a 3-target `smoke` matrix (Ubuntu Python 3.11,
  Ubuntu Python 3.12, Windows Python 3.12). Each smoke job runs 49 curated key
  tests (model/store/edit engine, CLI/MCP, branches, cache, captions, FFmpeg
  compatibility, selected media/worker/component/font/packaging checks) and
  `examples/verify_install.py` clean wheel install (16/16), uploads JUnit/report
  artifacts, streams progress with slowest durations and caps runtime at 10
  minutes. Local development keeps targeted modules; the complete 760-test
  suite runs once at the end.
- Fixed Windows-only CI issues:
  - FFmpeg 9 filter script handling and 24-bit WAV reading on Python 3.11 with
    new `tests/test_compat.py` coverage.
  - Bilingual caption font discovery without fontconfig, including lazy
    TTFont/TTCollection directory scans and CJK fallback ordering.
  - Windows active-job detection in cache, loopback HTTP tests bypassing ambient
    proxies, and POSIX-only launcher mode assertions.
  - Spawn-based `ProcessPoolExecutor` in scene/deploy.py to avoid fork
    deadlocks; native runtime preload (NumPy/OpenCV/PyAV/Pillow) before the MCP
    stdio reader starts because Windows DLL initialization deadlocks while
    stdio threads block on stdin.
  - MCP/JSON relative paths normalized to POSIX `/` across server surfaces.
  - Worker comparison tests tolerate FFmpeg-version AAC frame padding
    (`96000..97023` and `48048..49071` samples) while preserving exact
    sample-count matching.
- Verification: `.venv/bin/ruff check src tests examples` clean; full local
  `.venv/bin/python -m pytest -q`: `759 passed, 1 skipped, 73 warnings in
  137.20s`. GitHub Actions run
  [50607239375](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50607239375)
  on commit `57bdb35` passed all four jobs: lint, Ubuntu 3.11/3.12
  (`49 passed` each), Windows Server 2025 Python 3.12 (`48 passed, 1 skipped`
  for missing system font), with 16/16 clean-install checks on all targets.
- Updated `docs/CI.md`, `docs/ROADMAP.md` (R0/R8 Windows CI evidence).
  Next actions: implementation roadmap complete; external validation only
  (real NLE/cross-machine transfer, licensed audio banks, real media and human
  review).
