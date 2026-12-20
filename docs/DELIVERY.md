# Delivery, interchange, render workers, player and release packaging

This document covers Slice G of the OpenScissors roadmap: moving projects in
and out of other editors, handing off self-contained delivery bundles, running
renders as chunked worker jobs, embedding rendered previews, and producing
deterministic release artifacts for a platform tag.

All five modules are additive and share the existing project format
(`project.osc.json`), pydantic records, `Store.commit` edit engine, planner and
FFmpeg/PyAV render pipeline. No existing module was modified to implement this
slice. Each module exposes a Python API plus an optional argparse integration
helper:

```python
interchange.add_commands(commands); interchange.execute(store, args)
delivery.add_commands(commands);    delivery.execute(store, args)
workers.add_commands(commands);     workers.execute(store, args)
player.add_commands(commands);      player.execute(store, args)
packaging.add_commands(commands);   packaging.execute(store, args)
```

`commands` is the argparse subparsers object. CLI actions return JSON-ready
dictionaries and report lossy or incomplete operations explicitly rather than
silently discarding data.

## Module map

| Module | Responsibility |
| --- | --- |
| `openscissors.interchange` | CMX3600 EDL, FCPXML 1.9 and OpenTimelineIO JSON export/import, loss reports and round trips |
| `openscissors.delivery` | Deterministic relinkable delivery bundles (directory or archive) with verified media and previews |
| `openscissors.workers` | Frame-aligned chunk planning, persisted worker protocol, local render worker, content-addressed cache, assembly and comparison |
| `openscissors.player` | Self-contained HTML/JS/CSS preview package and stable `OpenScissorsPlayer` API |
| `openscissors.packaging` | Completeness checks, deterministic release bundles/archives/wheels, launchers and smoke verification |
| `openscissors.handoff` | Portable manifest, offline preflight, checksum-aware relink, license notices, rebuild recipe, package verification and exchange loss audit ([HANDOFF.md](HANDOFF.md)) |

## NLE interchange

### APIs and CLI

```python
from openscissors import interchange

result = interchange.export_interchange(project, "edl", sequence="main", window=None)
report = result["loss_report"]                 # machine-readable losses
interchange.write_interchange(
    project, "fcpxml", "out/main.fcpxml",
    loss_output="out/main.loss.json", overwrite=True,
)
imported, import_report = interchange.import_interchange(text, "otio")
check = interchange.round_trip(project, "fcpxml", include_extensions=True)
```

With the optional CLI helpers:

```sh
openscissors interchange export edl out/cut.edl --loss-report out/cut.loss.json
openscissors interchange export fcpxml out/cut.fcpxml --no-extensions
openscissors interchange import otio out/timeline.otio out/imported.osc.json
openscissors interchange roundtrip edl --range 0 120
```

Supported targets:

- **EDL**: CMX3600, drop-frame and non-drop-frame timecode, `FCM` header,
  event channel grouping, reel map, `* OSC ...` comments for metadata, and an
  optional base64 JSON extension comment.
- **FCPXML**: 1.9 document with rational `frameDuration`/`offset`/`duration`,
  resources, spine clips/transitions, lanes for additional tracks, markers and
  an optional XML comment extension.
- **OTIO**: OpenTimelineIO JSON `Timeline.1` / `Stack.1` / `Track.1` /
  `Clip.1` / `Gap.1` / `Transition.1` / `Marker.1` records with rational source
  ranges and optional `metadata.openscissors_extension`.

All exporters keep half-open integer frame spans and exact rational source
offsets internally and convert to target timebases only at the boundary. Window
exports intersect clips with the window, adjust source offsets and clip
transitions, and report trimmed transitions rather than inventing timeline
state.

### Loss reports

Every export emits an `openscissors.loss-report/1` document. Each item has
`code`, `category`, `severity`, `target`, `message`, `preserved_by_extension`
and structured `details`. The top level includes `count`, `counts` grouped by
category and severity, and `has_unsupported`.

| Severity | Meaning |
| --- | --- |
| `lossy` | Some information is approximated or omitted from target-native data, but the target document remains structurally valid. |
| `approximated` | A value is converted to the nearest representable target value, with the difference recorded in `details`. |
| `unsupported` | The target format has no representation for the feature; standard-only export omits it. |

With `include_extensions=True` (the default), a lossless OpenScissors snapshot
is embedded in a target-native metadata slot. Importers validate the extension
against the base document digest and ignore stale or mismatched extensions,
falling back to native parsing and reporting the condition. Standard-only
export (`include_extensions=False`) removes the extension and is validated by
independent fixture parsers.

### Feature coverage and typical loss codes

The loss report is authoritative for a specific project. This table summarizes
how the three targets treat common timeline features.

| Feature | EDL (CMX3600) | FCPXML 1.9 | OTIO JSON | Representative codes |
| --- | --- | --- | --- | --- |
| Canvas / resolution | Lossy: no native size field; comments and extension carry it | Native | Lossy: metadata/extension carries it | `sequence.resolution`, `sequence.canvas` |
| Audio sample rate | Lossy: comments and extension | Extension snapshot | Lossy: extension metadata | `sequence.sample_rate` |
| Rational/non-integer timebase | Lossy/approximated: frame timecode only | Native rational `frameDuration`; uncommon rationals flagged | Approximated/extension | `timebase.approximated`, `timebase.rational` |
| Multiple video/audio layers | Grouped events/channels; limited compositing | Lanes; stacking semantics may differ | Stacked tracks; semantics may differ | `layer.compositing`, `layer.unsupported` |
| Clip source offsets | Frame-quantized; exact value in extension | Exact rational time | Approximated rational/seconds | `time.source_offset` |
| Transitions | Basic dissolve/wipe; clipped durations reported | Spine transitions; kind/parameters approximated or unsupported | `Transition.1` between adjacent clips; kind/parameters approximated or unsupported | `transition.clipped`, `transition.kind`, `transition.parameters`, `transition.duration`, `transition.group` |
| Speed / time remap | Approximated or unsupported | Approximated/unsupported | Approximated/unsupported | `rate.speed`, `rate.ramp`, `rate.non_positive`, `rate.precision` |
| Captions and styles | Unsupported as native caption stream | Unsupported as native caption stream | Unsupported as native caption stream | `captions.unsupported`, `caption.style` |
| Markers | Unsupported | Mapped where representable; exact frames in extension | Mapped where representable | `marker.unsupported` |
| Effects, pictures, interpolation, baked motion/layers | Unsupported | Unsupported | Unsupported | `effect.picture`, `effect.interpolation`, `baked.motion_source`, `baked.layer` |
| Audio filters, sidechain, mix/master, loudness | Unsupported | Unsupported | Unsupported | `audio.filter`, `audio.sidechain`, `audio.master`, `audio.loudness` |
| Embedded assets, stills, anchors | Unsupported/approximated; extension preserves project records | Unsupported/approximated | Unsupported/approximated | `embedded.asset`, `asset.still`, `clip.anchor` |
| Protected ranges, selections, observations, components | Lossy/unsupported target metadata | Same | Same | `sequence.protected`, `sequence.selections`, `project.observations`, `project.components` |
| Other project sequences | Unsupported: only the selected sequence is exported | Same | Same | `project.other_sequences` |

Imports validate native structure independently of any extension: malformed
timecodes, unsupported FCM/channel/transition codes, misaligned FCPXML
transitions, missing spine/resources, unsupported OTIO schemas and invalid
time ranges raise descriptive `ValueError`s. Independent fixture documents in
`tests/test_interchange.py` are parsed without relying on the OpenScissors
extension, and generated documents are checked by independent
EDL/FCPXML/OTIO parsers.

## Relinkable delivery bundles

Portable handoff manifests, explicit `include`/`reference`/`freeze`
dependencies, offline preflight, checksum-aware relink, license notices,
rebuild recipes and installed-release evidence are documented in
[HANDOFF.md](HANDOFF.md).

### APIs and CLI

```python
from openscissors import delivery

created = delivery.create_delivery(
    project, project_root, "deliveries/client-a",
    sequence="main", media="copy", proxies=True,
    preview=True, archive="zip",
)
verified = delivery.verify_delivery("deliveries/client-a")
relinked = delivery.relink_delivery(
    "deliveries/client-a",
    [("/old/root", "/new/root")],
    write=True, copy=True, require_online=True,
)
extracted = delivery.extract_archive("delivery.zip", "extracted/")
```

CLI helpers:

```sh
openscissors delivery create out/client "deliveries/client-a" --media reference --proxies
openscissors delivery verify deliveries/client-a
openscissors delivery relink deliveries/client-a --map /old=/new --copy
openscissors delivery extract client.zip extracted/
```

### Bundle layout and manifest

A bundle is a directory (optionally archived as `.zip`, `.tar`, `.tar.gz` or
`.tgz`) containing:

| Path | Contents |
| --- | --- |
| `delivery.json` | Manifest (`openscissors.delivery/1`): name, sequence, revision, clock/fps/width/height/sample rate, modes, media/resources/stub entries, proxy status, deduplication report, file index and checksums path |
| `project.osc.json` | Portable project document with rewritten asset/resource paths; no undo history or generated cache is copied |
| `selection.json` | Saved selection record (`openscissors.selection/1`) and optional preview metadata |
| `sources.manifest.json` | Source manifest with SHA-256 fingerprints, sizes and paths for media/resources |
| `media/...` | Copied content-addressed media named from their SHA-256 prefix and digest; identical files are stored once and listed in `deduplicated` |
| `proxies/...` | Optional copied proxies, with missing-proxy reporting |
| `offline/...` | Offline stub descriptors for missing media when `missing_policy="stub"`; default `missing_policy="error"` refuses to create the bundle |
| `reference.mp4`, `preview.json` | Optional reference preview rendered from the selection and its metadata/checksum |
| `checksums.sha256` | SHA-256 checksums for every bundle file, including `delivery.json` |

Modes:

- `media="copy"` copies each distinct source into `media/` under its
  content-addressed name, verifies source fingerprints when requested, and
  checks for changed or missing sources.
- `media="reference"` records external source paths without copying media;
  bundles can be moved and later relinked against new roots.
- Proxies can be copied or referenced; a missing proxy is reported in the
  manifest and verification result rather than silently substituted.
- Missing media either fails creation (`error`) or produces an explicit offline
  stub descriptor (`stub`) so downstream checks know the asset is offline.

Bundle output is deterministic: canonical JSON, sorted file order, content
paths derived from hashes, and fixed metadata/modes in zip/tar writers. The
tests verify directory and archive determinism byte-for-byte.

### Verification, relinking and safety

`verify_delivery()` checks:

1. `delivery.json` presence and schema,
2. every file listed in `checksums.sha256` and the manifest,
3. unexpected/unlisted files,
4. source fingerprints, media presence and any offline stubs,
5. proxy availability and recorded status,
6. saved selection/preview presence and checksum match,
7. project/resource references and recorded completeness.

`relink_delivery()` rewrites a directory bundle's project and source manifest
through ordered `old=new` root mappings, with dry-run (`write=False`), relative
or absolute output paths, optional copying of mapped reference media into the
bundle, and `require_online` validation. Changed media is detected even when a
bundle lacks per-asset fingerprints by backfilling expected digests from
`sources.manifest.json` and `media` entries during relink.

All paths are validated as relative POSIX paths: absolute paths, drive
prefixes, backslashes, empty/`.`/`..` segments, NUL/control characters and
symlink escapes are rejected. Archive extraction enforces member count and
total size limits, rejects traversal and symlink/hardlink/special members, and
never overwrites existing destinations unless `overwrite=True`. Bundle
creation never executes project code or builders and never writes generated
media into undo history.

## Distributed and programmatic render workers

### APIs and CLI

```python
from openscissors import workers

result = workers.local_render(
    project, "main", "out/final.mp4",
    root=project_root, chunks=3, chunk_frames=None,
    cache_dir=".osc/chunk-cache", state_dir=".osc/worker-state",
    overwrite=False, verify_assembly=True,
)
comparison = workers.compare_renders("out/joined.mp4", "out/continuous.mp4")
```

Lower-level orchestration uses `RenderCoordinator(state_dir)`,
`LocalWorker(coordinator, cache_dir=..., renderer=...)` and the JSON protocol
through `coordinator.handle(message)`.

CLI helpers:

```sh
openscissors worker render out/final.mp4 --chunks 3 --cache-dir .osc/cache
openscissors worker status --state-dir .osc/state JOB_ID
openscissors worker jobs --state-dir .osc/state
openscissors worker cancel --state-dir .osc/state JOB_ID --reason client
openscissors worker assemble --state-dir .osc/state JOB_ID out/final.mp4
openscissors worker compare joined.mp4 continuous.mp4 --sample-frames 8
openscissors worker env --set SAFE=1
```

### Chunk planning and cache

`plan_chunks` / `split_chunks` partition the sequence (or requested half-open
window) into positive, frame-aligned windows. Callers can request a chunk
count or fixed frame count; boundaries avoid the interior of transition regions
when possible and report any validation errors. Every chunk carries its
half-open `FrameRange`, frame count, cache key and index.

Chunk cache keys are SHA-256 fingerprints of the project content, sequence,
chunk window and renderer fingerprint
(`openscissors-worker-renderer/1:ffv1-bgr0-pcmf32le`). Chunks are rendered
through the existing planner/media renderer into lossless FFV1 `bgr0` video and
PCM `f32le` audio Matroska intermediates stored at
`cache/chunks/<key[:2]>/<key>.mkv`. The local worker verifies chunk digests and
frame counts on reuse, repairs corrupted cache entries by rerendering, and
leaves content-addressed cache files reusable across jobs. Failed or cancelled
chunks clean up partial artifacts under the job's scoped directory.

### Persisted job store and protocol

`RenderCoordinator` persists job and worker JSON records under `state_dir` with
file locking. Jobs carry format `openscissors.render-job/1`; workers carry
`openscissors.worker/1`; protocol responses carry
`openscissors.worker-protocol/1`. Jobs move through queued/running/completed,
failed/retryable, and cancelled states. Each claimed chunk has a lease;
expired leases are reconciled back to claimable state, and retries honor
`max_attempts`.

JSON protocol actions (`coordinator.handle(message)`):

| Action | Required fields | Effect |
| --- | --- | --- |
| `register` | optional `worker_id`, `name`, `capabilities`, `metadata` | Create/refresh a worker record; sensitive metadata is stripped |
| `claim` | `job_id`, `worker_id`, optional `chunk_id`, `lease_seconds` | Atomically lease one pending/failed-retryable chunk |
| `progress` | `job_id`, `worker_id`, `chunk_id`, `rendered`, optional `total`, `phase` | Record monotonic progress; requires a live lease |
| `heartbeat` | `worker_id`, optional `job_id` | Renew the worker's leases and report worker/job status |
| `complete` | `job_id`, `worker_id`, `chunk_id`, `result` | Validate the result descriptor and mark the chunk completed |
| `failure` / `fail` | `job_id`, `worker_id`, `chunk_id`, `error` | Mark the attempt failed; schedule retry until `max_attempts`, then fail permanently |
| `retry` | `job_id`, optional `chunk_id` | Requeue failed chunks that still have attempts available |
| `cancel` | `job_id`, optional `reason` | Cancel pending/running work; further callbacks fail with `job_cancelled` |
| `status` / `get_job` | `job_id` | Return the job summary |

Error responses are structured (`{"ok": false, "error": {"code", "message",
"details"}}`) with stable codes including `worker_not_registered`,
`job_not_found`, `chunk_not_found`, `chunk_already_claimed`,
`chunk_not_claimed`, `lease_expired`, `lease_lost`, `invalid_progress`,
`job_cancelled`, `job_completed`, `unknown_action` and `invalid_request`.
Duplicate claims by the same or another worker are rejected, stale workers
lose the ability to complete a chunk after lease expiry/reassignment, and
cancellation is checked before and during chunk rendering.

### Assembly and comparison

`assemble_job` concatenates completed chunk results into one final H.264/AAC
MP4 using a single FFmpeg concat/filter pass. It validates chunk paths under
the scoped cache root, cache keys, result digests, expected frame counts,
output overwrite rules and FFmpeg availability, and records the assembly
descriptor in the job. Fractional rates such as `30000/1001` are handled with
rational timebase arithmetic, not rounded frame counts. Assembly verifies the
output frame count, duration, fps and SHA-256.

`compare_renders` compares a chunk-joined render against a continuous render:

- container frame counts, video duration and decoded frame count;
- first/last PTS, mean frame step and max PTS step error;
- sampled decoded pixel MAE/max difference with shape and tolerance checks;
- decoded audio at a common sample rate: sample counts, lag in samples,
  correlation, RMS difference, max absolute difference and per-segment RMS
  differences.

The strict comparison checks are reported separately from `ok`; intentionally
tight tolerances expose the expected lossy-encode differences. The comparison
also records the expected differences (separate H.264/AAC final encodes,
lossless intermediates, extra encoder keyframes at chunk boundaries).

### Measured join vs continuous comparison

Measured on Linux/WSL2 with Python 3.12, FFmpeg/ffprobe and the real
`media.render` pipeline using synthetic 64x48 red video plus 48 kHz sine audio.
Joined output used 3 or 4 chunks and lossless FFV1/PCM intermediates; the
continuous output used the normal renderer directly.

| Case | Chunks | Frames (joined/continuous) | Assembly fps | Video duration | Sampled pixel MAE | Audio samples | Audio lag | Audio RMS diff | Correlation | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 24 fps, 48 frames | 3 | 48 / 48 | `24` | 1.958333 s | 0.3333 (tol 12.0) | 96,256 / 96,256 | 0 samples | 0.001464 (tol 0.03) | 0.999862 | `ok: true` |
| `30000/1001` fps, 30 frames | 4 | 30 / 30 | `30000/1001` | 0.967633 s | 0.3333 (tol 12.0) | 48,128 / 48,128 | 0 samples | 0.001468 (tol 0.03) | 0.999862 | `ok: true` |

For both cases PTS first=0.0, PTS max step error below `1.5e-16`, frame counts
match, video durations match, all five comparison checks pass, and strict
negative tolerances make the pixel and audio checks fail as expected. The
24 fps test additionally verifies cache hits on a second job (3/3), corruption
detection and rerender of one cached chunk (2 hits + 1 render), and assembly
validation errors.

### Cloud adapter interface

`CloudWorkerAdapter` is the abstract contract for dispatching jobs to external
or cloud fleets: `capabilities`, `submit_job`, `job_status`, `collect_results`
and `cancel_job`, with contract id `openscissors.worker-adapter/1`.
`InMemoryWorkerAdapter` is a deterministic in-memory implementation used for
tests and local orchestration. It supports an injected executor, sanitized
environment handling (secret-looking variables are never exposed), per-job
state, cancellation, duplicate-submission rejection, manual result recording
and result collection isolation. No network client or credentials are included
in this repository.

Worker environments are filtered through `sanitized_environment`: only an
allowlist of locale/process/locator variables is inherited and any
secret/token/password/credential/auth/session/cookie key is dropped, including
values passed explicitly in `extra`. Worker metadata is similarly stripped of
sensitive keys.

## Embeddable player

### Building a package

```python
from openscissors import player

result = player.create_player(
    "out/embed",
    project=project, sequence="main",
    title="Campaign preview",
    thumbnails=8,
    props={"headline": "Hello", "enabled": True},
    controls=[{"id": "speed", "type": "range", "prop": "speed", "min": 0.5, "max": 2, "value": 1}],
)
checked = player.validate_player("out/embed")
```

If a rendered preview already exists, pass `preview="preview.mp4"` with `fps`,
`duration_frames`, `width` and `height` (or use `project` mode). Markers,
captions/styles and props/controls are normalized and validated; non-finite
numbers, unsafe IDs, invalid control types/options and bad ranges are rejected
at the boundary. `build_player(project, output, **kwargs)` is a convenience
wrapper. CLI helpers:

```sh
openscissors player build out/embed --sequence main --thumbnails 8 --title "Preview"
openscissors player verify out/embed
```

### Package layout

| File | Purpose |
| --- | --- |
| `player.html` / `index.html` | Self-contained page with inline bootstrap and a JSON data block; `index.html` is an exact copy |
| `player.js` | UMD/global `OpenScissorsPlayer` implementation, no CDN or external imports |
| `player.css` | Responsive styles for stage, timeline, markers, captions, controls and thumbnails |
| `data.json` | Canonical normalized metadata, markers, captions, styles, props, controls and thumbnails |
| `preview.mp4` | Copied rendered preview |
| `thumbs/*.png` | Optional deterministic thumbnails selected across the timeline |
| `manifest.json` | `openscissors.player-manifest/1` with byte count and SHA-256 for every generated file |

All generated JSON uses sorted keys and runs through HTML-safe serialization
(escaping `<`, `>`, `&` and line separators in embedded data); the title and
text fields are HTML-escaped. `validate_player` detects missing, mismatched and
unlisted files, rejects unsafe manifest paths, and rejects any external
`http(s)://` reference in the generated HTML/JS.

### Embedding and JavaScript API

```html
<link rel="stylesheet" href="embed/player.css">
<script id="osc-player-data" type="application/json">
  {"fps":"24","durationFrames":48,"preview":"embed/preview.mp4","markers":[]}
</script>
<div id="preview"></div>
<script src="embed/player.js"></script>
<script>
  const data = JSON.parse(document.getElementById("osc-player-data").textContent);
  const player = OpenScissorsPlayer.create(document.getElementById("preview"), { data });
  player.on("marker", (event) => console.log("marker", event.marker.id));
  player.on("control", (event) => console.log("control", event.id, event.value));
  player.seekFrame(12);
  player.play();
</script>
```

The generated `player.html` already includes this bootstrap and can be opened
directly or embedded in an iframe. `OpenScissorsPlayer.create(container,
options)` accepts `data` (parsed data object), `dataElement` (element containing
the HTML-safe JSON block), `autoplay` (best effort) and returns an instance
with:

- playback: `play`, `pause`, `toggle`, `seek`, `seekTime`, `step`,
  `frameStep`, `syncFrame`, `setLoop`, `setRange`, `clearRange`;
- data/controls: `setProp`, `updateProps`, `setControl`, `updateControls`,
  `controlById`, `setCaptionsVisible`, `setVolume`, `setMuted`,
  `setPlaybackRate`;
- lifecycle/recovery: `recover`, `setSource`, `destroy`, `getState`,
  `getData`, `getVideo`, `getContainer`, `on`, `off`, `onState`;
- inspection: `timeForFrame`, `frameForTime`, `duration`, `currentTime`,
  `activeCaptions`, `captionsAt`, `markerAt`, `markersAt`.

The DOM player and the DOM-less `OpenScissorsPlayer.createStateMachine(data)`
share the same state logic. Events include `play`, `pause`, `seek`, `frame`,
`timeupdate`, `marker`, `loop`, `ended`, `prop`, `props`, `control`, `controls`,
`captions`, `volume`, `muted`, `rate`, `error`, `recover`, `source`, `reset`
and `destroy`. Multiple instances keep independent state and listeners.
`createStateMachine` exposes the state/transition methods used by the Node
test (`play`, `pause`, `toggle`, `seekFrame`, `step`, `tick`, `setLoop`,
`setRange`, `setProp`, `updateProps`, `setControl`, `updateControls`,
`setCaptionsVisible`, `setVolume`, `setMuted`, `setPlaybackRate`, `fail`,
`recover`, `setSource`, `reset`, `destroy`, `getState`, `activeCaptions`,
`markersAt`, `markerAt`, timing helpers and event subscriptions).

`markers` are sorted deterministically by frame then id; captions are sorted by
start frame and treated as half-open `[startFrame, endFrame)`; styles and
controls are normalized with safe defaults and clamped/validated values.
Thumbnails are generated with PyAV/Pillow at evenly spaced frames (or disabled
with `thumbnails=False`/`0`). The Node tests run `node --check` on `player.js`
and execute a comprehensive DOM-less state machine script covering
normalization, seek/frame/step events, playback timing, looping, end-of-
timeline, prop/control coercion, validation errors, captions/volume/muted,
error recovery, source replacement, reset, destroy and instance independence.
Actual browser DOM/layout behavior and media decoding are not exercised in this
environment.

## Platform release packaging

### APIs and CLI

```python
from openscissors import packaging

completeness = packaging.check_completeness(strict=True)
release = packaging.build_release(
    "dist/linux-x86_64", "linux-x86_64",
    formats=("dir", "zip", "tar", "tar.gz"), wheel=True, version=None,
)
for artifact in release["artifacts"]:
    print(artifact["format"], artifact["sha256"])
verified = packaging.verify_release("dist/linux-x86_64/openscissors-0.1.0.dev0-linux-x86_64.zip",
                                    platform="linux-x86_64")
wheel = packaging.build_wheel("dist/wheels", version=None)
```

CLI helpers:

```sh
openscissors release check --strict
openscissors release build dist/linux-x86_64 --platform linux-x86_64 --formats dir,zip,tar.gz
openscissors release verify dist/linux-x86_64/openscissors-0.1.0.dev0-linux-x86_64.zip --platform linux-x86_64
openscissors release tools
```

### Artifacts and metadata

`build_release` writes a deterministic set into an output directory:

- directory bundle `openscissors-<version>-<platform>/`,
- optional `.zip`, `.tar` and `.tar.gz`/`.tgz` archives (the `.tgz` alias maps
  to `.tar.gz`),
- a pure-Python wheel `openscissors-<version>-py3-none-any.whl`,
- `release-index.json` (`openscissors.release-index/1`) with artifact paths,
  byte sizes, SHA-256 digests and completeness summary.

A release directory contains `openscissors/` (the full package tree including
package data), `bin/openscissors` (POSIX launcher, mode 0755),
`bin/openscissors.cmd` (Windows CRLF launcher, mode 0644), `release.json`
(`openscissors.release/1` with name, version, platform tag, `python_requires`,
pure-Python/wheel tag, launcher paths, `target_verified`, build tool,
cross-platform note and a SHA-256/size index of all files) and
`checksums.sha256`. Archives store the bundle under the
`openscissors-<version>-<platform>/` prefix with fixed 1980-01-01 zip
timestamps, mode bits, zero tar mtime/uid/gid and a deterministic gzip header
(no mtime/filename). Rebuilding from the same source produces byte-identical
artifacts.

The wheel follows PEP 427 with `METADATA` (Metadata-Version 2.1, dependencies
and extras), `WHEEL` (`Root-Is-Purelib: true`, `Tag: py3-none-any`),
`entry_points.txt` (`openscissors = openscissors.cli:main`), `top_level.txt`
and `RECORD` with URL-safe SHA-256 digests and sizes. The wheel is always
`py3-none-any`; the requested platform tag is recorded in release metadata and
archive naming, not in a native Python wheel tag.

### Completeness, verification and smoke tests

`check_completeness` verifies the package data contract: required core modules,
`viewer.html` and `compare.html` (present, document markup, non-trivial size),
at least 4 brand packs with required brand IDs and valid JSON objects, at least
14 non-empty skill documents, at least 48 component packages with
`component.toml`, `params.py`, `build.py`, `SKILL.md`, presets and examples
(valid JSON objects), starter files (`package.json`, `index.tsx`,
`tsconfig.json`) and valid starter JSON. `strict=True` raises `ValueError` on
problems. Baseline counts for this repository are 48 packages, 4 brands, 14
skills, 3 starter files, 2 HTML assets and 21 core files.

`verify_release` handles release directories, zip/tar/tar.gz/tgz archives and
wheels:

- extracts archives and wheels only after rejecting traversal, absolute paths,
  symlinks, hardlinks, special files, duplicate/extreme member counts and size
  limits;
- verifies checksums, manifest file indexes and unlisted files for bundles, and
  `RECORD` hashes/sizes and completeness for wheels;
- checks `release.json` format and optional requested platform tag;
- checks launcher existence and executable bit;
- optionally smoke-tests extraction/import: the bundled `openscissors` package
  must import from inside the bundle, `python -m openscissors schema` must
  return a JSON schema with `$defs` and `items`, and the POSIX launcher must
  run the schema command when executable. Directory smoke tests run on a
  temporary copy so verification never modifies the artifact. The Windows
  launcher is statically checked for `PYTHONPATH`, `-m openscissors` and
  `OPENSCISSORS_PYTHON`; it is not executed on POSIX.

Launchers resolve `OPENSCISSORS_PYTHON`, then `./.venv/bin/python`,
`./venv/bin/python` or `python3` (POSIX) / `.venv\Scripts\python.exe` or
`python` (Windows), prepend the bundle root to `PYTHONPATH`, run
`-m openscissors`, and exit 127 with a clear message when the interpreter is
missing. Smoke verification reports structured import, CLI schema, launcher and
Windows launcher results.

`optional_tooling()` probes `python -m build`, setuptools, wheel and pip
without network access. `build_wheel(method="stdlib")` is the always-available
deterministic fallback; `method="external"` attempts `python -m build --wheel
--no-isolation` and raises a descriptive `RuntimeError` recommending the
stdlib fallback when the tool is absent, fails, or produces no wheel.

### Platform limitations

- Linux/WSL2 is the verified target in this environment: POSIX launcher
  execution, extraction, import and CLI schema smoke tests run here.
- macOS and Windows bundles carry the same pure-Python package and launchers,
  but target OS launcher execution and native file semantics require their own
  target test runs. The `target_verified` metadata flag is explicitly recorded
  rather than asserted by the builder.
- The wheel is pure Python (`py3-none-any`); there are no platform-specific
  binary wheels, installers, code-signed packages, maintainer/upload steps or
  dependency vendoring. Runtime dependencies are declared but not bundled.
- Archive comparison covers `version` and `platform` metadata but does not
  guarantee that a bundle is runnable with every Python version allowed by
  `requires-python`.
- The stdlib wheel writer is the tested path. External build tooling is
  optional and is tested through mocked absence/failure paths because it is not
  installed in the test environment.

## Verification and test results

All modules are covered by deterministic fixtures with real media/FFmpeg tests
separated from synthetic unit tests. Last recorded run in the development
environment (Linux/WSL2, Python 3.12, FFmpeg/ffprobe, Node 24.18.1):

```sh
.venv/bin/ruff check src/openscissors/{interchange,delivery,workers,player,packaging}.py \
    tests/test_{interchange,delivery,workers,player,packaging}.py
.venv/bin/python -m pytest -q tests/test_interchange.py tests/test_delivery.py \
    tests/test_workers.py tests/test_player.py tests/test_packaging.py
```

| Suite | Tests | Focus |
| --- | --- | --- |
| `tests/test_interchange.py` | 52 passed | EDL/FCPXML/OTIO export/import, independent parsers, fixtures, invalid input, window snapshots, loss reports, extension round trips, CLI |
| `tests/test_delivery.py` | 11 passed | deterministic copy/reference bundles, content addressing, archives, relink after move, missing/changed/stub/proxy paths, preview/selection, tamper verification, path and archive security, CLI |
| `tests/test_workers.py` | 18 passed | chunk splitting/transition avoidance, cache keys, env/metadata sanitization, path scoping, coordinator leases/duplicates/retry/stale/cancel/protocol, local cache reuse/corruption, real 24 fps and 30000/1001 FFmpeg assembly + comparison, adapter lifecycle, CLI |
| `tests/test_player.py` | 7 passed | preview/project build, normalization, deterministic rebuild, thumbnails, validation/tamper/external refs, Node `--check` and DOM-less state machine script, CLI |
| `tests/test_packaging.py` | 26 passed | completeness baseline and synthetic failures, deterministic dir/zip/tar/tar.gz/wheel builds, PEP 427 metadata/RECORD, launchers, verification/tampering, archive security, smoke tests, optional tool fallback, CLI |
| Total | 114 passed | |

The worker real-media tests require `ffmpeg` and `ffprobe`; synthetic tests
and packaging tests are deterministic and do not require network access. Node
tests skip only when `node` is unavailable (Node 24.18.1 was used for the
recorded run). Targeted existing model/manifest tests remain part of the
broader repository test suite and are not modified by this slice.

## Known limitations and non-goals

- Interchange targets only EDL CMX3600, FCPXML 1.9 and OpenTimelineIO JSON;
  AAF, XML variants, OTIO plugins and vendor-specific extensions are out of
  scope. Lossless round trips between OpenScissors installations require the
  extension block; standard-only export preserves only what each target can
  represent.
- Delivery bundles copy/reference media and proxies; they do not transcode
  media or render final deliverables beyond the optional reference preview.
  Relinking resolves path mappings and verifies fingerprints; it does not
  repair missing or changed source content.
- Worker cloud support is an adapter interface plus deterministic in-memory
  adapter; no remote execution service, authentication flow or network
  transport is included. Chunk assembly relies on FFmpeg and local disk and
  verifies final output by probing/comparison rather than bit-for-bit equality
  with a continuous encode.
- Player creation requires either a rendered preview or a project renderer and
  does not bundle font files; caption styles rely on system/browser fonts.
  Browser DOM interactions and playback codecs were not automated in this
  environment; the state machine and generated JS are tested under Node.
- Packaging does not publish, sign or install artifacts, and platform bundles
  are data-only distributions rather than frozen executables. Windows/macOS
  behavior requires target verification; Linux/WSL smoke tests are the only
  runtime-verified target here. Complex end-to-end browser or third-party NLE
  interoperability tests are outside these deterministic fixtures.

## Integration notes

The modules expose standalone APIs and optional `add_commands(commands)` /
`execute(store, args)` helpers so the CLI and stdio MCP server can wire them in
without changing the six MCP tool names or the project format. Existing files
(including `cli.py`, `server.py`, `model.py`, `manifest.py`, `viewer.py`,
`pyproject.toml`, `ROADMAP.md` and `PROGRESS.md`) were intentionally
left untouched by this workstream; the integrator can register the five command
groups and route their JSON results through the existing CLI/MCP envelopes.
