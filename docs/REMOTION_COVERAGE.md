# Remotion 4.0.549 compatibility coverage

OpenScissors keeps a pinned compatibility surface for Remotion 4.0.549 next to
the native scene engine documented in [MOTION_NATIVE.md](MOTION_NATIVE.md). The
compatibility layer has four independent parts:

1. A machine-readable inventory of the public Remotion surfaces OpenScissors
   tracks, pinned to 4.0.549, with per-item execution mode, evidence and known
   differences.
2. Passive project inspection and preservation plus an explicit trust store.
3. A fail-closed worker protocol with a user-provided, version-pinned runtime,
   explicit installation plan/execution, environment diagnostics and sandboxing.
4. A static TSX translator and a durable frozen-fallback lifecycle.

No upstream Remotion package, binary, source file, media or browser runtime is
bundled in this repository, and the default test suite never downloads or
installs packages. `pinned_release.network_verified` remains `false` in the
inventory; the 4.0.549 pin comes from the repository's local starter manifest
and the documentation surfaces named in `ROADMAP.md`. A separate, opt-in
external validation (below) was executed against a temporary user-provided
runtime outside the repository; its packages and browser are neither committed
nor required by ordinary tests. Review Remotion's license terms before
distributing a runtime or code.

## Inventory

`src/openscissors/scene/remotion_inventory.json` contains 73 items. Each item
records `id`, `family`, `surface`, `name`, `package`, `version`,
`execution_mode`, `test_project`, `exercise`, `editable_fields`,
`known_differences`, `cost`, `license`, `evidence_status`, `evidence` and
`coverage_claimed`; frozen items additionally record `fallback_verified`.
`validate_inventory()` enforces schema/version consistency, unique IDs, valid
family/surface/mode/status values, evidence rules and that the embedded counts
equal the derived counts. `load_inventory()` is cached; `refresh=True` reloads
from disk. `inventory_counts()`, `inventory_query()` and `inventory_report()`
expose the data to Python and CLI/machine clients.

### Counts by execution mode

| Mode | Count | Claim rule |
| --- | ---: | --- |
| `native` | 54 | Evidence-tested native implementation, `coverage_claimed: true` |
| `managed` | 9 | Requires the pinned upstream runtime; not executed in this environment (`runtime-absent`) |
| `frozen` | 5 | Durable playback-only fallback verified; never claims native coverage |
| `missing` | 5 | Documented exclusion or gap (`not-implemented`) |
| **Total** | **73** | |

Only the 54 native items claim coverage. The 5 frozen items have
`fallback_verified: true` and `evidence_status: "tested-fallback"`. The 9
managed items are marked `evidence_status: "runtime-absent"` with evidence text
starting `not executed:`, and the 5 missing items are documented exclusions.
The inventory also defines a `protocol-tested` evidence status for local stub
protocol validation, but no managed item is upgraded to it: protocol/diagnostic
tests use deterministic stubs and do not prove upstream Remotion execution.

### Families

| Family | Total | Native | Managed | Frozen | Missing |
| --- | ---: | ---: | ---: | ---: | ---: |
| `composition_timing` | 11 | 11 | 0 | 0 | 0 |
| `design_movement` | 5 | 5 | 0 | 0 | 0 |
| `media_data` | 9 | 7 | 1 | 0 | 1 |
| `extensions` | 13 | 4 | 3 | 5 | 1 |
| `studio_player` | 11 | 9 | 1 | 0 | 1 |
| `rendering_deployment` | 24 | 18 | 4 | 0 | 2 |
| **Total** | **73** | **54** | **9** | **5** | **5** |

### Surfaces

| Surface | Total | Native | Managed | Frozen | Missing |
| --- | ---: | ---: | ---: | ---: | ---: |
| `api` | 25 | 21 | 1 | 2 | 1 |
| `player` | 3 | 2 | 1 | 0 | 0 |
| `renderer` | 17 | 12 | 3 | 0 | 2 |
| `cli` | 7 | 6 | 1 | 0 | 0 |
| `studio` | 8 | 7 | 0 | 0 | 1 |
| `package` | 13 | 6 | 3 | 3 | 1 |
| **Total** | **73** | **54** | **9** | **5** | **5** |

### Exclusions

The inventory's published exclusions are:

- Arbitrary React hooks, DOM layout/measurements and browser-only APIs are not
  emulated natively; they require the managed runtime or frozen fallback.
- Upstream Remotion packages and binaries are never bundled or auto-installed.
- Provider-specific cloud functions (AWS Lambda, GCP Cloud Run) are excluded;
  the generic HTTP queue adapter is tested instead.
- Network font fetching and network media inputs are excluded.
- The live browser Studio GUI and upstream React Player component are not
  bundled; the headless Studio and native JS player surfaces are provided.

## Passive preservation, fingerprinting and trust

`remotion.py` never executes project code while opening or inspecting a
project:

- `project_files()` enumerates project files in deterministic order. The
  fingerprint is SHA-256 over the entry and all project files except paths
  under `.git`, `node_modules`, `.osc`, `motion-media`, `dist`, `build`, `out`
  and `__pycache__`. `input-props.json`/`props.json`, assets, lockfiles,
  `package.json` and TSX sources are therefore covered; trust/runtime metadata
  in `.osc` is not.
- `inspect_project()` reports the editable source fingerprint, entry, lockfiles,
  props files, declared pins, file list and editable props, with
  `execution: "none"` and `originals_modified: false`. Original TSX, assets,
  lockfiles and props are read-only inputs and are never rewritten. It parses
  only the JSON props file and manifest metadata; it does not import or run
  scripts, hooks or installers. `read_editable_props()` reads a JSON object and
  rejects non-finite constants.
- `trust_project()` records the current fingerprint and entry in
  `.osc/remotion-trust.json` atomically. `is_trusted()` and `require_trust()`
  compare the current fingerprint against the stored record or an explicit
  `trusted_fingerprint`. Any source/asset/props/lockfile edit invalidates trust
  until the user trusts the new fingerprint again. `revoke_trust()` removes a
  specific record. Discovery/render always require trust; `trust_store=False`
  requires an explicit matching fingerprint.
- Trust is required before the worker path, including request validation,
  diagnostics, sandbox checks and process launch.

## Runtime diagnostics, explicit configuration and installation

`runtime_diagnostics()` is read-only and reports:

- declared `remotion` and `@remotion/cli` pins from `package.json`, exact-pin
  check, lockfile presence and detected versions;
- candidate runtime location precedence: explicit `runtime_dir`, then
  `.osc/remotion-runtime.json`, then the project itself; installed package
  manifests, CLI entry `node_modules/@remotion/cli/remotion-cli.js` and exact
  4.0.549 checks;
- Node executable presence and version, browser presence/source, project entry
  presence, lockfile pins, configured runtime, source fingerprint, policy and
  blockers/warnings.

The only subprocess diagnostics may run is `<node> --version`; it never runs
project scripts or packages. Tests monkeypatch `subprocess.run` and assert the
only command executed by diagnostics/inspection is `node --version`, that
`package.json` lifecycle scripts are not triggered and that a planted marker
file is never created. Missing runtime directory/package, mismatched versions,
imprecise pins such as `^4.0.549`, missing CLI entry, missing Node, missing
browser, invalid runtime config schema and missing entry all produce explicit
blockers and `ready: false`.

Runtime selection is explicit: `use_runtime()` validates that the directory
exists, contains exact 4.0.549 `remotion` and `@remotion/cli` packages and CLI
entry, validates optional Node and browser paths, then atomically writes
`.osc/remotion-runtime.json` with `installed_by_openscissors: false`.
`clear_runtime_config()` removes it. `load_runtime_config()` returns the saved
configuration; unsupported schema versions are surfaced as diagnostics blockers.

`install_plan()` is plan-only and `install_runtime()` runs only when both
`execute=True` and `confirm=True`:

- Plans are generated for `npm`, `pnpm` or `yarn` (detected from lockfiles or
  requested explicitly); commands include `--ignore-scripts` and never run
  package lifecycle scripts.
- A plan is blocked unless `package.json` pins both Remotion packages to exact
  4.0.549. Plans have `executes_automatically: false`, `executed: false` and a
  note that installation is never triggered by opening/reading/diagnostics.
- Execution runs the planned package-manager command in an isolated temporary
  HOME/TMPDIR/cache with a scrubbed environment containing only `PATH`, `HOME`,
  `TMPDIR`, `LANG`, `LC_ALL`, `TZ` (plus `NPM_CONFIG_CACHE` for npm). Secrets in
  the parent environment are not passed through. The plan never downloads a
  browser automatically.
- Installation failures raise `RemotionRuntimeError` with captured output; no
  install is attempted when blocked or unconfirmed. Tests use fake package
  managers and injected subprocess handles, so no network access occurs.

## Worker protocol and sandbox

`run_worker_request()` is the single worker execution entry point. The protocol
is `openscissors-remotion-worker/1` against `REMOTION_VERSION = "4.0.549"`.

### Request contract

Requests are JSON objects accepted only from a fixed key set: `kind`, `entry`,
`composition`, `props`, `output_name`, `codec`, `pixel_format`, `transparent`,
`muted`, `frame_range`, `idempotency_key`, `probe`. Validation rejects unknown
fields, non-JSON/non-finite values, unsupported kinds (only `discover`, `render`,
`probe`), absolute/traversal entries, non-object props, missing render
composition, unsafe `output_name` paths and invalid `frame_range` values
(non-integers, booleans, negative, empty or reversed). `render_composition()`
derives a deterministic idempotency key from the request fields and
composition.

### Process contract

The Python driver and built-in worker communicate with newline-delimited JSON on
stdout:

1. Worker emits a `ready` event with the matching protocol and 4.0.549 version.
   No other event may precede `ready`.
2. Worker emits zero or more `progress`, `log` and `composition` events.
3. Worker finishes with a `result` event containing boolean `ok`, or an `error`
   event with string `code`/`message` and optional `retryable`.

Malformed JSON/events, unknown event types, version/protocol mismatch, events
before ready, missing ready/result, non-zero exit, worker error events, result
errors, timeouts and cancellation raise typed errors
(`RemotionProtocolError`, `RemotionWorkerError`, `RemotionTimeoutError`,
`InterruptedError`). Process groups are killed on timeout/cancel/cleanup.
Discovery result normalization accepts `durationInFrames`, adds
`duration_in_frames`, defaults `version` to 4.0.549, defaults props/folder and
rejects duplicate composition IDs or version mismatches.

The optional worker script is supplied explicitly for local stubs/tests;
otherwise `sdk/remotion_worker.mjs` is used. The built-in worker keeps stdout
strictly for protocol JSON (third-party logs are redirected to stderr), checks
protocol/request fields, validates the entry inside the project, requires the
pinned runtime's CLI entry and loads `@remotion/bundler` and `@remotion/renderer`
via `createRequire` from the runtime. It locates Chrome Headless
Shell/Chrome from `REMOTION_BROWSER_EXECUTABLE` or runtime/project `.remotion`
directories, optionally prepends a runtime `browser-libs` directory to
`LD_LIBRARY_PATH`, and stages a project without bundled `node_modules` into the
writable work directory with a symlink to the runtime modules. It supports
`probe`, `discover` (`bundle` + object-form `getCompositions`) and `render`
(`bundle` + object-form `selectComposition` + `renderMedia`, mapping exclusive
`frame_range` end to upstream's inclusive range and mapping
`prores4444`/`prores`/`h264`/`h265` settings, using PNG frames for ProRes so
transparent pixels keep alpha). It explicitly rejects `ffv1` and directs callers
to the native chunk renderer. Default tests exercise the protocol and driver
with deterministic local stubs; the opt-in external validation below exercises
these upstream calls with a real pinned runtime.

### Isolation and output handling

`run_worker_request()` requires at least one isolation backend and fails closed
with `RemotionIsolationError` otherwise. Two Linux backends are attempted:

- Prefer `bubblewrap` (`bwrap`). It read-only binds system directories, Node,
  the project (`/project`) and runtime (`/runtime`, or inside `/project` when
  colocated), writable-binds an isolated work directory (`/work`) with
  `home`, `tmp`, `out` and `worker` subdirectories, mounts a private `/tmp`,
  enables `--unshare-net`, `--unshare-pid`, `--die-with-parent`, clears the
  environment and sets only clean `PATH`, `HOME=/work/home`,
  `TMPDIR=/work/tmp`, `LANG`, `LC_ALL`, `TZ` and cwd `/work`. The worker test
  verifies project/runtime writes fail, work/output writes succeed, host
  `/tmp` and `/etc/passwd` reads fail, a local TCP listener receives no
  connection, and only clean environment keys (plus Node's `PWD` report) are
  visible.
- If `bubblewrap` is unavailable, the current implementation falls back to
  `unshare -rn` with the same clean environment and isolated working directory.
  **Limitation:** the `unshare-net` fallback isolates the network namespace,
  environment and working directory, but does not perform the bubblewrap
  read-only mount setup, so project/runtime files remain visible to the worker
  through the host filesystem. Deployments requiring strict filesystem
  confinement must ensure `bwrap` is available or run on a platform with
  equivalent mount isolation. The test environment has working bubblewrap, and
  the tests assert the strict bubblewrap behavior.

Secrets are scrubbed from the child environment. Tests place
`OPENSCISSORS_SECRET` and `CLOUD_API_TOKEN` in the parent, run a probe worker
that checks for the secret marker and reports environment keys, and assert the
secret is absent. A second worker prints the missing secret fallback marker to
stderr and an error event; the raised `RemotionWorkerError` message, stderr and
events contain `NO_SECRET` and never the real secret value.

`discover_compositions()` and `render_composition()` clean the temporary work
directory in `finally` blocks. Render output must be a relative path that stays
inside the sandbox output directory and actually exists; Python copies it to a
temporary sibling of the destination and atomically installs it, refusing
overwrite when requested. Tests cover ok, missing output, path escape,
overwrite refusal, missing parent, invalid range/options, worker error, crash,
timeout, cancellation, missing runtime, missing backend and protocol
violations. Default CLI/worker tests use deterministic `*.mjs` stubs and a dummy
browser file; no real browser is launched by the fast suite.

## Real pinned runtime validation (external, opt-in)

`tests/test_remotion_runtime.py::test_real_pinned_remotion_runtime_fixture_evidence`
runs only when `OPENSCISSORS_TEST_REMOTION_RUNTIME=1` (or true/yes) and
`OPENSCISSORS_REMOTION_RUNTIME_DIR` points to a user-provided pinned runtime; it
also honors `OPENSCISSORS_REMOTION_BROWSER`, `OPENSCISSORS_TEST_CJK_FONT` and
`OPENSCISSORS_NODE`, and skips when Node, the browser, strict bubblewrap or a
CJK font is unavailable. It never downloads or installs anything. The runtime
used for this evidence was staged outside the repository at
`/tmp/r5-remotion-runtime`:

- Node.js v24.18.1; `remotion@4.0.549` and `@remotion/cli@4.0.549`;
  `react`/`react-dom` 18.3.1.
- Chrome Headless Shell `158.0.8127.2-remotion-v3` (linux64) with browser
  shared libraries under `/tmp/r5-remotion-runtime/browser-libs`.
- Fonts: `NotoSansSC-Regular.otf` copied explicitly into the fixture project's
  `public/fonts/` and loaded via `FontFace`; DejaVu Sans for the comparison.
- Isolation: strict `bubblewrap` (`bwrap`) with network disabled.

Command (run 2026-12-20):

```
OPENSCISSORS_TEST_REMOTION_RUNTIME=1 \
OPENSCISSORS_REMOTION_RUNTIME_DIR=/tmp/r5-remotion-runtime \
.venv/bin/python -m pytest -q -s \
  tests/test_remotion_runtime.py::test_real_pinned_remotion_runtime_fixture_evidence
```

Result: `1 passed in 36.38s`; an independent integrator rerun on the same
runtime measured `1 passed in 41.07s` with the same parity metrics. The test
printed one `R5_REAL_RUNTIME_EVIDENCE {...}` JSON line. The fixture project (`R5Real`, 160x90,
30fps, 12 frames) is authored in real TSX: a `delayRender` handle waits for
fonts and an explicit `Img` asset load (plus 60ms), then renders an interpolated
card with `Easing.out(Easing.cubic)` translate/scale and opacity, a `Sequence`
(`from=3`, `durationInFrames=6`, `trimBefore=1`) animating an amber child with
`spring(...)`, a 24x24 badge `Img`, and CJK text `"林薇"` in Noto Sans SC 18px.
The test compares the actual pinned browser worker against a manually authored
equivalent native scene.

Measured evidence (real runtime, synthetic fixture):

- Discovery/render succeeded through the built-in worker and strict sandbox:
  discover 7.035s, render 7.373s. Render produced a transparent ProRes 4444
  (`yuva444p10le`) `.mov` decoded to 12 RGBA 90x160x4 frames. Event order was
  `ready`, 15 `progress` events and `result`; discovery reported composition
  `R5Real`, 160x90, 30fps, 12 frames.
- Shape parity excluding text (`card | amber | badge` masks): shape coverage IoU
  min 0.9481, mean 0.9550; class IoU min/mean: card 0.9455/0.9553, amber
  0.8952/0.9541, badge 1.0/1.0. Card centroid delta max 0.563px; amber centroid
  delta max 0.675px. Amber is visible on exactly frames 3-8 in both runtimes.
- Alpha parity outside the text region: mean absolute alpha difference max
  1.630/255 across the 12 frames (max per-pixel difference 188 at shape edges
  from browser vs software antialiasing). Full-frame mean absolute alpha
  difference max 6.241/255 because of the text layout difference below.
- Text/CJK layout difference (recorded, not hidden): runtime text mask IoU
  0.3032 vs native; ink pixels runtime 359 vs native 333; runtime text bbox
  x90-124 y63-80 vs native x90-125 y58-75; mean centroid delta x -0.14px,
  y +5.17px (browser CSS line box/baseline places 18px Noto Sans SC lower than
  native `valign: "top"` Pillow metrics). Full-frame coverage IoU is 0.8110
  because of this text difference. Tune CSS `lineHeight`/placement or accept the
  offset when translating browser-authored text; this remains a measured parity
  difference.
- Failure behavior: mode probing a missing asset failed with
  `render_failed: badge load failed` (7.075s); network-denied mode probing
  `https://example.com/r5-real` failed with
  `render_failed: network blocked: Failed to fetch` (6.944s), confirming the
  sandbox blocks network access instead of unexpectedly reaching the host.
- Frozen fallback lifecycle with real rendered media: creating a frozen fallback
  from the ProRes render recorded `media_kind: "video"`, `alpha: true`; editing
  the source marked it stale; a revised render (7.482s) changed the output
  SHA-256; `rebake_frozen` created a new artifact with `rebakes: 1`, leaving the
  old artifact stale and the new artifact current.

Evidence-status separation: the 54 native inventory items are repository-tested
claims; the stub protocol tests in `tests/test_remotion_coverage.py` and
`tests/test_remotion_runtime.py` are deterministic local-stub checks (clearly
labelled, no Remotion/browser); the external run above is supplementary
real-runtime comparison evidence for the exercised fixture. It does not change
the conservative inventory counts/statuses (managed items remain
`runtime-absent` because no runtime is shipped or required by default tests).

## Static TSX translator

`remotion_translate.py` performs passive static parsing and translation; it
never evaluates JavaScript/TSX. `translate_project()` reads the entry and
`input-props.json`/`props.json` (or explicit props), computes the same project
fingerprint, calls `translate_tsx()`, and returns the project path, entry,
original entry digest, lockfiles and `originals_modified: false`. It writes no
project files. The converter supports a deliberately bounded pure-native subset:

- Imports/boilerplate and component declarations with a returned JSX root. The
  component frame can come from `useCurrentFrame()`; static metadata uses
  literal props/values.
- Components: `AbsoluteFill`, `Sequence` (`from`, `durationInFrames`,
  `trimBefore`, `freeze`; non-1 `playbackRate`, `loop` and layout `offset` are
  rejected), `Series`/`Series.Sequence`, `Loop`, `Freeze`, `Solid`, `Img`,
  `Video`, `Audio`, native `Chart`, and HTML text/container tags (`div`, `span`,
  `p` and headings/Fragment). `Img` supports local `staticFile` paths,
  `objectFit` (`fill` maps to stretch), box and transforms, and rejects media
  trim props. `Video`/`Audio` support `trimBefore`/`startFrom`,
  `trimAfter`/`endAt`, `durationInFrames`, `volume`, `muted` and `loop` (looped
  `Audio` and looped trimmed media are rejected); `Video` supports `objectFit`.
  Unsupported `src` forms, path escapes and remote URLs are rejected.
- Styles: static literal style objects support `backgroundColor`, `background`,
  `color`, `fontSize` (number or `px` string), `fontWeight`, `fontFamily`,
  `fontStyle`, `textAlign`, `lineHeight`, `letterSpacing`, `opacity`, `left`,
  `top`, `width`, `height`, `borderRadius`, `objectFit`, `transform` and
  `transformOrigin`; layout-only `padding`, `display`, `position`, `overflow` are
  ignored with warnings. CSS transforms (including template literals with
  expressions) normalize translate/scale/rotate around `transformOrigin` as the
  native anchor pivot, negating clockwise CSS rotation; non-uniform scale and
  unsupported transform functions are rejected or become live boundaries.
  `fontFile` accepts a safe local project path for deterministic typography.
- Expressions: literals, static arrays/objects, `staticFile("...")` for local
  assets, linear `interpolate(frame, inputRange, outputRange, options)` with
  easing/extrapolation options, `interpolateColors`, `Easing.*` curves,
  `spring({...})` with literal config/from/to/delay/fps and optional
  `durationInFrames`/`durationRestThreshold`/`overshootClamping` (overdamped
  configs and `reverse` are rejected), template literals with embedded
  expressions, and static arithmetic `+ - * /` (including track-scalar scaling
  such as `spring(...) * 20`). Dynamic text can reference declared props as
  `{props.name}` and is emitted as native `{name}` templates with inferred prop
  specs; unknown props fail. Arbitrary expressions are rejected. Attribute
  spreads, remote URLs, path escapes, dynamic template literals and unsupported
  styles are rejected.
- Supported translated constructs become plan editable native scene layers;
  the conversion report lists per-layer path/tag/layer ID/kind/editable fields,
  unsupported entries, live subtrees, warnings, extension boundaries,
  execution summary, provenance (source fingerprint, pinned version,
  `static-jsx-subset`) and a frozen plan. `scene_digest`/scene writing is done
  by the CLI when `--scene-output` is requested by the caller.

### Translation outcomes

| Outcome | `status` | `execution_mode` | Native scene | When |
| --- | --- | --- | --- | --- |
| Fully native | `translated` | `native` | Yes | All subtrees translated; no runtime needed |
| Separable live subtrees | `partial` | `native_with_live_subtrees` | Yes | Unsupported subtree sits inside a temporal container (`Sequence`, `Series`, `Loop`, `Freeze`) and can remain live |
| Whole-composition runtime | `runtime_required` | `frozen_fallback` | No | Root-level unsupported subtree, non-separable JSX, arbitrary hooks/DOM measurement/`getComputedStyle`/`document.`/`window.`/`Date.now`/`Math.random` in component body, or native scene validation failure |
| Unparseable source | `unparsed` | `frozen_fallback` | No | No parseable component/JSX root; reported with reason and frozen plan |

For a partial translation the unsupported live subtree records path, tag,
extension, reason, `separable: true`, execution mode (`managed`), fallback
(`frozen`), editable fields and timing metadata; the report includes the
matching extension boundary and `frozen_fallback_required: true`. For a whole
fallback, translated native records are discarded (`native_scene: null`) and the
whole composition requires the runtime or frozen fallback. In all runtime-required
cases the result contains a `frozen_plan` with source fingerprint, composition,
pinned version, timing (width, height, fps, duration), default alpha/audio
flags, editable fields and a playback-only note. Creating the durable fallback
remains an explicit step. Every result also carries a `translation_boundaries`
summary (`execution_mode`, `runtime_required`,
`whole_composition_runtime_required`, `unsupported` entries with
path/tag/extension/reason/separable, and live subtrees with
path/execution_mode/fallback; the same summary is under `report`). Unsupported
constructs are reported there and are never silently dropped.

The translator never executes the source. A test prepends a top-level
`require('fs').writeFileSync(...)` side-effect statement to a project entry and
asserts translation succeeds without creating the marker file, that original
source/assets/lockfile bytes are unchanged and that the reported fingerprint
matches `project_fingerprint()`.

## Extension boundaries

`extension_report()` and `extension_boundary(id)` return deep copies of seven
public boundaries; unknown identifiers fail. Aliases accept short names such as
`chart`, `charts-native`, `shapes`, `paths`, `three`, `webgl`, `map` and
`third-party-package`.

| Boundary | Execution mode | Native equivalent | Fallback |
| --- | --- | --- | --- |
| `charts` | `native` | `ChartLayer` bar/line/area/pie | none |
| `shapes-paths` | `native` | `RectLayer`, `EllipseLayer`, `PathLayer`, `SvgLayer` | none |
| `lottie` | `managed` | none | `frozen` |
| `canvas` | `managed` | none | `frozen` |
| `webgl-three` | `managed` | none | `frozen` |
| `maps` | `managed` | static map image via `ImageLayer` when pre-rendered | `frozen` |
| `third-party` | `managed` | none | `frozen` |

`_extension_for_tag()` classifies Lottie tags, Canvas, Three/WebGL tags, Map
tags and unknown tags as these boundaries; textual `map` exclusions avoid
`mapping`. Tests translate each runtime extension tag inside a `Sequence` next
to a static sibling and assert a partial native translation with one live
subtree, correct ID/mode/fallback/editable fields and extension report entry.
Charts and shapes/paths report native execution; a pie `Chart` translates to a
native chart layer with no frozen plan. Tests also create playback-only frozen
artifacts for all five runtime extensions with their declared editable fields
and verify listing/stale status/playback plans.

### Separate tracking: Studio/player events, extensions and cloud providers

These surfaces are tracked independently and are not implied by the real
runtime fixture result:

- **Studio and player events:** Native `ScenePlayer` and the dependency-free
  `sdk/player.js` DOM/core runtime have event/error/recovery/seek/rate tests in
  `tests/test_motion_native.py`. The live browser Remotion Studio GUI and
  upstream React Player event streams are not bundled or exercised; inventory
  `studio_player` entries separately record native, managed and missing status.
- **Extensions:** Lottie, Canvas, WebGL/Three, Maps and third-party components
  are separable managed live subtrees with frozen fallback boundaries. The
  opt-in real runtime test exercised only core bundler/composition/renderer
  APIs (no extension packages).
- **Cloud providers:** The generic `HttpQueueAdapter`/`DirectoryQueueAdapter`
  delivery path is covered by native deploy tests. AWS Lambda and GCP Cloud Run
  providers remain documented exclusions (`missing`) in the inventory.

## Frozen fallback lifecycle

`create_frozen_fallback()` copies supplied media (it never renders or installs a
runtime itself) into a content-addressed path:

```
motion-media/frozen/<composition>/<source_fingerprint[:16]>/<media_sha256[:16]><suffix>
motion-media/frozen/<composition>/<source_fingerprint[:16]>/<media_sha256[:16]>.frozen.json
```

Metadata is a validated `FrozenMetadata` record with `schema_version: 1`,
composition, source fingerprint/entry, relative media path and SHA-256, media
kind (`image`, `video`, `muxed`, `audio`), `alpha`, `has_audio`, width, height,
rational fps, `duration_in_frames`, `playback_only`, `editable_fields`, `rebakes`
and `remotion_version: "4.0.549"`. Image classification uses Pillow and sets
`alpha` when an alpha channel contains transparency; audio/video/muxed
classification uses the project media probe. Validation rejects invalid
fingerprints, fps/duration/width/height, missing media and kind mismatches. The
media copy and metadata write are content-addressed and atomic/idempotent for the
same bytes; metadata stores relative paths.

`load_frozen_artifact()` validates the record, prevents media paths escaping the
project root, hashes media and reports existence/integrity. The frozen functions
are:

- `frozen_status(root, metadata_path)` reports `stale`, `source_changed`,
  recorded/current project fingerprints, media existence/integrity, reasons and
  playback/editability. Staleness occurs when the source fingerprint changed,
  the media file is missing or media digest mismatches metadata. Reasons are
  explicit and independently reported.
- `list_frozen(root)` scans all `motion-media/frozen/*/*/*.frozen.json`, returns
  summaries and stale status and records malformed artifacts as error entries
  instead of aborting the scan.
- `rebake_frozen(root, metadata_path, media)` keeps the old artifact and creates
  a new content-addressed artifact under the current fingerprint with
  `rebakes + 1` (or explicit source entry/editable fields), returning the new
  path plus previous path/fingerprint. Old artifacts remain stale; rebaking does
  not mutate originals.
- `frozen_playback_plan(metadata_path, root)` returns the media path/kind,
  `playback_only`, editable placement fields, `can_rebake: true` and a note that
  content edits require rebaking while placement may be edited.

Tests cover transparent and opaque PNGs, mono WAV audio, video-only and
muxed MP4s, propagation of source-fingerprint staleness, digest tampering,
missing media, malformed metadata, duplicate creation, rebake under a new
fingerprint and source, list behavior and extension artifacts. A frozen image
or video is a playback-only asset: it is not an editable scene and cannot claim
native coverage.

## CLI surface

Legacy `motion init/list/bake` stay unchanged. New Remotion commands:

```
openscissors motion remotion inventory [--counts] [--query TEXT] [--family NAME]
                                       [--surface NAME] [--mode MODE] [--status STATUS]
                                       [--search TEXT] [--claimed] [--refresh]
openscissors motion remotion diagnose DIRECTORY [--entry FILE] [--runtime-dir DIR]
                                       [--browser PATH] [--node PATH]
openscissors motion remotion trust DIRECTORY [--entry FILE]
openscissors motion remotion untrust DIRECTORY [--entry FILE] [--fingerprint HASH]
openscissors motion remotion use-runtime DIRECTORY RUNTIME_DIR [--browser PATH] [--node PATH]
openscissors motion remotion clear-runtime DIRECTORY
openscissors motion remotion install DIRECTORY [--entry FILE] [--package-manager NAME]
                                       [--execute] [--confirm] [--timeout SECONDS]
openscissors motion remotion translate DIRECTORY [--entry FILE] [--composition NAME]
                                       [--width N] [--height N] [--fps RATE]
                                       [--duration-in-frames N] [--props FILE]
                                       [--prop KEY=JSON] [--output FILE] [--scene-output FILE]
openscissors motion remotion discover DIRECTORY [--entry FILE] [--runtime-dir DIR]
                                       [--node PATH] [--browser PATH] [--worker-script FILE]
                                       [--timeout SECONDS] [--trusted-fingerprint HASH]
                                       [--no-trust-store]
openscissors motion remotion render DIRECTORY COMPOSITION OUTPUT [render options]
openscissors motion remotion frozen list ROOT
openscissors motion remotion frozen status ROOT METADATA
openscissors motion remotion frozen create ROOT --composition NAME --media FILE [options]
openscissors motion remotion frozen rebake ROOT METADATA MEDIA [--source-entry FILE]
openscissors motion remotion frozen playback ROOT METADATA
openscissors motion remotion frozen extensions [--extension ID]
```

Render options include entry, props/prop overrides, runtime/node/browser/worker
script, timeout, codec, pixel format, opaque/muted flags, frame range, overwrite
and trust options. Success prints JSON on stdout; validation/runtime errors
print `{"error": "command_failed", "message": ...}` on stderr and exit 1.

## Test evidence and verification

`tests/test_remotion_coverage.py` contains 9 tests (seven named as primary
inventory evidence plus install-plan and inventory-consistency checks):

- `test_runtime_diagnostics_pinned_no_execution_and_missing_runtime`
- `test_install_plan_is_explicit_and_never_auto_runs`
- `test_worker_protocol_discover_render_with_stub_runtime_and_isolation`
- `test_worker_secret_scrubbing_network_and_file_restrictions`
- `test_translate_supported_tsx_and_conversion_report`
- `test_extension_boundaries_lottie_canvas_webgl_maps_charts_third_party`
- `test_frozen_stale_detection_and_rebake`
- `test_inventory_counts_surfaces_and_evidence_refs`
- `test_motion_cli_existing_init_list_bake_unchanged_and_new_subcommands`

`test_inventory_counts_surfaces_and_evidence_refs` parses both test modules with
`ast` and verifies every `tests/...::test_...` evidence reference in the
inventory names a real test function. It also asserts counts 54/9/5/5/73, family
and surface totals, the 54 claimed native items, 5 fallback-verified frozen
items, absence of upstream managed exercises, exclusion text, query filters and
validation rejection of malformed/tampered inventory documents.

The native engine is exercised separately by the 15 tests in
`tests/test_motion_native.py`; 12 of those tests are cited by native inventory
items, and all 15 are listed in [MOTION_NATIVE.md](MOTION_NATIVE.md). The
Remotion CLI test verifies legacy `motion init`, `motion list` and `motion bake`
(including real FFmpeg media probing in a mocked `_run`), inventory queries,
extension boundaries, translation outputs, trust/untrust, use-runtime/diagnose,
stub discovery/render, clear-runtime, install plan and the full frozen CLI
lifecycle.

R5 adds three deterministic test modules:

- `tests/test_motion_parity.py` (7 fast tests): Python/TS canonical equality for
  title, chapter-card, lower-third and nested composition workflow fixtures,
  canonical round-trips, saved-scene offline reopen with Node/subprocess denied,
  passive translation that never runs project code, and `native_controls`
  hierarchy/anchors/paths/masks/curves/reusable-props plus patch round-trips.
- `tests/test_motion_workflows.py` (7 tests, about 3.9s): frame origins, trims,
  out-of-order seeks, spring timing, pivot math, alpha edges/masks, sequence
  offsets, nested clock alignment, CJK typography, asset errors, cancellation,
  audio sample sync, TSX translation pixel parity and boundary/rejection cases.
- `tests/test_remotion_runtime.py` (2 fast deterministic tests plus 1 opt-in):
  `test_stub_worker_protocol_load_delay_failed_load_and_cancellation` is an
  explicitly labelled deterministic stub (no Remotion/browser) exercising ready/
  log/delayRender/progress/continueRender/result events, load failure,
  cancellation and timeout; `test_frozen_fallback_stale_detection_and_rebake_refresh`
  checks frozen alpha media, source staleness and rebake refresh; the opt-in
  real pinned-runtime test is described above.

Verification commands:

```
.venv/bin/ruff check src/openscissors/scene/anim.py src/openscissors/scene/builders.py \
  src/openscissors/scene/compile.py src/openscissors/scene/patch.py \
  src/openscissors/scene/remotion_translate.py src/openscissors/scene/schema.py \
  tests/test_motion_parity.py tests/test_motion_workflows.py tests/test_remotion_runtime.py
.venv/bin/python -m pytest -q tests/test_motion_native.py tests/test_remotion_coverage.py \
  tests/test_motion_parity.py tests/test_motion_workflows.py tests/test_remotion_runtime.py
```

Targeted result on 2026-12-20: 40 passed, 1 skipped in 11.76s (the skip is the
opt-in real runtime test). Explicit opt-in runtime execution passed in 36.38s as
recorded in the real-runtime section above.

Environment note: default verification ran on Linux with Node.js v24.18.1 and
working bubblewrap. Worker tests skip when Node is unavailable; the strict
bubblewrap filesystem assertions assume a working `bwrap`. No upstream Remotion
package, browser, AWS/GCP function or network font loader is committed or
required by the default test suite. The opt-in validation ran on 2026-12-20 with
the temporary external runtime/browser and CJK font listed in its section.

## Unresolved A–G parity items

The following prototype A–G parity items remain open or deliberately bounded;
they are kept visible rather than implied complete by the workflow or external
runtime fixtures:

| Slice | Unresolved item | Reason / current path |
| --- | --- | --- |
| A — reproduce friction | Original starter projects and real-media reference exports for all four briefs were not executed here; workflow parity uses deterministic synthetic fixtures. | No licensed real media/starter projects in the repo; real-media results must be labelled separately. |
| B — iteration | Native-control iteration is exposed through CLI `motion scene controls`, MCP `query(kind="scenes", action="controls")` and the loopback desk `/api/desk/controls` plus Controls tab; the desk tab edits validated JSON paths without rendering scene frames and a shared timeline scene UI is not implemented. | Scene changes are previewed via `render(kind="scene")` or Studio/player surfaces; the desk focuses on structural/numeric controls and conflict-safe patching. |
| C — native scenes | Arbitrary Remotion TSX remains outside the static subset: hooks, DOM measurements, dynamic styles, non-uniform transforms, overdamped/reverse springs, group opacity containers and unsupported tags. | Surfaces as separable live subtrees, whole-composition `runtime_required`, or frozen fallback; never silently dropped. |
| C — typography | Browser CSS CJK text layout differs from native Pillow `valign: "top"`: measured +5.17px vertical centroid shift, text mask IoU 0.303 on 18px Noto Sans SC. | Native uses Pillow metrics; browser uses CSS line box/baseline. Tune CSS `lineHeight`/placement or accept the reviewed offset. |
| D — marker/feature transitions | Native scene motion is frame/prop/track driven; binding scene transitions to project markers, beats or audio features is not implemented in the translator or scene API. | Separate scoring/workstation observation layer; no scene marker-binding interface yet. |
| E — components | Workflow scenes compile to editable native/project records, but are not packaged M4 component presets/Skills with versioned fallback suggestions. | Component registry/packaging is outside this R5 slice; scenes bundle/verify via native tools. |
| F — coverage gaps | Lottie, Canvas, WebGL/Three, Maps, third-party components, live browser Studio GUI, React Player and network fonts/media remain managed/frozen or excluded. | Tracked in extension boundaries/inventory; real-runtime fixture did not exercise them. |
| G — workstation | Shared timeline scene UI, real Remotion Studio/player event parity and provider-specific cloud adapters remain separate. | Review-desk native controls are wired (see B); native player events are tested; cloud adapters are explicit exclusions (generic HTTP queue only). |

## Known limitations

- The upstream Remotion packages are not shipped or installed by the default test
  environment, so managed inventory items remain `runtime-absent`. The opt-in
  external validation above exercised bundle/discovery/render/failure/frozen
  refresh against a user-provided pinned runtime, but is not part of CI and does
  not cover Studio/player events, extensions or cloud providers. Protocol,
  diagnostics, installation planning and sandboxing are otherwise verified with
  deterministic stubs and fake package managers.
- The translator intentionally supports a static TSX subset. It is not a
  general JavaScript/TSX evaluator: arbitrary hooks, expressions, DOM layout,
  shaders, third-party components and dynamic styles either become separable
  live subtrees, trigger whole-composition frozen fallback, or are reported as
  unparsed/unsupported. It never repairs or rewrites original project files.
- Frozen artifacts are playback-only; content is not editable natively.
  Translating or freezing does not silently render a composition; an explicit
  runtime render or supplied media is required.
- `bubblewrap` is required for strict filesystem confinement. The `unshare-net`
  fallback provides network-namespace isolation, environment scrubbing and a
  temporary work directory, but not the bubblewrap read-only project/runtime
  mounts (see the isolation section).
- Provider-specific cloud adapters, live browser Studio GUI, upstream React
  Player, network font fetching and network media are documented exclusions in
  the inventory, not implemented surfaces.
- Compatibility assets ship as package data: `pyproject.toml` includes
  `scene/remotion_inventory.json` and the `scene/sdk/*` files, and
  `openscissors.packaging` checks them during release completeness and smoke
  verification. MCP surfaces expose static inspection, runtime diagnostics and
  trust-gated rendering through the existing six tools; untrusted projects
  cannot be rendered and diagnostics never execute project code.
