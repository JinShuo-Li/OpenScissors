# Live Preview, Local Collaboration and Managed Color

This guide covers the three opt-in Slice G surfaces added as standalone modules:

- `src/openscissors/live.py` - a loopback-only live preview HTTP/SSE server;
- `src/openscissors/collab.py` - a single-host multi-client collaboration
  protocol, in-process broker and durable JSONL file broker;
- `src/openscissors/color_management.py` - explicit managed color transforms
  compiled to deterministic legal `.cube` LUTs for the existing renderer.

All three modules reuse the existing edit engine, project records, planner,
renderer and Store revision model. Ordinary project editing does not require a
live server, a collaboration session or a managed-color transform. No existing
module, CLI entry point, MCP tool or build file is modified by these additions;
the optional CLI hooks below are registration helpers for the integrator.

---

## 1. Opt-in live preview (`live.py`)

### Architecture

`LiveSession` owns a pinned project snapshot, revision/digest tracking, preview
artifacts, frame and thumbnail caches, cache counters and an `EventHub`.
`LiveServer` puts a stdlib `ThreadingHTTPServer` around that session, binds an
explicit loopback address, and starts a small polling thread that calls
`LiveSession.refresh()`.

- **One renderer path.** Range previews call `media.render(..., preview=True,
  window=..., root=..., stats=..., progress=...)`. Frames call
  `video.frames(..., preview=True, stats=...)`. Both go through the existing
  planner/renderer; `manifest["plan"]` is exactly the planner output for the
  requested window.
- **Revision detection.** `refresh()` reloads `store.load()` and compares both
  revision and a SHA-256 digest of the serialized project. A change publishes a
  `revision` SSE event containing previous revision/digest, new revision/digest
  and `changed: true`. Requests also refresh synchronously, so watcher polling
  is only needed for idle clients.
- **Cache identity.** A preview key is the first 24 hex characters of
  `sha256("<project digest>:<sequence>:<start>:<end>")`. A new revision or
  project digest produces a new key and makes the old preview unavailable by
  current-range lookup. An explicit cached `key` pins the previously rendered
  artifact for media retrieval.
- **Artifact storage.** All generated files live under the session directory
  (default `<project root>/.osc/live/<session_id>/`), in `previews/`, `frames/`
  and `thumbnails/` subdirectories. Writes use a temporary file and
  `os.replace`; no generated media is inserted into the project or undo
  history.
- **No MCP listener.** The server never opens a stdio or network MCP listener.
  `index()` reports `opt_in_server: true`, `editing_required: false`,
  `editing_independent: true` and `mcp_listener_added: false`.

### Python usage

```python
from openscissors.live import LiveServer
from openscissors.store import Store

store = Store("project.osc.json")
with LiveServer(store, host="127.0.0.1", port=0, sequence="main") as live:
    print(live.url)          # http://127.0.0.1:<ephemeral-port>
    print(live.port)
    # Block here, or drive endpoints while this thread owns the context.
```

`LiveServer(store, *, host="127.0.0.1", port=0, sequence="main",
root=None, session_dir=None, default_window=None, poll_interval=0.1,
collab_broker=None, session_id=None, sse_heartbeat=15.0)`.

- `port=0` asks the OS for an ephemeral port. Reusing the same explicit port
  after `stop()` works because the server sets `allow_reuse_address`; starting a
  stopped instance again raises `RuntimeError`.
- `stop()`/`close()` are idempotent. They publish a `shutdown` hub event, close
  the hub so SSE handlers drain and exit, shut down and close the HTTP server,
  join the watcher/HTTP threads, and unsubscribe from an attached collaboration
  broker.
- `default_window` (`FrameRange` or `{start, end}`) applies only when a manifest
  request omits both `start` and `end` and targets the configured sequence.
  Query or Python arguments override it.
- A failed bind closes the session and leaves the instance stopped. An
  occupied port raises the underlying `OSError`.
- Host validation accepts `127.0.0.1`, `::1` or `localhost` (normalized to
  `127.0.0.1`). Wildcard, LAN and hostname bindings raise `ValueError`.
- `LiveSession` exposes the same planning/render methods directly for
  in-process use: `index()`, `manifest(...)`, `render_preview(...)`,
  `media_lookup(...)`, `frame_artifact(frame)`, `thumbnail_artifact(frame,
  width=320)`, `frame_png(...)`, `thumbnail_png(...)`, `refresh()`.

`LiveSession` and `LiveServer.endpoints` use versioned payloads:
`openscissors.live/1`, `openscissors.live.index/1`,
`openscissors.live.manifest/1` and `openscissors.live.event/1`.

### HTTP endpoints

All JSON errors use `{"ok": false, "error": {"code": "...", "message": "...",
"details": {...}}}`; successful responses carry their format string and data.

| Method | Path | Query / body | Result |
| --- | --- | --- | --- |
| GET, HEAD | `/` | none | Minimal inline HTML/CSS/JS preview page, no external assets |
| GET, HEAD | `/api/index` | none | Revision/digest, sequence dimensions/fps, endpoints, state summary, cache stats, security/collaboration summary |
| GET, HEAD | `/api/manifest` | `sequence`, `start`, `end` | Planner `plan`, window, clock/timecode/sample math, full playback manifest, preview readiness, tracks, markers, protected ranges, cache stats, managed-color and collaboration metadata |
| POST | `/api/render` | JSON `{sequence?, start?, end?, force?}` | Renders/reuses a preview MP4; returns window, key, media URL, width/height/bytes, renderer stats, `reused` |
| GET, HEAD | `/api/media` | `sequence`, `start`, `end`, or pinned `key` | Streams cached MP4; Range, conditional and `If-Range` handling |
| GET, HEAD | `/api/frame/<frame>` | `sequence` | Cached full-resolution PNG frame |
| GET, HEAD | `/api/thumbnail/<frame>` | `sequence`, `w` (default 320, 1..4096) | Cached proportional PNG thumbnail (Lanczos) |
| GET | `/api/events` | `since`, `kinds` | Live SSE stream |
| GET, HEAD | `/api/collab/state` | none | Collaboration snapshot when a broker is attached; otherwise 404 `collaboration_disabled` |
| POST | `/api/collab` | Collaboration JSON request | Broker response; errors map to HTTP status (see below) |
| GET | `/api/collab/events` | `since` | SSE stream filtered to `collab` hub events |

HTTP methods outside GET/HEAD/POST return 405. Unknown paths return 404
`not_found`. Missing/malformed query values return 400 (`invalid_query`,
`invalid_range`, `invalid_frame`, `invalid_width`). Unknown sequences return
404 `unknown_sequence`.

#### Playback manifest

`manifest` returns:

- `window` with half-open integer frame bounds and `length`;
- `plan` from `plan(sequence, window)`;
- `clock` with exact fps/frame-rate strings, frame duration, start/end seconds,
  timecodes and sample positions from the shared clock;
- `playback`:
  - `mode`: `"full"` when the window covers the whole sequence, otherwise
    `"range"`;
  - `loop: true`, `step: 1`, `slider: true`, `controls` for step forward/back,
    loop and scrub;
  - `start_frame`, `end_frame`, `frame_count`, `frame_duration_seconds`, `fps`;
  - `manifest_url`, `frame_url_template`, `thumbnail_url_template`,
    `events_url`.
- `preview`: `ready`, `cache_key`, `reused`, renderer stats when present, and
  `media_url`/`url`; when not rendered, `render_request` describes the exact
  `{sequence, start, end}` to POST to `/api/render`.
- `tracks` (full track/clip records), `markers`, `protected`;
- `cache` with aggregate counters and per-cache views;
- `managed_color` from `session_color_metadata` (explicit-only, metadata only);
- `collaboration` summary and `event_seq`.

`index` also reports `duration_frames`, `width`, `height`, `fps`, `sequences`,
`default_window`, capabilities, endpoint URLs, `state` (track shapes with
`clip_count` and no embedded clips, plus the full project), cache stats and
security/collaboration summaries.

#### Media and conditional requests

- `/api/media` without `key` requires the current revision's preview for that
  sequence/window. If absent, it returns 404 `render_required` with details
  including revision, digest, window, current key, `stale` (true if an artifact
  for the same range exists for an older digest), render URL and request body.
- `/api/media?key=<24 hex>` returns that cached preview if present, and rejects
  malformed keys (400 `invalid_cache_key`) or unknown/missing artifacts (404
  `preview_not_found`). Supplying a mismatched `sequence` is rejected.
- Media responses support `ETag` (the preview key), `If-None-Match` (304),
  `Accept-Ranges: bytes`, single byte `Range` forms (`bytes=a-b`, `bytes=a-`,
  `bytes=-n`), 206 partial responses with `Content-Range`, 416 with
  `Content-Range: bytes */total`, and `If-Range` (only applies the range when
  the validator matches; otherwise sends full 200). Multipart ranges are
  rejected as unsatisfiable.
- Frame/thumbnail responses support `ETag`/`If-None-Match` (304) and HEAD.
- Frame/thumbnail cache keys include the project digest, sequence, frame
  (and width for thumbnails). Cache stats distinguish hits and misses per cache
  plus aggregated renderer region-cache hits/misses.
- Preview `force: true` re-renders the range even on a cached hit. `reused` is
  exposed in render/manifest responses and cache stats on `/api/index`.

#### SSE events and progress

`GET /api/events` and `/api/collab/events` return
`Content-Type: text/event-stream`, send `retry: 1000`, then `event: hello` with
`{session_id, revision, digest, event_seq, since, collab}`. Subsequent SSE
events use `id: <hub seq>`, `event: <kind>`, and a JSON envelope:

```json
{"format": "openscissors.live.event/1", "seq": 4, "kind": "render",
 "session_id": "...", "revision": 3, "data": {"...": "..."}}
```

Event kinds include `revision`, `progress`, `render`, `frame`, `thumbnail`,
`collab` and `shutdown` (`EventHub` is bounded to 256 retained events).

- `since` may be a non-negative integer query parameter or the standard
  `Last-Event-ID` header. With neither supplied, the stream starts from the
  current tail; an explicit `since=0` replays retained history.
- `/api/events` accepts comma-separated `kinds=` to filter selected kinds.
  `/api/collab/events` filters to `collab` only.
- Rendering publishes `progress` (`phase: "start"`, renderer progress phases,
  and `phase: "complete"` with `rendered`/`total`), then `render` with key,
  reuse flag, media URL and renderer stats. Frame and thumbnail retrieval emits
  matching cache events.
- SSE writes a `: keepalive` comment when idle for `sse_heartbeat` seconds
  (minimum 0.1). Closing the hub during `stop()` drains queued events and ends
  clean streams; broken client connections are dropped silently.

### Optional CLI helper

`live.add_commands(commands)` registers a `live` subparser, and
`live.execute(store, args)` runs the server until interrupted or stopped. It
accepts `--sequence`, `--host`, `--port`, `--range START END`,
`--session-dir`, `--session-id`, `--poll-interval`, `--collab-log` and
`--collab-session-id`. When `--collab-log` is given it constructs a
`FileCollabBroker` rooted at the store's directory. The intended integrator
wiring is:

```python
from . import live

# during parser construction:
live.add_commands(commands)

# in command dispatch after Store(args.project):
case "live":
    return live.execute(store, args)
```

The resulting command shape is `openscissors live -p project.osc.json --host
127.0.0.1 --port 0 --range 0 48`. As noted above, this repository change does not
edit `cli.py`; the helper is ready for that wiring.

### Security and path scoping

- Binding is restricted to loopback. Every request must also carry a loopback
  `Host` header (`localhost`, `127.0.0.1`, or another loopback IP, optionally
  with a port); hostile or missing Host headers receive 403 `invalid_host`,
  guarding against DNS rebinding.
- Request paths are percent-decoded once as strict UTF-8. NUL bytes, backslashes
  and `..` path segments are rejected (400 `invalid_path`/`path_escape`).
- Query parameters are allow-listed per endpoint, duplicate parameters are
  rejected, and unknown parameters return 400.
- JSON POST bodies require `Content-Length`, are capped at 1,048,576 bytes
  (413 `payload_too_large`), reject non-JSON content types when one is supplied
  (415), reject `NaN`/`Infinity` constants, require a JSON object and reject
  unknown fields.
- Session directories must resolve inside the project root and may not equal the
  root itself. Artifact path construction resolves under the session directory;
  media retrieval re-resolves the stored artifact path and refuses to serve
  anything outside the session directory (defense in depth, including symlink
  escape).
- Non-streaming responses set `Cache-Control: no-store`;
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
  `Cross-Origin-Resource-Policy: same-origin` and `X-Frame-Options: DENY`.
  SSE responses use `Cache-Control: no-cache, no-transform` instead. The inline
  HTML page has a restrictive self-only Content-Security-Policy and loads no
  external resources.

### Honest limits

- The live server is a local, single-host preview surface. It is not an
  authenticated or TLS server, adds no remote access control and must remain
  bound to loopback. The Host guard is a DNS-rebinding defense, not user
  authentication.
- Preview MP4s are rendered with the existing preview settings (`preview=True`)
  and are not necessarily final delivery encodes. Frame and thumbnail requests
  decode/encode through the existing engine, so they are proportionally
  expensive on first access; only the latest session caches and the SSE hub are
  in memory (no cross-process service).
- SSE event history retention is bounded (256 events). A client reconnecting
  from an evicted sequence cannot replay dropped events; it should request a
  fresh manifest/snapshot. No WebSocket transport or live push of rendered
  pixels exists.
- The preview caches persist on disk for the session directory but are not
  garbage-collected automatically; use a fresh session directory or remove old
  session artifacts when desired.
- `LiveSession.render_preview` serializes rendering with a session lock; large
  windows block other rendering/frame requests on that session.

---

## 2. Shared timeline collaboration (`collab.py`)

### Model and guarantees

`CollabSession` is a serialized local session around one OpenScissors `Store`.
The Store remains the single source of truth for project content and revisions;
collaboration adds:

- optimistic operation submission against an `expected_revision`;
- conflict detection, durable conflict records and explicit resolution;
- shared ephemeral selection/transport/playhead presence and join/leave;
- advisory per-track/span locks that compose with protected ranges;
- per-client undo/redo ownership on the existing Store history;
- branch creation/edit/merge/delete coordinated through the Store branch model;
- an append-only, fsync'd JSONL event log and deterministic state snapshots.

This is explicitly **not** a distributed CRDT. There is no peer-to-peer
transport, consensus, clock synchronization, automatic merge of arbitrary
concurrent edits, authentication or reconnect delivery guarantee. All edits are
applied by the existing edit engine through one atomic `Store` lock/write per
accepted batch. A rejected operation or failed conflict resolution leaves the
active timeline unchanged.

### Session and event log

```python
from openscissors.collab import CollabSession
from openscissors.store import Store

session = CollabSession(
    Store("project.osc.json"),
    session_id="edit-room",            # safe [A-Za-z0-9_][A-Za-z0-9_.-]* id
    # log_path defaults to <root>/.osc/collab/<session_id>.jsonl
)
session.join("alice", user="Alice")
session.submit(
    "alice",
    [{"op": "move", "clip_id": "one", "track": "V1", "at": 20}],
    expected_revision=session.snapshot()["revision"],
)
```

- The default log is `<root>/.osc/collab/<session_id>.jsonl`. Supplying a
  `log_path` (relative paths resolve under `root`) uses that file; an existing
  log must begin with `session_opened`, have contiguous `seq` numbers and a
  matching `session_id`.
- Each event has `format: "openscissors.collab.event/1"`, `seq`, `kind`,
  `session_id` and `revision`. Events contain no timestamps, so replay and
  snapshots are deterministic. Every emit appends canonical JSON with a
  trailing newline, flushes and `fsync`s before applying to in-memory state and
  notifying subscribers.
- A new log emits `session_opened` with base revision and undo/redo depths.
- Lifecycle events include `client_joined`, `client_rejoined`, `client_left`,
  `presence_updated`, `lock_acquired`, `lock_released`, `operation_applied`,
  `operation_noop`, `operation_rejected`, `conflict_created`,
  `conflict_resolved`, `undo_applied`, `redo_applied`, `external_change`,
  `branch_created`, `branch_edited`, `branch_deleted` and `session_closed`.
- `close(client_id=None)` appends `session_closed`. A closed session rejects
  mutating/join operations with `session_closed` but still permits `snapshot()`
  for final state capture.

### Protocol and broker API

`CollabBroker(session).handle(request)` accepts a pure JSON object with an
`action` field and returns either `{"ok": true, ...}` or
`{"ok": false, "error": {"code", "message", "details"?}}` (plus `conflict` for
conflict errors). Unknown or missing fields are rejected. Subscribers receive
copies of emitted events via `subscribe(listener)`, which returns an
unsubscribe callback.

| Action | Fields | Behavior |
| --- | --- | --- |
| `join` | `client_id`, `user?`, `metadata?`, `selection?`, `transport?`, `after_seq?` | Join once with initial presence; optional replay after sequence |
| `rejoin` | `client_id`, `user?`, `selection?`, `transport?`, `after_seq?` | Rejoin with fresh presence; returns replay events and snapshot (default replay from 0) |
| `leave` | `client_id` | Remove client and release its locks |
| `presence` | `client_id`, `selection?`, `transport?`, `frame?`, `playhead?`, `playing?`, `loop?`, `rate?`, `range?` | Update shared presence; selection tracks/clips and transport bounds validated |
| `snapshot` | none | Deterministic state snapshot |
| `events` | `after_seq?`, `kinds?`, `limit?` | Retained log events; `limit` returns the last N selected |
| `submit` | `client_id`, `operations`, `expected_revision?`, `policy?` | Validate/apply one atomic `Batch`; policies below |
| `project` | `operations`, `base_revision?`, `client_id?` | Dry-run projection against current or a retained Store undo/redo revision |
| `resolve` | `conflict_id`, `client_id`, `resolution?`, `operations?`, `force?` | Resolve a conflict: `apply`, `transform` or `discard` |
| `reapply` | `conflict_id`, `client_id`, `operations?`, `force?` | Convenience: `apply` without operations, `transform` with operations |
| `lock` / `acquire_lock` | `client_id`, `track`, `sequence?`, `span?`/`range?`, `label?`, `lock_id?` | Acquire advisory track/span lock |
| `unlock` / `release_lock` | `client_id`, `lock_id?` or `track`, `sequence?`, `force?` | Release a lock; `force` allows releasing another client's lock |
| `locks` | none | Current locks with refreshed protected clip ids |
| `undo` / `redo` | `client_id`, `expected_revision?`, `force?` | Owner-coordinated Store history step |
| `create_branch` | `client_id`, `name`, `expected_revision?` | Create a branch at the expected current revision |
| `edit_branch` | `client_id`, `name`, `operations`, `expected_revision?` | Apply an atomic batch on a branch and record its operations |
| `merge_branch` | `client_id`, `name`, `mode?` (`promote`/`reapply`), `expected_revision?`, `remove?` | Publish branch snapshot or replay branch operations; optional removal |
| `delete_branch` | `client_id`, `name` | Delete a Store branch and emit `branch_deleted` |
| `close` | `client_id?` | Close the session log |

`FileCollabBroker(store_path, log_path, *, session_id=None, root=None)` wraps
the same protocol for multiple local processes or threads. Each `handle`
acquires an in-process lock and an exclusive `FileLock` (`<log>.lock`), creates
a fresh `Store`/`CollabSession` that replays the JSONL log, dispatches through
`CollabBroker`, and returns the response. Thus durable state is reloaded per
request; concurrent requests are serialized by the file lock. If `session_id`
is omitted, the log filename stem is used. `events()` returns the raw parsed
log lines. File locking concerns the broker only; another process writing the
project file directly is treated as an external Store change on the next sync.

The live server can expose a broker over HTTP and SSE:

- `GET /api/collab/state` dispatches `{"action": "snapshot"}`.
- `POST /api/collab` reads the JSON request object and dispatches it.
- HTTP status mapping: success 200; `revision_conflict`, `lock_conflict`,
  `ownership_conflict`, `session_closed` -> 409; invalid requests and other
  collaboration errors -> 400. Error bodies include `ok: false`, error payload
  and, where applicable, the open `conflict`.
- `GET /api/collab/events` relays hub `collab` events. When the broker supports
  subscription (in-process `CollabBroker`), every collaboration event is
  forwarded with full event details; mutation-related events also trigger a
  live session refresh. A broker without subscription support (for example
  `FileCollabBroker`) gets a summary `collab` event after each HTTP request.

### Optimistic submission and conflict semantics

`submit(client_id, operations, expected_revision=None, policy="strict")`:

1. Requires an open session and joined client; validates `operations` as a
   `Batch` of existing typed edit operations.
2. Computes conservative resource effects (`operation_effects`) covering
   affected tracks, clips, frame spans and shared resources.
3. Checks locks held by *other* clients and rejects with `lock_conflict` when
   the operation's track/span intersects. The `operation_rejected` event is
   durable; the project is unchanged.
4. If `expected_revision == current revision`, preflights `edit.apply` on the
   current project, then commits the whole batch under one Store lock/write.
   No-op batches return `status: "noop"` without advancing revision; validation
   failures log rejection and leave the timeline untouched.
5. If `expected_revision` is ahead of current, creates an open conflict with
   reason `expected_revision_ahead`, logs rejection, and returns
   `revision_conflict`.
6. If `expected_revision` is stale (behind current), examines revision events
   between expected and current:
   - `history_unavailable`: at least one intermediate revision has no recorded
     event in the session log;
   - `resource_conflict`: the operation's resources overlap resources changed
     by an intermediate logged revision;
   - `rebase_failed`: the operation no longer applies to the current project;
   - `stale_revision`: history is complete, resources do not overlap and the
     operation still applies.
   - With `policy="strict"` or `"propose"`, an open conflict is created and
     `RevisionConflictError` (protocol code `revision_conflict`) is returned
     with its details and conflict.
   - With `policy="rebase"`, only the safe `stale_revision` case is applied
     automatically: it commits against the current revision with source
     `rebase`, records the original expected revision as `rebased_from`, and
     returns success. All conflict cases still require explicit resolution.
   - An external Store write racing the commit triggers resynchronization and
     the same stale analysis/retry path rather than silently overwriting.

Conflict records are durable (`conflict_created` / `conflict_resolved`) and
contain `id`, `kind` (`operations` or `merge`), `status`, owner `client_id` and
`user`, `reason`, expected/current/base revisions, original operations, affected
tracks/clips/resources, overlapping resources, conflicting event sequence
numbers, missing revisions and a projected result. Resolving uses
`resolve_conflict(conflict_id, client_id, action="apply"|"transform"|"discard",
operations=None, force=False)` or `reapply_conflict(...)`:

- `apply` replays the conflict's original operations against current state;
- `transform` applies replacement operations supplied by the resolver;
- `discard` marks the conflict discarded without touching the timeline.

Only the conflict owner may resolve unless `force=True`. Before committing,
the resolver's action is validated by the edit engine and checked against
locks using the conflict owner's identity, so protected ranges and other
clients' locks still apply. The replayed commit is attributed to the original
conflict owner (`source: "reapply"`), while the resolution record names the
actual resolver and whether it was apply or transform. A failed
validation/lock/Store check leaves the conflict open and the timeline
untouched. Resolution returns `status: "applied"` (or `"discarded"`), resulting
revision, operations and event sequence numbers.

`project_operations(operations, base_revision=None, client_id=None)` is a
read-only dry run. Without `base_revision` (or with the current revision) it
applies to the current project; otherwise it looks for the revision among the
current project and the Store's retained undo/redo snapshots. It reports
`applicable`, candidate changed tracks/clips/resources, and
`conflict_resources` against logged revisions between base and current.
Unknown base revisions raise an error; nothing is written.

### Locks and protected ranges

- Locks are advisory to collaboration clients, identified by `lock-N` (or a
  caller-supplied unique id), scoped by sequence and track, with an optional
  half-open `span`. Without a span the lock covers the entire track.
- A client's own lock does not block its own edits. Acquiring an identical
  span on a track it already locks is idempotent (`reused: true`); overlapping
  or conflicting spans held by the same client, or any overlapping lock held
  by another client, are rejected with `lock_conflict`.
- Lock spans must be valid `FrameRange`s and, when sequence duration is known,
  must not exceed it. Unknown tracks/sequences are rejected.
- Lock responses and snapshots include `protected_ids`: clip ids on that track
  whose span intersects the lock span and that are protected in the current
  project. Protected clip spans are computed from the live project, so they
  refresh after edits/replay.
- Leaving or closing the session releases the client's locks. `release_lock`
  supports explicit `lock_id` or `track` selection, ownership checks and
  `force`.
- Locks never weaken protected ranges: `edit.apply` independently rejects
  modifications intersecting protected clips/ranges, even for the lock owner
  and even through conflict reapply. Tests explicitly verify lock rejection,
  protected-region rejection, owner-only release/edit and lock metadata refresh.

### Undo/redo coordination

`undo(client_id, expected_revision=None, force=False)` and `redo(...)` operate
on the existing Store `Document.undo`/`Document.redo` stacks (bounded by the
Store's history limit, 32):

- `expected_revision` must match current revision or a `revision_conflict`
  rejection is recorded.
- Owner stacks are aligned with the document's undo/redo depths. The latest
  undo entry belongs to the client that committed it; another client requires
  `force=True`, otherwise `ownership_conflict` is recorded.
- Successful undo/redo updates revisions, project state and owner stacks; the
  response reports `status` (`undone`/`redone`), previous/new revision, owner,
  depths, changed tracks/clips and event sequence.
- Branch snapshots are preserved across collaboration commits and history
  steps (see limitations below).

### Branch and merge coordination

- `create_branch(client_id, name, expected_revision=None)` creates a Store
  branch (Store's standard branch naming validation) and logs
  `branch_created` with the base revision.
- `edit_branch(client_id, name, operations, expected_revision=None)` applies
  the batch atomically to the branch snapshot through the Store branch commit
  path, records changed resources and appends operations to the branch's log
  state.
- `merge_branch(client_id, name, mode="promote"|"reapply", expected_revision=None,
  remove=False)`:
  - `promote` publishes the branch snapshot onto the active timeline through
    `Store.promote`; it returns `promoted` (or `noop` when already identical
    and current), `changed`, `removed` and logs `operation_applied` with source
    `branch_promote`. When `remove=True` the branch is deleted and
    `branch_deleted` is emitted.
  - `reapply` flattens the operations recorded in the branch log and attempts
    to reapply them as one batch on the active timeline. It checks current
    locks, branch base/current resource overlap, missing revision history and
    projected applicability. If clean, it commits atomically with source
    `branch_merge` (optionally removing the branch). Otherwise it creates an
    open conflict of kind `merge` with the branch name and returns
    `revision_conflict`; explicit resolution uses the same conflict actions.
    Branches without logged operations cannot be reapply-merged; use `promote`.
- `delete_branch(client_id, name)` deletes from the Store and logs deletion.

### Deterministic snapshots, leave/rejoin

`snapshot()` returns `openscissors.collab.snapshot/1` containing format,
protocol, session id, event sequence, closed flag, current revision and project
digest/project, clients, presence, locks (with refreshed `protected_ids`),
conflicts, branches (merged from Store branches and logged branch state),
history owner stacks/depths and revision events. Keys are emitted in
deterministic sorted order and `snapshot_digest` is SHA-256 of canonical JSON of
the body without the digest. Replaying the same log through a fresh
`CollabSession` yields the same digest.

`events(after_seq=None, kinds=None, limit=None)` returns copies of retained
events (all events are kept by an in-process session; `FileCollabBroker`
replays the whole log per request). `join(..., after_seq=N)` can include events
after `N`; `rejoin(client_id, ..., after_seq=N)` emits a fresh
`client_rejoined`, includes presence and returns events after `N` (default 0)
plus a snapshot for resuming a client. Clients not in the current session can
rejoin using the same id; active client ids must leave or use a new id.

### External Store changes and atomicity

At every session operation, `_sync_external()` compares the Store's current
revision with the session's observed revision. If an external process changed
the project, it emits `external_change` with project diff resources, new
revision and current undo/redo depths before proceeding. Stale submit checks
then either treat that external change as history (if its revision event is
recorded) or report `history_unavailable`; no external change is overwritten.
If a Store commit reports a conflict (`ConflictError`), the session records
rejection or converts it to a collaboration conflict as appropriate.

A batch is preflighted with `edit.apply` and committed in one Store critical
section via the shared edit engine. Failed validation, lock checks, protected
range checks, resolution validation and no-op detection never write the active
timeline. `FileCollabBroker` serializes cross-thread/cross-process requests with
an exclusive file lock around log replay, dispatch and log append.

### Honest collaboration limits

- **Single host and local serialization only.** There is no CRDT, no merge of
  conflicting text/operation transformations, no distributed consensus, no
  network replication protocol and no offline peer sync. `FileCollabBroker` is
  for local processes on one machine sharing one file lock; it is not safe on
  network filesystems without reliable file locking.
- **No authentication, authorization or TLS.** API clients are identified by
  caller-supplied client ids. The optional live HTTP relay is loopback-only and
  has no login. Do not expose it beyond the local machine.
- **Locks are advisory.** They constrain operations submitted through the
  collaboration session. Direct Store edits, other tools, or a separate
  process not using the same broker are detected only as external changes; a
  lock cannot prevent an external process from writing the project file.
- **Conflict detection is conservative by resource.** Operations are treated as
  conflicting when their affected resource keys overlap, even if a human might
  consider both edits compatible. Automatic rebase is deliberately limited to
  complete history and disjoint resources, and still requires `edit.apply` to
  validate on current state. There is no automatic semantic transform.
- **History window.** `project_operations` can only resolve revisions retained
  in the Store's undo/redo history and recorded session revision events. If an
  intermediate revision has no session event (for example, the project was
  changed outside the session and history rolled past the retention limit),
  stale submission reports `history_unavailable` instead of guessing. The
  JSONL log is append-only and grows with session activity; there is no log
  compaction. Store undo/redo depth is capped at 32.
- **Branch preservation workaround.** The baseline Store `commit`/`undo`/`redo`
  writes a `Document` without carrying the `branches` map. Because this change
  may not edit `store.py`, collaboration commits and history steps preserve
  `Document.branches` using the Store's lock, private `_read`/`_write` and
  `edit.apply` in `collab.py`. Direct Store `commit`/`undo`/`redo` calls made
  outside collaboration still have the baseline behavior and can drop branch
  snapshots; use collaboration requests or Store branch APIs while integrating
  this module. This is a documented compatibility shim, not a new storage
  engine.
- **Presence is ephemeral.** Selection/transport/playhead updates are shared
  through the log and snapshots for active clients but do not drive the
  renderer or enforce transport synchronization. There is no audio/media
  streaming, cursor throttling or throughput benchmark guarantee.

---

## 3. Managed color (`color_management.py`)

### Contract and architecture

Managed color is **explicit-only**. The project format and compositor are not
modified. Instead:

1. A versioned `ColorTransformSpec` declares the source space, linear working
   space and SDR display transform.
2. `build_cube_text`/`generate_cube` evaluate the documented math on a 3D
   normalized RGB grid and emit deterministic legal `.cube` text.
3. `write_lut` writes the cube and a JSON sidecar under the project root in
   `<root>/.osc/color/luts/<spec-digest>.cube` by default.
4. `build_clip_operations` produces ordinary `Visual` operations whose
   `Picture.grade.lut` field references the relative cube path.
5. The existing `edit.apply` path applies those operations atomically, and the
   existing compositor/renderer applies `grade.lut` as a normal picture grade.

Metadata inspection and classified suggestions are always read-only.
`MediaInfo` color/transfer tags never trigger an automatic transform; callers
must explicitly build and submit clip assignments. `color_manifest`,
`inspect_color` and live manifest `managed_color` always report
`automatic_transform: false` and explicit-only policy.

### Models and presets

All models are frozen/forbid-extra `Record` types (JSON round-trippable):

- `ColorSpaceSpec(transfer, primaries, range)`:
  - transfer: `linear`, `srgb`, `rec709`, `gamma22`, `gamma24`, `slog3`,
    `logc3`, `pq`, `hlg`;
  - primaries: `srgb`, `rec709`, `rec2020`, `sgamut3cine`, `arriwide3`;
  - range: only `"full"` is accepted (validation error for limited/video range).
- `WorkingSpace(name)`: `linear-rec709` (primaries Rec.709) or
  `linear-rec2020` (primaries Rec.2020); transfer is `linear` and white point is
  D65.
- `ToneMap(operator, exposure_stops, knee, white_point)`:
  - operator: `clip`, `reinhard`, `filmic`, `hable`;
  - `exposure_stops` [-16, 16]; `knee` (0, 1); `white_point` (0, 100] (Hable
    normalization white; default 4.0).
- `DisplayTransform(primaries="rec709", transfer="srgb"|"rec709",
  tone_map=ToneMap(), reference_white_nits=203.0, hlg_peak_nits=1000.0,
  hlg_system_gamma=1.2)`: output is 8-bit SDR Rec.709.
- `ColorTransformSpec(version=1, name, source, working, display)`.
- `ClipAssignment(clip_id, track?, transform, lut_size?, overwrite_lut=False)`:
  `transform` may be a `ColorTransformSpec` or a preset name string; `lut_size`
  is 2..65 (default from the apply call, 17).

`preset_transform(name, **overrides)` provides these documented presets:

| Preset | Source | Working | Display |
| --- | --- | --- | --- |
| `srgb` | sRGB / Rec.709 | linear Rec.709 | sRGB, clip tone map |
| `rec709` | Rec.709 / Rec.709 | linear Rec.709 | Rec.709, clip tone map |
| `slog3` | S-Log3 / S-Gamut3.Cine | linear Rec.709 | sRGB, filmic tone map |
| `logc3` | ARRI LogC3 / ARRI Wide Gamut 3 | linear Rec.709 | sRGB, filmic tone map |
| `pq` | PQ / Rec.2020 | linear Rec.2020 | sRGB, Reinhard tone map |
| `hlg` | HLG / Rec.2020 | linear Rec.2020 | sRGB, Reinhard tone map |

### Documented transfer functions

`transfer_decode(values, transfer)` and `transfer_encode(linear, transfer)`
implement the following normalized code-value math in NumPy float64 (with
negative inputs clamped where needed for fractional powers; unsupported
transfer names raise `ValueError`). Input/output `values` are normalized 0..1.

- **linear**: identity.
- **sRGB**: decode `v/12.92` for `v <= 0.04045`, otherwise
  `((v + 0.055) / 1.055) ** 2.4`; encode `12.92*E` for
  `E <= 0.0031308`, otherwise `1.055 * E ** (1/2.4) - 0.055`.
- **Rec.709**: decode `v/4.5` for `v < 0.081`, otherwise
  `((v + 0.099) / 1.099) ** (1/0.45)`; encode `4.5*E` for `E < 0.018`,
  otherwise `1.099 * E ** 0.45 - 0.099`.
- **gamma22 / gamma24**: `E = v ** 2.2` / `v ** 2.4` and inverse powers.
- **Sony S-Log3**: with `code = v * 1023`,
  `E = 0.19 * 10 ** ((code - 420) / 261.5) - 0.01` for
  `code >= 171.2102946929`, else
  `E = (code - 95) * 0.01125 / (171.2102946929 - 95)`; encode uses
  `high = 420 + 261.5 * log10((E + 0.01) / 0.19)` and
  `low = E * (171.2102946929 - 95) / 0.01125 + 95`, selected at
  `E >= 0.01125`, then divided by 1023.
- **ARRI LogC3**: constants `offset=0.385537`, `scale=0.2471896`,
  `gain=5.555556`, `bias=0.052272`, low slope `5.367655`, low offset `0.092809`,
  break linear `0.010591`, break code `0.149657834105` (the low line at the
  break). Decode high
  `(10 ** ((v - 0.385537) / 0.2471896) - 0.052272) / 5.555556` and low
  `(v - 0.092809) / 5.367655`; encode high
  `0.2471896 * log10(5.555556 * E + 0.052272) + 0.385537` and low
  `5.367655 * E + 0.092809`, selected at `E >= 0.010591`.
- **PQ (SMPTE ST 2084)**: constants
  `m1 = 2610/16384`, `m2 = (2523/4096)*128`, `c1 = 3424/4096`,
  `c2 = (2413/4096)*32`, `c3 = (2392/4096)*32`. Decode:
  `encoded = v ** (1/m2)`,
  `E = ((max(encoded - c1, 0)) / max(c2 - c3*encoded, eps)) ** (1/m1)`.
  Encode: `powered = E ** m1`,
  `((c1 + c2*powered) / (1 + c3*powered)) ** m2`.
- **HLG (ARIB STD-B67)**: constants `a = 0.17883277`,
  `b = 1 - 4a`, `c = 0.5 - a*ln(4a)`. Decode `v*v/3` for `v <= 0.5`,
  otherwise `(exp((v - c)/a) + b)/12`; encode `sqrt(3E)` for `E <= 1/12`,
  otherwise `a*ln(max(12E - b, eps)) + c`.

### Pipeline order and tone mapping

`evaluate_transform(spec, code)` evaluates the exact float pipeline over the
final RGB axis; `_evaluate_pipeline` uses the same logic for LUT generation:

1. Normalize to 0..1 and decode source transfer to linear light.
2. HDR reference scaling:
   - PQ linear is multiplied by `10000 / reference_white_nits`;
   - HLG applies a per-pixel luma-dependent system gamma
     `gain = max(luma, 0) ** (hlg_system_gamma - 1)` where `luma` is the
     source-primaries weighted luma, then scales by
     `hlg_peak_nits / reference_white_nits`.
3. Clamp negatives to zero and convert linear source primaries to the working
   space primaries with D65 RGB-to-RGB matrices derived from documented CIE
   chromaticities and white point (sRGB shares Rec.709 primaries).
4. Apply exposure scaling `2 ** exposure_stops`, then per-channel tone mapping:
   - `clip`: clamp to [0, 1];
   - `reinhard`: `v / (1 + v)`;
   - `filmic`: for knee `k`, values above knee map to
     `k + (1 - k) * (1 - exp(-(v - k) / (1 - k)))`, values at/below knee are
     unchanged;
   - `hable`: constants `a=.15, b=.50, c=.10, d=.20, e=.02, f=.30`; raw curve
     `(v*(a*v + c*b) + d*e) / (v*(a*v + b) + d*f) - e/f`; clamp negative raw
     values, divide by `raw(white_point)` and clip to [0, 1].
5. Convert working primaries to Rec.709 display primaries.
6. Clip display RGB to [0, 1] and encode with display transfer (`srgb` or
   `rec709`).

Clipping diagnostics count grid points that leave the display gamut (below or
above tolerance), dark inputs decoded below linear zero, and (when tone map is
`clip`) highlights above SDR white. `spec_warnings` also reports nonstandard
transfer/primaries pairings, HDR input in a Rec.709 working space, clip tone
maps on log/HDR sources, and low HDR reference white settings. These warnings
are returned alongside `LIMITATIONS`; they do not block a valid transform.

### Cube generation, metadata and caching

- Supported `LUT_3D_SIZE` is 2..65. Grid axes are evenly spaced 0..1; values are
  ordered with red varying fastest, matching the `.cube` and Pillow
  `Color3DLUT` layout used by `composite.py`, and written to 6 decimal places.
- Cube format: `TITLE`, `# format: openscissors.color.cube/1`, `# engine:
  openscissors-color/1`, `# spec-digest: ...`, transfer/primaries comments,
  `LUT_3D_SIZE`, `DOMAIN_MIN 0 0 0`, `DOMAIN_MAX 1 1 1`, then `size**3` RGB
  triples. No non-finite or out-of-range values are emitted.
- `spec_digest(spec, size)` is SHA-256 over canonical JSON of engine id,
  version, normalized spec and LUT size. `default_lut_relative(spec, size)`
  returns `.osc/color/luts/<digest[:32]>.cube`.
- `write_lut(spec, root, size=17, relative=None, overwrite=False, title=None)`
  writes atomically with fsync. A relative path must end in `.cube`; absolute
  paths, backslashes, NUL, `..`, empty segments and symlink escapes outside the
  root are rejected by `resolve_under_root`. If the existing cube has identical
  bytes it is reused (`reused: true`); if different bytes exist, `overwrite=True`
  is required. The sidecar `<cube>.json` records format, engine, version, spec,
  spec digest, size, relative path, cube SHA-256, warnings, clipping report and
  limitations; it is rewritten if content differs.
- Written LUTs round-trip through `parse_cube_text`, which validates syntax,
  normalized domain, size, finite values and value range.
- `read_lut_metadata(root, relative)` reads a managed sidecar only if it has the
  expected format; corrupt/unrelated sidecars are ignored. `inspect_color` and
  `color_manifest` check sidecar engine, spec digest and (when requested) cube
  SHA-256/content. `verify_lut_artifact` checks cube syntax, optional exact
  deterministic match and sidecar integrity. `verify_managed_project` verifies
  every managed clip LUT, warns on unmanaged `grade.lut` values and reports
  path/sidecar/cube problems.

### Applying per-clip transforms

```python
from openscissors.color_management import (
    ClipAssignment, apply_clip_transforms, apply_store_transforms,
)

assignment = ClipAssignment(
    clip_id="one",
    track="V1",                 # optional; if given must match
    transform="slog3",           # or a ColorTransformSpec
    lut_size=33,                 # optional; 2..65
    overwrite_lut=False,
)

# In-memory Project (one atomic edit.apply batch):
updated_project, report = apply_clip_transforms(
    project, root=".", [assignment], sequence="main", lut_size=33
)

# Store commit with optimistic revision check (atomic; ConflictError on stale):
updated_project, report = apply_store_transforms(
    store, [assignment], expected=None, sequence="main", lut_size=33
)
```

- `build_clip_operations(project, root, assignments, *, sequence="main",
  lut_size=17)` validates assignments without mutating the project:
  - duplicate clip ids in one call are rejected;
  - unknown clip ids, ambiguous ids across tracks, wrong explicit track and
    unknown sequences are rejected;
  - if an existing `Picture.grade.lut` differs from the new relative LUT path,
    `overwrite_lut=True` is required;
  - LUT files are written/reused deterministically; identical specs/sizes share
    one artifact inside the call;
  - existing non-neutral picture grade settings produce a warning because the
    renderer applies the existing grade before the LUT;
  - returned `Visual` operations set `settings` with `grade.lut` updated while
    preserving other Picture fields. Applying the operations again with the
    same assignment is a no-op/idempotent and reports the existing LUT warning.
- `apply_clip_transforms` applies the whole operation list with one in-memory
  `edit.apply(project, *ops, root=root)` call. `apply_store_transforms` uses
  one Store commit (`expected=project.revision` unless supplied), so a stale
  revision raises `openscissors.store.ConflictError` and leaves the timeline
  untouched. Reports include format `openscissors.color.apply/1`, engine,
  clip/track, LUT path, spec digest/spec, size, artifact details, warnings,
  clipping summary and limitations. The report's `revision` reflects the
  committed result.
- `inspect_media_metadata(project)` returns deterministic asset-ordered
  metadata and `classify_media_info(MediaInfo|dict)` classification.
  Recognized color tags: `bt709 -> rec709`, `bt2020nc`/`bt2020c -> rec2020`.
  Recognized transfer tags: `bt709 -> rec709`, `iec61966-2-1 -> srgb`,
  `linear -> linear`, `gamma22 -> gamma22`, `gamma24 -> gamma24`,
  `smpte2084 -> pq`, `arib-std-b67 -> hlg`. Unrecognized tags are listed in
  `unsupported` with warnings; missing tags warn that nothing was inferred.
  When both tags are recognized it supplies a suggested `suggested_spec` and
  optional preset name, always with `automatic_transform: false`.
- `color_manifest(project, root, sequence=..., verify_files=False)` and
  `session_color_metadata(...)` expose the versioned
  `openscissors.color.manifest/1` document used by the live manifest's
  `managed_color` field. `inspect_color` returns diagnostics with format
  `openscissors.color.inspect/1`.

### Verification helpers

- `verify_transform_render(source_rgb, rendered_rgb, spec, tolerance=12.0)`
  compares an 8-bit rendered image to `round(evaluate_transform(spec,
  source/255) * 255)`. Because the renderer trilinearly interpolates the 3D LUT
  in 8-bit RGB, the default tolerance accounts for interpolation and
  quantization on steep log curves (use larger LUT sizes such as 33 or 65 and
  smaller tolerances when appropriate). It also checks that neutral source
  pixels remain neutral within tolerance and reports max/mean absolute error,
  sample count, warnings and limitations. `verify_managed_render` is an alias
  with a managed-render name.
- `analyze_transform(spec, size=17)` evaluates a full grid and returns clipping
  counts, warnings, digest and size without writing a file.
  `clipping_report(stats, spec)` builds explicit gamut/highlight/dark clipping
  warnings from grid statistics.

### Honest managed-color limitations

The module intentionally reports these limits in every report and manifest:

- Float64 math is used only while building the LUT. Rendering applies the 3D
  LUT in 8-bit RGB through the existing compositor `grade.lut` stage; there are
  no floating-point scene-linear intermediate frames.
- Only full-range 8-bit code values are accepted. Limited/video-range sources
  and >8-bit precision are not recovered automatically; `range != "full"` is
  rejected before writing a LUT.
- No ACES or OCIO engine is implemented. Log, PQ and HLG behavior is limited
  to the documented transfer functions and D65 primaries matrices above; no
  creative grading, chromatic adaptation beyond D65, spectral rendering or
  dynamic metadata is claimed.
- Primary conversion and tone mapping are per-channel/matrix approximations.
  Out-of-gamut values are clipped and reported; clipping counts and warnings
  describe the LUT grid, not a guarantee of graceful appearance for every
  source frame. Tone maps are not hue-preserving.
- Trilinear LUT interpolation has finite accuracy, especially around steep
  log/PQ curves near black and saturated colors. The default 17^3 size is a
  speed/accuracy tradeoff; 33^3 or 65^3 can be selected but increases generated
  file size and build time. Verification tolerance is explicit and caller
  adjustable.
- Cube generation assumes the project renderer's normalized `[0, 1]` cube
  domain and RGB 8-bit pipeline. Arbitrary cube comments/domains outside the
  documented subset are rejected by `parse_cube_text`.
- Metadata inspection is advisory only. It never silently transforms clips;
  applying managed color requires explicit assignments and an atomic edit.

---

## 4. Tests and verification

New owned test files are deterministic and synthetic; they do not commit
third-party code, models or media files. FFmpeg/FFprobe-generated tiny
`64x48` FFV1 clips and PIL-generated images live in pytest temporary
directories only. Tests skip real-renderer cases if FFmpeg tools are unavailable
on the host.

- `tests/test_live.py` (5 tests):
  - starts a `LiveServer` on an ephemeral port in a background thread;
  - verifies inline HTML/CSP, `/api/index`, `/api/manifest` against
    `plan(sequence, window)`, range rendering, MP4 stream metadata via
    `ffprobe`, preview cache hits/misses/reuse, Range/206/416/304/HEAD/
    If-Range handling, frame/thumbnail PNG sizes and ETags, cache stats;
  - verifies revision change hot reload via SSE `revision`, stale-preview
    invalidation (`render_required` with `stale: true`), pinned media key,
    progress/render SSE payloads, frame ETag/content change;
  - verifies host/loopback validation, Host-header rejection, path traversal,
    query allow-listing, body limits/content types/JSON validation, occupied
    port binding, clean shutdown and SSE drain, port reuse and restart guard;
  - verifies HTTP collaboration snapshot/join/submit/lock/reject/conflict/
    discard/close and SSE relay, including 409/400 mapping;
  - verifies default-window manifests and argparse registration helper.
- `tests/test_collab.py` (8 tests):
  - join/presence/selection/transport, locks, lifecycle, deterministic log
    replay and snapshot digest;
  - stale conflict creation, strict/propose behavior, explicit apply/transform/
    discard resolutions, automatic rebase policy, projection against current
    and retained revisions, invalid projection errors;
  - lock/protected-range interaction, lock conflict rejection, idempotent lock
    reuse and owner-only edits;
  - owner-coordinated undo/redo, stale revision and ownership rejection;
  - external Store edits logged, failed batch atomicity (including ghost clip
    and lock failures), leave/rejoin replay and replay parity with fresh
    sessions;
  - branch create/edit/reapply conflict resolution/promote/delete and disjoint
    branch auto-reapply with optional removal;
  - `FileCollabBroker` concurrent two-thread edits (one winner, one stale
    conflict), durable log replay, resolution reapply, invalid requests and
    closed-session errors;
  - direct `CollabSession` API error paths leave the timeline untouched.
- `tests/test_color_management.py` (20 tests, including parameterized transfer
  coverage):
  - monotonic/round-trip transfer functions and documented S-Log3/LogC3/PQ/HLG
    reference points;
  - neutral/identity behavior across all presets, spec validation, warnings,
    clipping diagnostics and PQ highlight roll-off;
  - deterministic LUT write/read/verify, cache reuse and corruption/symlink/
    traversal rejection;
  - MediaInfo classification and metadata read-only/no-auto-transform
    behavior, including unsupported tags;
  - real renderer/output tests with synthetic linear, S-Log3 and PQ HDR PNG
    fixtures: verify rendered pixel monotonicity, neutral preservation,
    highlight roll-off, output decoding via FFmpeg and absence of automatic
    transform from metadata alone;
  - assignment validation, wrong-track/duplicate errors, optimistic Store
    conflicts, idempotent reapply, overwrite requirement and managed project
    verification.

Run the focused checks from the repository root:

```bash
.venv/bin/ruff check \
  src/openscissors/live.py \
  src/openscissors/collab.py \
  src/openscissors/color_management.py \
  tests/test_live.py \
  tests/test_collab.py \
  tests/test_color_management.py

.venv/bin/python -m pytest -q \
  tests/test_live.py \
  tests/test_collab.py \
  tests/test_color_management.py

# Related baseline regression coverage:
.venv/bin/python -m pytest -q \
  tests/test_store.py tests/test_model.py tests/test_edit.py \
  tests/test_plan.py tests/test_media.py tests/test_protected_ranges.py \
  tests/test_branches.py tests/test_colors.py
```

The new tests assert exact plan equality, renderer-produced bytes/metadata,
durable log parity and explicit rejection paths; they do not rely on current
wall-clock time or external network access.

---

## 5. Deployment and integration checklist

1. Keep the live server opt-in and loopback-only; never expose it through a
   reverse proxy or network interface.
2. The CLI parser wires `live.add_commands(commands)` in `src/openscissors/cli.py`
   and dispatches `live.execute(store, args)` for `openscissors live`. Use
   `--collab-log` only in trusted local sessions.
3. Do not assume Store branch snapshots survive direct legacy Store
   `commit`/`undo`/`redo` calls outside collaboration; see the branch-preserving
   workaround and limitation above.
4. Treat managed color as an explicit editorial choice: inspect metadata with
   `inspect_media_metadata`/`color_manifest`, then apply a chosen
   `ClipAssignment` batch. Do not treat metadata tags as permission to rewrite
   grades.
5. Validate generated LUTs with `verify_lut_artifact`/`verify_managed_project`
   and rendered results with `verify_transform_render`; keep tolerances
   explicit and account for 8-bit full-range/LUT-size limits.
6. Remember that collaboration is a local serialized protocol: use collision
   handling, explicit conflict resolution and backup/version control for
   project files rather than expecting distributed CRDT convergence.
