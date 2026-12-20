# Native motion scenes

OpenScissors implements a deterministic, versioned native scene engine for motion
graphics and title work. A native scene is a plain JSON document (`schema_version: 1`)
that evaluates from frame time, declared props, assets and seeds without executing
TSX or any other project code. It compiles into the ordinary OpenScissors project
planner, compositor, caption pipeline and audio graph, and it can be previewed,
rendered, chunked, bundled, inspected and patched through Python, the CLI and the
scene SDKs.

The existing `motion init`, `motion list` and `motion bake` commands remain
unchanged. Native scene commands are grouped under `motion scene ...`; the
Remotion compatibility layer is documented separately in
[REMOTION_COVERAGE.md](REMOTION_COVERAGE.md).

## Module map and packaging note

All implementation files live below `src/openscissors/scene/`:

| File | Responsibility |
| --- | --- |
| `schema.py` | Pydantic scene records, props, dynamic metadata, validation, migration, canonical JSON, registry |
| `builders.py` | Python authoring builders that emit validated schema records |
| `anim.py` | Deterministic easing, springs, tracks, colors, gradients, masks, noise and seeded randomness |
| `evaluate.py` | Frame evaluator, scoped nested layers, stateful simulation preroll/checkpoints, leaf caching |
| `raster.py` | Software rasterization for vector shapes, paths, SVG, typography, captions, charts and data displays |
| `compile.py` | Compiles a scene into ordinary project records and content-addressed baked media |
| `render.py` | Still/frames/overlay/audio/video rendering, preview cache, cancellation and progress |
| `deploy.py` | Chunk jobs, local/HTTP queue adapters, retries, joining/muxing and deterministic bundles |
| `studio.py` | Scene browser, inspector, timeline, hot reload, thumbnails, embed HTML and Python player |
| `patch.py` | Layer path discovery, structural inspection, native control inventory and validated property patching |
| `media.py` | Scene media helpers (probe/frame/audio access with errors) |
| `sdk/scene.ts` | TypeScript authoring SDK with parity to the Python builders |
| `sdk/fixture.ts`, `sdk/emit-fixture.ts` | Deterministic parity fixtures used by the authoring parity test |
| `sdk/workflow-fixture.ts`, `sdk/emit-workflow-fixture.ts` | Title, chapter card, lower third and nested composition workflow fixtures mirrored in Python |
| `sdk/player.js` | Dependency-free ES2020 player core and DOM wrapper |
| `remotion.py`, `remotion_translate.py`, `sdk/remotion_worker.mjs` | Compatibility layer documented in `REMOTION_COVERAGE.md` |

**Packaging.** `pyproject.toml` lists the scene inventory and SDK/player files
under `[tool.setuptools.package-data]`; `openscissors.packaging` verifies those
assets in release completeness checks and smoke imports. The Python scene
engine is pure Python and runs without Node; the TypeScript SDK, JS player
harness and Remotion inventory ship as package data.

**CLI, MCP and desk integration.** `openscissors motion scene ...` and the
legacy `motion init/list/bake` commands are unchanged. The six-tool MCP server
exposes scenes through `discover`, `query(kind=scenes)` (including
`options.action="controls"` for native control inventories),
`edit(action=scene_patch)`, `inspect(diagnostic=scene)` and
`render(kind=scene)`, with project-root path validation and optional frame
diagnostics that never write media. The loopback review desk serves local scene
controls and validated patch writes (see below and [DESK.md](DESK.md)).

## Schema and determinism

`Scene` records are frozen pydantic models. Key fields are a validated `id`,
`width`, `height`, rational `fps`, positive `duration_in_frames`, normalized
`background`, non-negative `seed`, typed `props`, optional `metadata`, validated
`assets` and an ordered layer tree. `canonical_scene_json()` produces compact,
key-sorted JSON with normalized numbers (integers for integral floats, `-0`
normalized) so Python and JavaScript emit byte-identical documents for the same
inputs. Non-finite numbers are rejected at validation and serialization
boundaries. `dump_scene`/`save_scene` write atomically.

Layer types are discriminated by `kind`:

- Visual primitives: `solid`, `rect`, `ellipse`, `path`, `svg`, `card`, `text`.
- Media and data: `image`, `animated_image`, `video`, `audio`, `captions`,
  `waveform`, `spectrum`, `chart`.
- Stateful: `simulation`.
- Composition: `group`, `sequence`, `loop`, `freeze`, `time_remap`, `series`,
  `transition_series`, and nested `scene`.

All layers have stable `id`, `enabled`, `from_frame`, optional
`duration_in_frames` and `trim_start`; visual layers add `transform`, `mask` and
`blend`. Layer IDs are unique inside a scene, nested scenes own a separate ID
namespace, assets referenced by media/data layers must exist with the matching
asset kind, and chart prop references and text placeholders must resolve.

Input props have typed `PropSpec` declarations (`string`, `number`, `integer`,
`boolean`, `color`, `enum`, `array`, `object`) with defaults, required flags,
choices, ranges, item types and descriptions. `resolve_props()` rejects unknown
props, validates overrides, fills defaults and reports missing required props.
`metadata` can bind `width`, `height`, `fps` and `duration_in_frames` to declared
positive props, producing `ResolvedMetadata` at render time without mutating the
document. Text templates use `{prop}` placeholders; `{{` and `}}` escape literal
braces. Unknown placeholders fail validation.

Validation accepts current version-1 documents and unversioned legacy documents;
`migrate_document`/`migrate_file` normalize legacy `duration` in seconds, legacy
props, layer encodings, asset `type`, metadata key aliases and schema version.
Malformed documents, duplicate IDs, invalid asset paths (absolute, backslash,
`..`, `.` segments), invalid easing keys, invalid gradients/masks and unknown
types are rejected. `SceneRegistry` scans `*.scene.json` roots recursively,
returns sorted summaries and records invalid documents as error summaries instead
of aborting discovery.

## Time semantics

Timeline spans are half-open integer frames. Evaluation is random-access: any
frame can be evaluated from its own time, seed, props and declared assets rather
than requiring sequential playback.

- `from_frame` may be negative. A negative offset places the layer's local time
  before zero; parent offsets are added through nested scopes.
- Parent offsets and clipping combine through nested groups/sequences/loops;
  children only render inside their parent's active interval and the scene's own
  half-open duration. The final frame is `duration_in_frames - 1`.
- `trim_start` shifts content time while the layer starts at its declared
  `from_frame`; duration clips the visible span.
- `loop` repeats its children over `loop_duration_in_frames`, optionally limited
  by `times`.
- `freeze` holds one child frame for the layer's span.
- `time_remap` samples its child with a `NumberTrack` mapping parent time to
  child time.
- `series` lays items end-to-end with explicit durations; items may be separated
  in time by layering additional sequences. Overlapping siblings are allowed and
  render in document order.
- `transition_series` supports `dissolve`, `wipe`, `slide`, `push`, `dip` and
  `luma` with direction, ease, color and exact overlap durations. Validation
  rejects a transition on the final item, a transition longer than either
  adjacent item, and transitions causing non-adjacent overlap.
- Nested `scene` layers host an independent clock and input props inside a
  normalized box with fit mode.

## Animation, design and typography

- Numeric channels accept literals, `NumberTrack` keys or deterministic
  `noise`/`random` sources. Color channels accept literals or `ColorTrack`.
  Tracks require strictly increasing keys and support clamped or linear
  extrapolation.
- Easing uses the project-wide `Ease` model: named holds/eases, cubic bezier and
  spring parameters. Seeded noise is deterministic value noise; random values use
  frame buckets so evaluation remains random-access. Seeds are mixed with scene
  and layer identity via deterministic hashing.
- Transforms apply normalized position (`x`, `y`), scale, rotation, opacity and
  normalized pivot anchors (`anchor_x`, `anchor_y`, default `0.5`, clamped to
  `[0, 1]`). The anchor is the point placed at `(x, y)`: rotation and scale
  pivot around it. With `dx = 0.5 - anchor_x`, `dy = 0.5 - anchor_y` and
  `s = scale`, `θ = rotation`, the compiled picture centre is
  `picture_x = x + s(cosθ dx + sinθ dy)` and
  `picture_y = y + s(-sinθ dx + cosθ dy)`. With the default anchor this
  preserves legacy placement; with a custom anchor, translation keeps the
  anchor at `(x, y)`. `compile_scene()` keeps these transforms as native
  `Picture` keys and accounts for non-centred anchor rotation/scale when
  computing dynamic picture placement.
- Masks support ellipse/rectangle geometry, feather and inversion; blending
  supports `normal`, `screen`, `multiply` and `add`.
- Gradients are linear or radial with ordered stops; fills accept literal
  colors, color tracks or gradients. Paths render SVG path data inside a
  normalized/viewBox box with fills, strokes, caps/joins and animated trim start
  and end. Raw SVG markup is rendered safely without document types/entities.
- Text supports font families, optional font files/indexes, size, weight,
  italics, line height, spacing, color tracks, alignment/vertical alignment,
  wrapping, shrink-to-fit, outline and shadow. Missing font files or missing
  glyphs degrade through deterministic fallback behavior with warnings; a
  bilingual fixture exercises Chinese/English titles across aspect ratios and a
  missing-font case. Captions render multi-cue styled text with optional
  outlines, boxes, alignment, position, fade-in/out in absolute milliseconds and
  per-cue styling.
- `CardLayer` compiles to the existing project `Card` effect; cards are baked or
  rendered through the same project pipeline as other leaf content.

## Media, data, simulation and charts

- Assets are declared with relative POSIX paths and optional SHA-256
  fingerprints. Paths are validated; fingerprint mismatches, missing assets and
  unreadable media raise explicit errors. Assets are validated before rendering.
- `ImageLayer` supports contain/cover/stretch fit and nearest/bilinear/lanczos
  interpolation. `AnimatedImageLayer` decodes GIF/animated images with loop and
  playback-rate controls. `VideoLayer` decodes through PyAV/FFmpeg with source
  offset in rational seconds, fit, looping, sampling modes and optional audio.
  Audio layers support rational source offsets, volume, fades and multi-layer
  mixing. Variable-frame-rate video and GIF inputs are tested.
- `WaveformLayer` renders amplitude bars either over a moving window or the full
  asset; `SpectrumLayer` renders log/linear frequency bands from an audio window
  with configurable dB floor. Their time-varying output is deterministic and
  cached per frame.
- `SimulationLayer` is an explicit stateful particle simulation. It refuses to
  construct without `preroll` or `checkpoint`. Preroll advances the deterministic
  simulation from frame zero; checkpoints capture particle state plus a config
  digest (excluding the replaced preroll/checkpoint carriage fields) and can be
  resumed exactly with `preroll=None`. Stale digests, wrong particle counts and
  out-of-range checkpoints fail explicitly. Capturing is exposed through
  `capture_simulation_checkpoint`, and `simulation_config_digest` identifies the
  physical configuration.
- `ChartLayer` renders bar, line, area and pie charts with static data or
  `data_from_prop` arrays, colors, axes, grids, values, titles, padding, max
  value and animated progress. Charts are native editable records and participate
  in scaling, transforms and masks.
- Cancellation is supported through a boolean, callable or event-like object
  and is checked during evaluator/render loops and external subprocess waits.
  Cancellation cleans temporary outputs and leaves destination files untouched.

## Python and TypeScript authoring plus player

`openscissors.scene.builders` provides validated builders for every layer type,
transforms (including `anchor_x`/`anchor_y`), masks, gradients, tracks, easing
(including bezier and spring helpers), props/specs, metadata, assets and scenes.
The TypeScript SDK in
`src/openscissors/scene/sdk/scene.ts` mirrors the same record shapes, naming,
numeric normalization, rational formatting, color normalization and canonical
JSON. `sdk/fixture.ts`/`emit-fixture.ts`, `sdk/workflow-fixture.ts`/
`emit-workflow-fixture.ts` and the parity tests execute the TypeScript SDK with
Node and assert that Python and TS canonical records are identical for both the
multi-layer authoring fixture and the title/chapter-card/lower-third/nested
composition workflow fixtures. The workflow fixtures are also saved, reopened
offline without Node and translated from equivalent TSX with exact native
pixel equality (see Verification).

## Native controls for review desks and agents

`openscissors.scene.patch.native_controls(scene)` returns a deterministic,
JSON-serializable control inventory (`schema_version: 1`) built from the
canonical scene document without executing code:

- `layers` (flat pre-order) and `hierarchy` (nested tree with `children`
  nodes), plus `layer_paths` and per-layer timing (`from_frame`,
  `duration_in_frames`, `trim_start`, `end_frame`) and `editable_paths` for
  enabled/timing fields.
- `anchors`, `paths`, `masks`, `easing_curves`, `props`, `reusable_props`,
  `assets`, `canvas`, `metadata` and `scene` summary.
- Every control reports JSON paths accepted by `patch_scene()`. Easing curves
  cover transform, colour, path trim, mask and series-transition channels and
  include `value_editable_path`/`ease_editable_path` for each keyframe; masks
  and path geometry expose shape/stroke/trim controls with editable paths;
  transform channel summaries and anchor entries include anchor paths; reusable
  props cover root `props.<name>.default` and nested scene prop assignments.
- `props` entries include `editable_path` (`props.<name>`) and
  `default_editable_path` (`props.<name>.default`), and root
  `reusable_props[0].editable_paths` maps prop names to the patchable default
  path.

### CLI, MCP and review desk surfaces

- CLI: `openscissors motion scene controls SCENE` loads the scene with the same
  validation and path handling as `motion scene show`, prints the
  `native_controls(scene)` inventory plus the resolved scene `path` and
  canonical SHA-256 `digest`, and never executes project code.
  `motion scene patch SCENE --set PATH=JSON` applies the reported editable
  paths.
- MCP (the same six tools): `query(kind="scenes", options={"action":
  "controls", "scene": "<path or id>", "props": {...}, "directory": "."})`
  resolves the project-local scene under the project root, validates optional
  props overrides consistently with `show`/`metadata`, and returns `controls`
  (the `schema_version: 1` inventory), `scene`/`scene_path`, `scene_digest`,
  `effective_metadata` and `resolved_props`; invalid props or escaping paths
  fail as tool errors. `edit(action="scene_patch", scene=..., patches={...},
  dry_run=..., expected_revision=...)` validates and atomically writes scene
  patches.
- Review desk (`desk.py` / `desk.html`, loopback only): `GET /api/desk/scenes`
  lists project-local scenes through `SceneRegistry` under the desk root;
  `GET /api/desk/controls?scene=...` returns `native_controls` with
  format/protocol, scene path, canonical `scene_digest`, active project
  revision/digest and the scene document; `POST /api/desk/controls` accepts a
  project-relative scene path and `patches` assignments (plus optional
  `dry_run`, `expected_revision`, `expected_scene_digest`/`expected_digest`),
  validates with `load_scene` + `patch_scene_many`, rejects traversal/absolute
  paths, non-finite values, unknown paths and stale revision/digest, and writes
  atomically under a file lock inside the project root. The desk Controls tab
  lists local scenes, shows layer hierarchy, anchors, paths, masks, easing
  curves and reusable props, and edits a selected control's JSON value through
  the same API with validation/conflict feedback. See [DESK.md](DESK.md) for
  endpoint details and verification.

`studio.py` exposes `ScenePlayer` in Python and ships `sdk/player.js`, a
dependency-free runtime with a core controller and DOM wrapper. The JS player
provides deterministic frame seek/step/play/advance/loop/rate handling, event
subscriptions, keyboard controls in the DOM wrapper, configurable frame sources
and resizing. Python `ScenePlayer` provides events, stepping/playback, advance,
render/raw render, recover, prop updates, dynamic resize, thumbnail bytes, embed
config/HTML and context-manager cleanup. Two player instances maintain
independent state, and render/source errors emit error events and can recover
without corrupting other players.

## Compilation to the project pipeline

`compile_scene()` translates a scene into ordinary OpenScissors timeline records
under a single project with deterministic media outputs:

- Native project records are emitted for solid fills, project cards, captions
  cues and audio clips; captions compile into the sequence's ordinary `cues` (the
  report's `cues` field is their count).
- Static leaf content is rasterized to content-addressed PNGs under the media
  directory. Dynamic transforms and masks remain native `Picture` key data on the
  compiled clip, so common animation stays editable rather than premultiplied
  into baked pixels.
- Loops, freezes, time remaps, series/transition series, nested scenes and other
  timing constructs are flattened/baked as required into project clips with
  exact frame spans and source mappings.
- Where possible, audio layers compile to native audio clips on the audio track
  instead of baked files. Compiled project documents are deterministic and
  round-trip through the project model; generated media is content-addressed and
  kept outside undo duplication.

The compile report lists each compiled layer, clip/asset IDs, spans, whether it
was baked and why, plus warnings.

## Rendering, previewing and deployment

`render.py` exposes:

- `render_still`: direct evaluator still PNG with frame, dimensions, alpha and
  warnings.
- `render_frames`: numbered RGBA PNG sequence over a half-open range, with atomic
  installation and cleanup.
- `render_overlay`: transparent or opaque video (`prores4444`, `ffv1`, `png`),
  optional audio, FFmpeg encoding and cancellation cleanup. FFV1 output is
  suitable for lossless chunk pipelines and matches direct RGBA evaluation.
- `render_audio`: compiled audio bus rendered to PCM/container formats through
  the project audio graph.
- `render_video`: compile to the ordinary project and render through the planner,
  compositor, captions and muxer; silent or muxed output is supported.
- `ScenePreview`: cached random-access preview frames, loop/wrap handling,
  dimension overrides, transparent background and progress. Both preview disk
  cache and studio thumbnails include the canonical scene digest so patches or
  prop changes cannot return stale frames.

All output writes are atomic where possible, temporary files are removed on
failure/cancellation, existing outputs require `overwrite=True`, and progress
callbacks receive `{"phase", "rendered", "total"}` payloads.

`deploy.py` adds horizontal chunk rendering and delivery:

- A scene/frame range is split into bounded chunk jobs; each chunk renders
  lossless RGBA (FFV1) deterministically and a worker executes, validates,
  retries and caches chunk results. Chunk joins are verified pixel-for-pixel
  against a continuous direct evaluation, then encoded and optionally muxed with
  audio.
- `DirectoryQueueAdapter` provides a filesystem queue for local/manual workers;
  `HttpQueueAdapter` implements an explicit HTTP queue contract (`POST /jobs`
  with `{"job": ...}`, status/result/output polling, cancel, bearer auth) and
  never logs secrets. Submission, polling, timeout or cancellation errors cancel
  all pending adapter jobs before propagating.
- Retry policies distinguish retryable failures and record attempts per chunk.
- `bundle_scene` produces a deterministic directory or `.zip` containing scene
  JSON, manifest and declared assets/fonts with content digests, rejecting path
  escapes and asset fingerprint mismatches. `verify_bundle` validates manifest,
  scene and file digests.

`SceneStudio` provides a composition browser over `SceneRegistry`, safe/open,
prop inspector and updates, timeline and layer path inspection, validated
in-property patching, playback controls, responsive resize/aspect handling,
hot reload (`refresh` with change detection), durable thumbnail cache, embed
config/HTML and recovery after invalid scenes or failed resize. Invalid files
are surfaced with their parse error without crashing the session.

## CLI reference

Legacy commands are unchanged:

```
openscissors motion init DIRECTORY
openscissors motion list DIRECTORY [--entry index.tsx] [--browser PATH]
openscissors motion bake DIRECTORY COMPOSITION ASSET [options]
```

New native scene subcommands (all output JSON through the shared CLI):

```
openscissors motion scene list [ROOTS...]
openscissors motion scene show SCENE
openscissors motion scene controls SCENE
openscissors motion scene validate SCENE
openscissors motion scene migrate SCENE [--output PATH]
openscissors motion scene patch SCENE --set PATH=JSON [--output PATH]
openscissors motion scene preview SCENE OUTPUT --frame N [--loop] [--prop KEY=JSON]
openscissors motion scene still SCENE OUTPUT [--frame N]
openscissors motion scene frames SCENE DIR --start N --end N [--pattern ...]
openscissors motion scene overlay SCENE OUTPUT [--start N] [--end N] [--codec ...]
openscissors motion scene audio SCENE OUTPUT [--codec pcm_s16le]
openscissors motion scene video SCENE OUTPUT [--preview] [--no-mux-audio]
openscissors motion scene compile SCENE [--output PATH] [--media-dir motion-media]
openscissors motion scene chunked SCENE OUTPUT [--chunk-size N] [--workers N]
openscissors motion scene bundle SCENE OUTPUT [--overwrite]
```

Common render options include `--root`, `--width`, `--height`, `--transparent`,
`--overwrite`, `--props FILE` and repeated `--prop KEY=JSON`. Errors are printed
as JSON on stderr with exit code 1; successful results print one JSON object on
stdout.

## Verification

`tests/test_motion_native.py` contains 15 deterministic synthetic tests (FFmpeg,
PyAV and Pillow where media encoding/decoding is required, and Node for the JS
player harness):

- `test_python_and_typescript_authoring_emit_same_record`
- `test_schema_validation_roundtrip_migration_and_dynamic_metadata`
- `test_timing_sequences_offsets_clipping_negative_overlaps_final_frames`
- `test_series_loops_freeze_trims_time_remap_transitions`
- `test_design_typography_paths_svg_gradients_masks_blending`
- `test_bilingual_titles_aspect_ratios_font_fallback_missing_font`
- `test_media_assets_sync_audio_waveform_spectrum_vfr_gif_errors_cancel`
- `test_stateful_simulations_preroll_and_checkpoints`
- `test_chart_nested_scene_and_seeded_rendering`
- `test_studio_browser_inspector_timeline_hot_reload_thumbnails_embed`
- `test_two_players_independent_events_error_recovery_responsive`
- `test_js_player_runtime_core_and_dom_stub`
- `test_render_still_frames_overlay_audio_muxed_and_cancel`
- `test_deploy_chunk_join_equals_continuous_and_retries_directory_queue`
- `test_http_cloud_queue_adapter_and_bundle`

`tests/test_motion_parity.py` adds 8 fast deterministic tests: Python/TS
canonical equality for the four workflow fixtures (`node
sdk/emit-workflow-fixture.ts`), canonical round-trips, offline reopening with
Node/subprocess entry points denied, passive translation that never executes
project code, `native_controls` hierarchy/anchors/paths/masks/curves/props plus
patch round-trips for root and nested scenes, and the CLI `motion scene
controls` argument parsing, inventory/path/digest output and failure path.
`tests/test_mcp_motion_scoring.py` additionally exercises the MCP
`query(kind="scenes", action="controls")` inventory, scene path/digest metadata,
props resolution and escaping-path rejection while keeping the six-tool surface
unchanged. `tests/test_review_desk.py` covers the desk scene listing, controls
GET, dry-run and applied patches, traversal/unknown-path/non-finite/stale
rejection and Controls-tab HTML/JS wiring; details are in
[DESK.md](DESK.md).

`tests/test_motion_workflows.py` adds 7 deterministic tests (about 4s) covering
the title, chapter-card, lower-third and nested composition workflows:

- out-of-order seeks, frame origins, half-open spans, spring values and
  overshoot, composite pivot math, alpha edges and mask feathering;
- sequence offsets, trim starts, nested clock alignment (30fps outer / 24fps
  inner), nested prop overrides and frame boundaries;
- anchor slide clamping, CJK typography with a real Noto Sans SC font when
  available (test skips when no CJK font exists), missing-font errors and
  translated CJK TSX pixel parity;
- asset errors (missing/corrupt), cancellation during evaluation and render
  (no partial outputs), and render-still equality with evaluator RGBA;
- audio sample sync across frame origin, source start and trim, including
  compiled source offsets and rendered PCM peak position;
- TSX translation pixel parity against a native scene for frames spanning
  entry, trim, sequence and exit;
- translation boundaries/rejections: dynamic child expressions, unsupported
  tags, group opacity fallback, overdamped springs, media trim fields and
  looping/playback-rate rejections.

Run:

```
.venv/bin/ruff check src/openscissors/scene/anim.py src/openscissors/scene/builders.py \
  src/openscissors/scene/compile.py src/openscissors/scene/patch.py \
  src/openscissors/scene/remotion_translate.py src/openscissors/scene/schema.py \
  tests/test_motion_parity.py tests/test_motion_workflows.py tests/test_remotion_runtime.py
.venv/bin/python -m pytest -q tests/test_motion_native.py tests/test_remotion_coverage.py \
  tests/test_motion_parity.py tests/test_motion_workflows.py tests/test_remotion_runtime.py
```

The targeted suite (including the new runtime stub and opt-in test module)
measured 41 passed, 1 skipped in 11.67s on 2026-12-20; the skipped test is the
opt-in real pinned Remotion runtime comparison documented in
[REMOTION_COVERAGE.md](REMOTION_COVERAGE.md). The native-controls wiring (CLI
`motion scene controls`, MCP scene query action `controls`, desk
`/api/desk/scenes` and `/api/desk/controls`) was verified the same day with
`.venv/bin/python -m pytest -q tests/test_motion_parity.py
tests/test_review_desk.py tests/test_motion_workflows.py tests/test_cli.py
tests/test_mcp_motion_scoring.py` (28 passed in 9.26s), `ruff check` on the
changed Python files and tests (all checks passed), and `node --check` on the
extracted `desk.html` script. Those automated native/workflow
fixtures are synthetic and do not claim real-footage visual quality or
CPU-vs-browser performance parity. The native evaluator is a CPU software
compositor; leaf raster caching is content-based and bounded per evaluator, and
typed schema validation intentionally rejects malformed/non-finite inputs rather
than repairing them.
