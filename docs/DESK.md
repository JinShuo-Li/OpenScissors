# Review desk

`R4 · Build a review desk around the cut` turns the local preview service into a
loopback-only browser workspace for reviewing and revising a saved project. It
reuses the live server (`live.py`), the existing sync-compare conventions
(`compare.html`), the shared edit engine (`edit.Batch` / `edit.apply`) and the
revision `Store`. Headless editing through the SDK, CLI and MCP stays fully
usable without the desk.

## Command

Once the integrator registers the command in `cli.py` (see [Wiring](#wiring)):

```bash
openscissors -p project.osc.json desk
openscissors -p project.osc.json desk --open
openscissors -p project.osc.json desk --host 127.0.0.1 --port 0 \
  --sequence main --range 0 48 --collab-log .osc/collab/review.jsonl \
  --collab-session-id review
```

`desk` starts an opt-in HTTP server on an ephemeral port by default, prints
`OpenScissors review desk: http://127.0.0.1:<port>` to stderr and blocks until
Ctrl-C (or `--open` opens the default browser). Its Python entry points are
`desk.add_commands(commands)` and `desk.execute(store, args)`; programmatic
construction uses `desk.DeskServer(store, ...)`, `desk.DeskSession` and
`desk.add_commands`. Options: `--host` (loopback only: `127.0.0.1`, `::1`,
`localhost`), `--port` (0 = ephemeral), `--sequence`, `--range START END`,
`--session-dir`, `--session-id`, `--poll-interval` (default 0.1 s),
`--collab-log PATH`, `--collab-session-id`, `--open`.

The server watches the project file (revision polling and hot reload); the
active revision and digest are shown in the desk header and in every API
response. No script, model or external service is executed to open a desk.

## Security and loopback policy

- **Loopback only.** Binding is restricted to explicit loopback addresses;
  requests must carry a loopback `Host` header or receive `403 invalid_host`.
  There is no network-facing mode.
- **Opt-in, no desktop shell.** The desk is a plain browser page served by a
  local Python process; closing it leaves CLI/SDK/MCP editing untouched.
- **Self-contained assets.** `desk.html` is one inline HTML/CSS/JS document.
  There are no CDNs, external images, fonts or network calls (`http://` /
  `https://` / `<script src` are absent). The response sets
  `Content-Security-Policy: default-src 'self'; script-src 'unsafe-inline';
  style-src 'unsafe-inline'; img-src 'self' data:; media-src 'self';
  connect-src 'self'; object-src 'none'; base-uri 'none';
  frame-ancestors 'none'; form-action 'self'` plus `no-store`, `nosniff`,
  `X-Frame-Options: DENY`, referrer and cross-origin policies from the live
  handler.
- **Request guards.** Reuses the live server's query allow-list (unknown or
  duplicate parameters rejected), finite-number parsing, JSON-only bodies up to
  1 MB, rejection of `NaN`/`Infinity`, path-traversal rejection, and media
  artifacts confined to the project root or session directory. Desk endpoints
  reject POST on read-only routes with `405 method_not_allowed`.
- **No authentication or TLS.** Treat this as a single-user local tool; do not
  expose it through a proxy or share the port. The browser client id is a
  local convenience key, not an identity or permission boundary.

## Browser UI and keyboard map

The page (`GET /`) contains: a large monitor with live frame image or rendered
loop-preview video, large SMPTE timecode and frame readout, active revision
badge and connection/collab status, transport controls, a scrubbable timeline
with ruler, filmstrip, waveform canvas and zoomable track rows (clip bars show
selection, lock/disabled state, protected ranges and keyframe counts), and
tabs for annotations, candidates, handoff, controls and collaboration.

Transport: play/pause, step, shuttle, loop with in/out points, scrub, zoom
tracks, and `Render preview` for the current loop range. Monitor clicks select
the corresponding clip/layer (topmost active video under the cursor); track
row and clip bars select by track/clip. Filmstrip clicks and timeline clicks
seek. Frame stepping and scrubbing preserve the selected object while it still
exists; revision updates preserve the playhead and selection too.

Keyboard shortcuts (ignored while typing in inputs/selects/textarea or when
Ctrl/Meta/Alt is held):

| Key | Action |
| --- | --- |
| `Space` | Toggle play/pause |
| `←` / `→` | Step -1 / +1 frame (`Shift`: -10 / +10) |
| `J` / `K` / `L` | Shuttle backward (-1, -2, -4x), stop, forward (+1, +2, +4x) |
| `Home` / `End` | Jump to sequence first / last frame |
| `I` / `O` | Set loop in / out point at the playhead |
| `R` | Toggle region-drawing mode |
| `+` / `=` | Zoom tracks in |
| `-` / `_` | Zoom tracks out |
| `0` | Fit tracks to width |
| `Escape` | Cancel draft region / exit draw mode |

The candidate compare panel offers session-scoped preview media for a
candidate: **side-by-side** synced videos or **wipe** (candidate clipped over
base with a movable split), synchronized play/seek and optional candidate
audio (`compareAudio`). It uses the same preview conventions as the live
compare viewer. The UI shows progress, stale previews, conflicts and
reconnect status; accept/reject/fine-tune actions send explicit
`expected_revision` values and never overwrite silently.

The Controls tab lists project-local `*.scene.json` documents, loads the native
control inventory for the selected scene, displays the layer hierarchy plus
anchors, transform channels, paths, masks, easing curves and reusable props, and
lets a reviewer edit a selected control's JSON value and apply or dry-run the
patch with validation/conflict feedback. It uses only the local desk API and
remains usable without collaboration or external network access.

## HTTP endpoints

JSON responses use the common error envelope
`{"ok": false, "error": {"code", "message", "details"}}`; success payloads
carry format identifiers (`openscissors.desk.*/1`) and the active
`revision`/`digest`.

Desk endpoints (in addition to the inherited live endpoints):

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Serve self-contained `desk.html` |
| `GET /api/desk/state` | Session summary: sequence, dimensions, fps, duration, active revision/digest, capabilities, endpoints, counts, security flags, collaboration summary |
| `GET /api/desk/timeline` (`?sequence=`) | Tracks, clip summaries (`span`, picture/mix/key counts, source/time), markers, protected ranges, cues, style names, saved selections, `event_seq` |
| `GET /api/desk/selection` (`?sequence=&frame=&track=&x=&y=`) | Selection resolution and hit-testing; returns selected object/clip/track, span, source time, active layers, cues, markers, protected ranges |
| `GET /api/desk/waveform` (`?sequence=&start=&end=&bins=&solo=`) | Decoded peak/RMS dB bins and sample window (`bins` 8..4096, default 256) |
| `GET /api/desk/filmstrip` (`?sequence=&start=&end=&count=&width=`) | Evenly spaced frames with thumbnail/frame URLs (`count` 1..32, `width` 32..1024) |
| `GET /api/desk/filmstrip.png` (same + `columns`) | Contact-sheet PNG with ETag/`304` |
| `GET /api/desk/annotations` (`?sequence=&frame=&scope=all\|local\|shared&client_id=`) | Annotation list filtered by local/share visibility |
| `GET /api/desk/annotations/{id}` (`?client_id=`) | Single annotation with compact reference |
| `POST /api/desk/annotations` | Create annotation (returns record + `reference`) |
| `POST /api/desk/annotations/{id}` | `{"action":"update"}` (default) or `{"action":"delete"}` |
| `GET /api/desk/candidates` (`?status=&sequence=`) | Candidate list with computed `stale`/`stale_reason` |
| `GET /api/desk/candidates/{id}` | Single candidate |
| `POST /api/desk/candidates` | Create candidate from ordinary operations, optional synchronous preview render |
| `POST /api/desk/candidates/{id}` | `action`: `accept`, `reject`, or `fine_tune` |
| `GET /api/desk/candidates/{id}/media` (`?side=base\|candidate`) | Preview MP4 with Range/ETag/`304` |
| `GET /api/desk/handoff` (`?sequence=&limit=&direction=`) | Append-only handoff list |
| `GET /api/desk/handoff/{id}` | Single handoff |
| `POST /api/desk/handoff` | Create handoff record (POST to an existing id is `405`) |
| `GET /api/desk/scenes` | Project-local scene summaries (`openscissors.desk.scenes/1`) and folders via `SceneRegistry` under the project root |
| `GET /api/desk/controls` (`?scene=`) | Native controls inventory (`schema_version: 1`) plus scene path, canonical `scene_digest`, scene document and project revision/digest |
| `POST /api/desk/controls` | Validate and apply editable-path `patches` to a project-local scene (`dry_run`, `expected_revision`, `expected_scene_digest`/`expected_digest` optional) |

Inherited/relayed live endpoints: `GET /api/index`, `/api/manifest`,
`/api/media`, `/api/frame/{frame}`, `/api/thumbnail/{frame}`, `POST
/api/render`, `GET /api/events` (SSE), `GET /api/collab/state`, `POST
/api/collab`, and `GET /api/collab/events` (SSE). Query allow-lists apply to
every route. `GET /api/desk/state` exposes `capabilities.scenes`,
`capabilities.controls`, `capabilities.scene_controls` and
`endpoints.scenes` / `endpoints.controls`.

### Native scene controls

Scene endpoints are read-only or validated patch writers; they never execute
project code, TSX or builders. Paths must be project-relative POSIX strings
(no absolute paths, backslashes, NUL bytes or `..` segments); the resolved path
must stay inside the project root. Escapes return `403 path_escape`, malformed
scene values `400 invalid_scene`, missing files `404 scene_not_found`, and
invalid scene JSON `400 invalid_scene`.

- `GET /api/desk/scenes` scans `*.scene.json` recursively under the desk root
  with `SceneRegistry`, returning deterministic sorted summaries (including
  `error` for invalid files) and sorted folders plus `format`
  `openscissors.desk.scenes/1`, `protocol`, `revision` and project `digest`.
- `GET /api/desk/controls?scene=...` loads and validates the scene, returns
  `format: openscissors.desk.controls/1`, `protocol`, `scene`/`scene_path`
  (relative POSIX), `scene_digest` (SHA-256 of `canonical_scene_json`), the
  active project `revision`/`digest`, `controls` (`native_controls(scene)` with
  layers, hierarchy, layer_paths, anchors, paths, masks, easing_curves, props,
  reusable_props, assets, canvas, metadata and scene), and `document` (the
  canonical scene JSON object) for UI prefill.
- `POST /api/desk/controls` accepts `{scene, patches}` with optional
  `dry_run: bool`, `expected_revision: int`, and
  `expected_scene_digest` (alias `expected_digest`) strings. It validates patch
  paths/values with `load_scene` + `patch_scene_many` under a `FileLock` on
  `<scene>.lock`; unknown paths or invalid resulting scenes return
  `400 invalid_patch`, non-finite JSON bodies are rejected by the JSON guard
  (`400 invalid_json`), and in-process non-finite patch values return
  `400 invalid_value`. A stale `expected_revision` returns `409
  revision_conflict`; a stale scene digest returns `409 scene_conflict` with
  `details.current_scene_digest`; lock timeout returns `409 scene_locked`.
  When changed and not `dry_run`, the scene is written atomically with
  `dump_scene` (canonical JSON). The response (`openscissors.desk.controls.patch/1`)
  includes `changed`, `written`, `dry_run`, `patches`, `paths`, `scene`,
  `scene_digest` (resulting document digest, or would-be result on dry run),
  `current_scene_digest`, active project `revision`/`digest`, updated
  `controls` and `document`. Dry runs never modify the scene file.

### Selection and hit-testing

Default frame/track selection returns the topmost active video clip (or audio
if no video) at `frame`. With `x` and `y` (both finite, canvas-normalized
`[0,1]`), active non-muted video clips on non-muted tracks are tested from
topmost down using the inverse of the clip's picture transform and crop rect;
hits outside the crop or with `opacity <= 0` are skipped. Track selection
(`?track=`) picks that track's active clip. Frames are half-open integer
spans; out-of-range frames are rejected.

### SSE events and recovery

`GET /api/events` streams:

```
retry: 1000

event: hello
data: {"session_id", "revision", "digest", "event_seq", "since", "collab"}

id: <seq>
event: <kind>
data: {"format":"openscissors.live.event/1","seq","kind","session_id","revision","data":{...}}
```

Events use a bounded monotonic hub (last 256 events). Replay starts with
`?since=N` or `Last-Event-ID: N` (the header takes precedence); without either
it starts at the current `last_seq`. Desk event kinds:

- `annotation`: `data.action` is `created` / `updated` / `unshared` /
  `deleted` — emitted only when a record is or was shared; local-only changes
  emit nothing.
- `candidate`: `data.action` is `created`, `updated`, `progress` (with `side`,
  `phase`, `rendered`, `total`), `ready`, `preview_error`, `accepted`, or
  `rejected`; non-progress events include the public candidate.
- `handoff`: `data.action: "created"` with `handoff_id`, `direction`, and the
  record.
- `collab`: relayed collaboration events/summaries; revision updates also
  refresh desk state.

The page reconnects with exponential backoff (0.4 s–5 s), tracks the last
event id, deduplicates replays, detects history gaps (`event_seq - since >
256`) and re-fetches state. A revision mismatch invalidates stale preview
media immediately.

## Coordinate contract

All desk coordinates are normalized to a top-left origin, x right, y down,
unless a space says `_px`. Spaces are `canvas_norm`, `canvas_px`,
`source_norm`, `source_px`.

- `pixel_to_normalized(rect, w, h)` / `normalized_to_pixel(rect, w, h)` convert
  rectangles; rectangles must have positive width/height and lie inside bounds.
- `proxy_scale(rect, from_size, to_size)` rescales a pixel rectangle through
  normalized space, preserving relative geometry across proxy resolutions.
- `map_point` / `map_geometry` map points/rectangles between canvas and source
  spaces using the clip's `Picture` transform (matching `composite.layer`):
  `crop=(left,top,right,bottom)` normalized source edges; `frame_w =
  sw*(right-left)`, `frame_h = sh*(bottom-top)`; `fit` scales are
  `contain=min`, `cover=max`, or separate `stretch` scales; with
  `alpha=scale*cos(rotation)`, `beta=scale*sin(rotation)` and source center
  `((left+right)/2, (top+bottom)/2)`, `u=(sx-cx)*sw`, `v=(sy-cy)*sh`,
  `dx=alpha*sx_fit*u + beta*sy_fit*v`, `dy=-beta*sx_fit*u + alpha*sy_fit*v`,
  and canvas pixels `(cw*position_x + dx, ch*position_y + dy)`. Rotation
  follows the project's OpenCV-style positive angle. The inverse is used for
  hit-testing; degenerate transforms raise `ValueError`.
- `reframe_window(source_size, canvas_size, center=(.5,.5))` returns the
  largest source-normalized window matching the canvas aspect ratio (vertical
  reframing for portrait canvases, horizontal for the reverse), centered and
  clamped inside the source. Mapping that window onto the canvas fills `[0,1]`
  without stretching; inverse mapping is `x = win.x + px*win.width`,
  `y = win.y + py*win.height`. `reframe` cannot be combined with non-default
  crop/rotation/scale/fit/position overrides.
- Numeric examples verified by tests: `pixel_to_normalized` of
  `(12.8, 9.6, 19.2, 9.6)` on `128x96` is `(0.1, 0.1, 0.15, 0.1)`;
  `proxy_scale((64,36,128,72), 640x360 -> 1920x1080)` is
  `(192, 108, 384, 216)`; source rect `(0.25,0.25,0.5,0.5)` on `200x100` with
  crop `(0.25,0.25,0.75,0.75)` fills the canvas; rotation 90 maps source point
  `(0.75,0.5)` on `100x100` to canvas `(0.5,0.25)` and rect
  `(0.25,0.4,0.5,0.2)` to AABB `(0.4,0.25,0.2,0.5)`; scale `0.5` shrinks rect
  `(0.25,0.25,0.5,0.5)` to `(0.375,0.375,0.25,0.25)`; vertical reframing
  `1920x1080 -> 1080x1920` yields window
  `{x:0.341796875, y:0, width:0.31640625, height:1}`; source point
  `(0.25,0.75)` maps to canvas `(0.4208984375, 0.75)`, and canvas center maps
  to source pixel `(960, 540)`.

### Annotation geometry and source mapping

An annotation stores `geometry`:

- `normalized`: canonical rect in `[0,1]` canvas space.
- `pixel`: canonical rect on the sequence canvas (`canvas.width/height`).
- `canvas`: `{"width", "height"}` of the sequence.
- `proxy` (optional): `{"width", "height", "pixel"}` where `pixel` is the same
  rect in proxy pixels.

Create accepts `normalized`, `pixel`, or both. If `proxy` is supplied, input
`pixel` is interpreted in proxy space (`pixel_to_normalized(pixel, proxy.w,
proxy.h)`); after canonicalization `geometry.pixel` is always canvas pixels and
`geometry.proxy.pixel` records proxy pixels. When both normalized and pixel are
provided they must agree within `max(0.05, max(ref_w, ref_h) * 1e-5)` or the
request fails with `400 invalid_geometry`.

When the annotation resolves to a source clip (`object` omitted/null picks the
topmost active video clip, or an explicit clip/track/canvas object), the backend
also stores `source` mapped from `canvas_norm` to `source_norm` using the clip's
picture settings at the annotation frame (keyframed `x`/`y`/`scale`/`rotation`
are evaluated at the local frame) or an explicit `transform` override
(`crop`, `rotation`, `scale`, `fit`, `x`, `y`, or `reframe`). `source` contains
`space`, `normalized`, `pixel`, `width`, `height`, `asset`, `clip_id`, `track`
and `within_source`; `source_time` contains rational seconds and float seconds
when the frame maps into the clip's source clock. `reference` is the compact
reviewer-to-agent document:

```json
{
  "format": "openscissors.desk.reference/1",
  "id": "ann-…", "sequence": "main", "frame": 2,
  "span": {"start": 0, "end": 24, "length": 24},
  "timecode": "00:00:00:02", "revision": 3,
  "comment": "…",
  "object": {"kind": "clip", "id": "base", "track": "V1", "label": "base"},
  "geometry": {"normalized": {}, "pixel": {}, "canvas": {}, "proxy": {}},
  "source": {}, "source_time": {}, "transform": {}
}
```

Optional fields (`proxy`, `source`, `source_time`, `transform`) are omitted
when absent.

## Annotations: local by default

Annotations are durable local records under `.osc/desk/annotations.json`
(written atomically under a file lock; bounded to 1000 records, comments to
4000 characters). They are **not** part of the project document or undo
history; each records `revision`/`digest`, `created_revision`,
`updated_revision`, `sequence`, `frame`, half-open `span`, `timecode`,
`comment`, `object`, `geometry`, `transform`, `source`, `source_time`,
`shared` and optional `client_id`.

- Creating without `shared` keeps the annotation local (`shared: false`).
  Local annotations are visible to the owning `client_id`, and to unfiltered
  reads; list/get with another `client_id` omit or return `404
  annotation_not_found`.
- Sharing is an explicit update (`{"action":"update","shared":true}`). Shared
  annotations are visible to everyone and appear in handoff snapshots.
  Unsharing (`shared:false`) emits `unshared`; deleting a shared annotation
  emits `deleted`. Local creates/updates/deletes emit no SSE event.
- `expected_revision` on create/update is checked against the active project
  revision; mismatch returns `409 revision_conflict` with both revisions.
- Create requires a comment and frame/span (`frame` alone creates a
  one-frame span; explicit `span` must satisfy `0 <= start < end <= duration`;
  updating `frame` with `span` requires the frame to lie inside the span).
  Invalid geometry/object/span return `400` with a specific code
  (`invalid_geometry`, `invalid_object`, `invalid_span`, etc.).
- `scope=all|local|shared` filters list results; `frame` filters by span
  containment. Update allows comment/text, frame, span, geometry, object,
  label, shared, client_id, transform, expected_revision; `sequence` is
  immutable.

## Candidate edits

A candidate wraps an ordered JSON array of ordinary edit operations
(`edit.Batch` records — trims, mix/gain, captions/text, picture transforms,
keyframes, and any other valid operation). Creation:

- Validates the operations with `edit.Batch` and dry-runs `edit.apply(project,
  *ops, root)`. Errors return `400 invalid_operations`.
- Records `base_revision`/`base_digest`, `expected_revision` (defaults to the
  current revision; a supplied mismatch returns `409 revision_conflict` with
  `details.reason = "expected_revision_mismatch"`), `operations`,
  `operation_kinds`, `changed`, `window`, `status: "open"`, `version`, and
  preview metadata.
- `window` defaults to the union of affected operation spans (full sequence
  for global operations); explicit `window`/`start`/`end` may narrow it.
- With `render: true` (default), base and candidate previews are rendered
  synchronously through `media.render(..., preview=True, window=window)` into
  session-scoped `candidates/<id>/{base,candidate}.mp4`, publishing progress
  events and ending `ready` or `preview_error`. `render: false` leaves
  `preview.status = "not_rendered"`. Preview media is served only from the
  session directory and supports Range/ETag/`304`; unavailable media returns
  `404 preview_not_ready`, escaping paths `403 path_escape`.

Public candidate fields add `stale`, `stale_reason` (`revision_changed`,
`project_changed`, or `null`), `current_revision`, `current_digest`, and
`media_urls`; an open candidate is stale when its base revision or digest
differs from the active project.

Actions (`POST /api/desk/candidates/{id}`):

- `accept`: requires `expected_revision` (missing/non-integer → `400
  invalid_request`). Checks status (`409 candidate_closed`), expected revision
  (`409 revision_conflict`), stale base (`409 stale_preview` with
  `details.rebase_required = true`), revalidates operations (`409
  operation_conflict`) and commits the same operations through
  `Store.commit(*ops, expected=expected)` in one atomic batch. A Store conflict
  returns `409 revision_conflict`; a failed commit leaves the project
  untouched. On success the candidate becomes `accepted` with
  `accepted_revision`/`accepted_digest` and a `resolution` record, and the
  response reports the committed revision and `changed` flag. Accepting a
  closed candidate returns `409 candidate_closed`.
- `reject`: records optional `reason` (≤ 500 chars), `client_id`, checks
  `expected_revision` type when supplied, sets `status: "rejected"` and emits
  `rejected`; project revision is unchanged. Closed candidates return `409
  candidate_closed`.
- `fine_tune`: requires at least one of `operations`, `window`, `start`,
  `end`, `title`, `description`; supports `render` and `expected_revision`.
  A stale candidate requires `rebase: true` (otherwise `409 stale_preview`);
  rebase revalidates against the current project and returns `409
  rebase_failed` if the operations no longer apply. Success increments
  `version`, resets `base_revision`/`base_digest` to current, optionally
  re-renders and publishes `updated` (+ `ready`/`preview_error`).

The UI templates cover trim, gain, caption/text, transform and keyframe edits;
the Candidates tab also submits operations through the collaboration channel
(`POST /api/collab` action `submit` with policy `strict`, `rebase`, or
`propose`).

## Collaboration and handoff

The desk reuses the existing collaboration protocol on `/api/collab` and
`/api/collab/state` (see `LIVE.md` for the full collab protocol; six MCP tools
are unchanged). Pass `--collab-log PATH` (with optional
`--collab-session-id`) to attach a `FileCollabBroker`: every request reloads
its durable JSONL log under an exclusive file lock, so multiple local clients
share state and can reopen it later. Without a log, the desk reports
collaboration disabled; an in-process `CollabBroker` may be supplied
programmatically by integrators.

- Two clients editing the same clip: the first submits with
  `expected_revision` and applies; the second submits against the stale
  revision and receives HTTP 409 `revision_conflict` with an explicit `conflict`
  record (`id`, `kind`, `status: "open"`, client/user, reason
  `resource_conflict`, expected/current revisions, operations, tracks, clips,
  overlapping resources). No silent overwrite occurs; the conflicting edit is
  not committed and remains open for explicit resolution/reapply.
- A third client editing a disjoint track can submit the same stale expected
  revision with `policy: "rebase"`; because resources do not overlap and the
  projection applies, the edit commits as `status: "rebased"` with
  `rebased_from` and `base_revision`, preserving both edits.
- `FileCollabBroker` replay with the same log and session id reproduces the
  revision, project digest, clients and open conflicts after a restart.

Handoffs (`POST /api/desk/handoff`, durable append-only
`.osc/desk/handoffs.json`, up to 500 records) carry `from`/`to` parties
(strings or `{id, role, name}` with roles `human`, `agent`, `reviewer`,
`editor`, `other`), inferred/validated `direction` (`human_to_agent` or
`agent_to_human`), `note` (≤ 4000), optional `reply_to`, `frame` / `playhead`
(`frame`, `timecode`, `time_seconds`), an optional `span`, a selection snapshot
at the playhead, shared annotation references and a snapshot of open
candidates (`id`, `title`, `version`, `base_revision`, `changed`,
`operation_kinds`, `stale`, `window`, `media_urls`). If `annotations` is
omitted, all shared annotations for the sequence are included; an explicit
list must reference existing shared annotations (`400 unknown_annotation` /
`annotation_not_shared`). Records store the active `revision`/`digest` and are
numbered `handoff-1`, `handoff-2`, …; posting to an existing handoff id returns
`405 method_not_allowed`. The UI supports human→agent and agent→human return
(`reply_to` the latest human→agent handoff); the handoff tab shows the
playhead, selection, shared references and stale candidate state.

## Tests and evidence

Verified on 2026-12-20 from base `6ace478` (shared working tree; integrator
wiring and commits owned by the integrator):

- Desk tests: `tests/test_review_desk.py` (8 tests) — coordinate numerics
  (proxy scaling, crop, rotation, scale, reframing, invalid inputs), real
  loopback `DeskServer` over ephemeral port (HTML/CSP/security headers, raw
  Host guard and traversal rejection, query guards, state/timeline/selection/
  waveform/filmstrip JSON and PNG ETag/304), annotation local/share/visibility/
  reference/Source mapping/SSE created-updated-unshared-deleted, candidate
  lifecycle using the shared edit engine (`trim`, `mix`, `captions`, `picture`
  with keyframes), preview media Range/304, stale detection, conflict and
  rebase fine-tune, reject/closed errors, SSE progress/ready and recovery
  replay with `Last-Event-ID` precedence, native scene listing via
  `GET /api/desk/scenes`, controls inventory GET, dry-run and applied
  `POST /api/desk/controls` patches with file updates and inventory refresh,
  traversal/absolute/unknown-path/non-finite/stale-revision/stale-digest
  rejection, CLI parser/execute wiring, and Node `node --check` plus VM
  helper/DOM-stub assertions on extracted `desk.html` JavaScript including the
  Controls-tab presence and control path/value helpers.
- Collaboration tests: `tests/test_review_collab.py` (2 tests) — two clients on
  the same clip with explicit conflict/no overwrite plus a third client on a
  disjoint track rebased through `FileCollabBroker`, log replay parity; and a
  human→agent→human handoff with local/shared annotation visibility, candidate
  handoff snapshots, append-only guard, CLI `show` and store/desk/digest
  reopen parity.
- Commands run:

```bash
.venv/bin/python -m pytest -q tests/test_live.py tests/test_collab.py \
  tests/test_viewer.py tests/test_compare.py tests/test_review_desk.py \
  tests/test_review_collab.py
# 28 passed in 10.74s
.venv/bin/ruff check src/openscissors/live.py src/openscissors/collab.py \
  src/openscissors/desk.py tests/test_review_desk.py tests/test_review_collab.py
# All checks passed!
# extracted desk.html script -> node --check -> NODE_CHECK_OK
```

Scene controls verification on 2026-12-20 (current working tree):

```bash
.venv/bin/python -m pytest -q tests/test_motion_parity.py \
  tests/test_review_desk.py tests/test_motion_workflows.py tests/test_cli.py \
  tests/test_mcp_motion_scoring.py
# 28 passed in 9.26s
.venv/bin/ruff check src/openscissors/desk.py src/openscissors/motion.py \
  src/openscissors/server.py tests/test_motion_parity.py \
  tests/test_review_desk.py tests/test_mcp_motion_scoring.py
# All checks passed!
# extracted desk.html script -> node --check -> NODE_CHECK_OK
```

The full suite is reserved for final integration verification (`python -m pytest -q`).

## Limitations

- Loopback local tool only: no authentication, TLS, CSRF tokens, multi-user
  identity or distributed consensus; annotations/handoffs/candidates are not
  in project undo history and do not bump the active revision.
- Candidate previews are session-scoped artifacts; a new session starts with
  no preview media unless the same `--session-dir` is reused. Preview renders
  write the whole requested window for both base and candidate.
- Progress events are not throttled per frame; the hub keeps only the last 256
  events, so very long renders can evict early progress events (the client
  handles gaps by re-fetching state).
- `FileCollabBroker` is turn-based via the JSONL log; only an in-process
  `CollabBroker` provides live subscription callbacks. The desk page polls
  refreshes on SSE/collab summaries.
- Coordinate/hit-testing models the affine `Picture` placement, crop, fit,
  opacity and keyed x/y/scale/rotation; it does not model perspective
  `corners`, masks, chroma key, blend modes, corner radius, blur, shadow,
  grain or nested-sequence internal transforms. `source_time` may be null at
  frames that do not map cleanly to the clip clock.
- Browser UI checks are JS syntax validation and Node VM helper/DOM-stub
  assertions plus real HTTP integration tests; this environment has no
  headless Chromium, so pointer drawing, video playback and audio device
  behavior were not exercised by automated browser tests.
- Waveform/filmstrip decode through the existing live pipelines (in-memory
  bounded caches); no audio-device or long-timeline performance claims are
  made here.
- Native scene controls read and patch `*.scene.json` files outside the project
  document and its undo history: `expected_revision` checks the active project
  revision while `expected_scene_digest` guards the scene file itself. The
  Controls tab shows inventory/values from the last load and does not render
  scene frames; after an external scene change, reload controls before patching
  to avoid a `scene_conflict`.

## CLI and packaging integration

`openscissors -p project.osc.json desk [--host 127.0.0.1] [--port 0]
[--range START END] [--open]` is wired into the shared CLI through
`desk.add_commands` / `desk.execute`. `desk.html` is listed in
`[tool.setuptools.package-data]` and in `packaging.REQUIRED_HTML`, so release
completeness checks and clean-install verification require it. `live.py`
exposes `LiveServer.session_class` and `LiveServer.handler_class` for
`DeskServer`; no new MCP tool is added and the six existing tools remain
unchanged.
