# Incremental preview, cache accounting and safe segment reuse

R2 extends the segment planner, preview cache and cost reporting so one edit
does not re-render unchanged work. The implementation lives in
[`src/openscissors/preview.py`](../src/openscissors/preview.py), with changes to
[`cost.py`](../src/openscissors/cost.py), [`segmented.py`](../src/openscissors/segmented.py),
[`cache.py`](../src/openscissors/cache.py), the CLI and the MCP server.

## Dependency classes and keys

`preview.py` classifies dependencies into six primary kinds:
`source_reads`, `rasterized_layers`, `compositions`, `subtitles`, `mix_buses`
and `encoded_segments`. Every region snapshot records the factors `content`,
`render_settings`, `fonts`, `time_mappings` and `engine_version`
(`openscissors-preview/2`), plus per-kind content keys. The helpers are
`region_dependencies`, `video_dependencies`, `audio_dependencies`,
`subtitle_dependencies`, `sequence_dependencies`, `project_digest` and
`compare_dependencies`. `compare_dependencies(before, after, ...)` reports
changed kinds and factors and an explanatory list of why each key changed.

Cache lookups return a stable `reason` (`missing`, `corrupt_metadata`,
`format_mismatch`, `key_mismatch`, `engine_version_changed`, `missing_media`,
`digest_mismatch`, `content_changed`, ...) with a human-readable message. The
frame cache (`.osc/frames`, format `openscissors.frame-cache/1`) stores metadata
next to the rendered region; finished encoded segments live in `.osc/segments`
(`openscissors.segment-cache/1`) and delivery audio mixes in `.osc/mixes`.
`cache.inventory` and `gc` include these directories, protect active jobs and
undo history, and never remove in-use entries.

### Content-based source identity

Cache identity hashes source bytes rather than trusting file size and mtime
alone, using a per-session memo keyed by resolved path, device, inode, size,
mtime and ctime so unchanged files are not rehashed for every region. This
closes the same-size/same-mtime replacement hole (`cp -p`, `touch -r`):

- LUT source items include `sha256`; both the preview region key and
  `video.region_spec` use a `("lut", resolved_path, content_digest)` key instead
  of mtime, and the compositor's parsed-LUT LRU cache is content-keyed too, so
  changed LUT bytes render new colors even when size/mtime are restored.
- Rasterized image buffers/signatures and custom card fonts use content digests
  (the shared `layers.content_digest` helper), so changed image or font bytes
  invalidate native buffers and frame keys in both preview and non-preview
  paths.
- Video media source items record the selected file's `sha256`. Both the
  preview region key and `video.region_spec` (used directly by
  `video.frames(preview=True)` and live previews) include the selected source's
  content digest for originals and proxies alike, so a same-size/same-mtime
  replacement misses the old region key everywhere instead of reusing stale
  frames.
- Audio media source items record `sha256`, making audio dependency digests,
  audio mix cache keys (`mixes`) and encoded segment keys content-addressed.
  Font entries, subtitle fonts and composition factors carry the same digests.
- Frame metadata written by `FrameCache.write_meta` includes an optional
  `sources` list of `{path, sha256}` entries. `lookup` verifies those files and
  reports `content_changed` or `missing_media` instead of reusing a stale
  region; this remains a second check for legacy entries and lookups whose
  source set predates content keys. Metadata without `sources` remains readable
  (`legacy_hit`).
- `FrameCache.seek_frame(..., preview=...)` uses the same `preview` flag for
  dependency identity and cold population. With `preview=True` it may reuse
  `video.frames`' region zip when digests match; with `preview=False` (or a
  content-keyed digest) it renders fresh frames under the requested preview
  mode and writes the region zip atomically under the computed digest.

Old frame, segment and mix entries whose keys were computed from the previous
schemas remain on disk until pruned/GCed; they simply miss under the new keys.
The frame metadata format string and `ENGINE_VERSION` are unchanged.

## Range preview and change-cost query

The existing commands now explain reuse at every level:

```bash
# Changed spans, cache misses and reuse decisions between two variants
openscissors cost original branch:brush-title --range 0 96
# Preview only the changed range
openscissors preview out.mp4 --range 768 840 --overwrite
```

Over MCP, use the same engine through the existing six tools:

- `query(kind="cost", options={"before": "rev:1", "after": "current",
  "window": [0, 96], "sequence": "main"})` returns the change report.
- `render(output="out.mp4", window={"start": 768, "end": 840},
  preview=true)` renders a range preview. `render(..., segment_cache=true)`
  enables safe segment reuse for final sequence renders.

`cost.change_report` keeps all prior fields and adds `scenario`, per-region
`cache_reason`/`explanation`, classified `dependencies` and `reuse` decisions,
the segment `reuse_plan` and top-level human-readable `explanation` lines. A
title change reports the score mix as reusable; a gain edit reports picture as
reusable; a no-op revision reports both.

`FrameCache.seek_frame(project, sequence, frame)` returns one RGB frame from an
aligned two-second region, filling the region on a cold miss and reporting a
`cache_hit`/`cold_render` explanation with elapsed milliseconds.

## Segment reuse safety

Reusable segments come from the content-addressed `SegmentCache`
(`lookup`/`store`/`invalidate`/`entries`/`inventory`/`prune`). Before a finished
segment may be reused, `segment_safety` checks, with structured failure reasons:

- `span` fits the render window;
- `codec` is supported (`ffv1` intra or `libx264`/`h264` closed-GOP);
- `keyframes` align with the segment boundaries and GOP settings;
- `timebase` matches the sequence and output settings;
- `audio_continuity` is preserved across the segment boundary (continuous audio
  clock, no clipped tails or mismatched sample mapping);
- `effect_boundaries` do not cut through a transition, speed ramp or other
  temporal effect;
- `captions` are burned consistently within the segment.

`segment_key(project, sequence, span, root, ...)` hashes the dependency keys,
render settings, fonts, time mappings and engine version. `reuse_plan(before,
after, ...)` reports per-segment `reuse`/`encode` decisions with reasons,
reused/rendered frame counts, `full_render_required` and a summary explanation.
A transition crossing an internal split boundary conservatively falls back to
a full render with the failing `effect_boundaries` reasons; it is never
silently split.

`render_with_reuse(..., preview=True)` is the range-preview path;
`render_delivery_reuse(...)` exports final video using closed-GOP MPEG-TS
segments, reusing safe encoded segments and reusing the encoded AAC mix when
the audio dependency digest is unchanged. It still writes one continuous audio
stream and final MP4 with original timing; `allow_fallback` and the fallback
reasons are reported when a full render is required. `segmented.render_segmented`
accepts `segment_cache=True`; CLI `render`/`preview` expose `--segment-cache`
and MCP `render` accepts `segment_cache=true`. The default remains off, so
existing renderer defaults are unchanged.

## Cancellation, staleness and obsolete requests

`PreviewService(root, renderer=None)` is a thread-safe controller:

- `submit(project, sequence, window, output, ...)` snapshots the project,
  deduplicates identical keys, cancels superseded queued/running requests when
  `cancel_previous=True`, stages output under a temporary name and publishes
  atomically only when the request is still current.
- `status`/`wait` expose queued, running, done, cancelled and failed states.
- `cancel(request_id)` cancels a single request; `cancel_obsolete()` cancels
  all non-current requests; `current()` returns only the latest published
  revision; an older revision is never reported as current or published over
  the new one. Reuse of a completed request (copying to another output or
  reusing the same output) records a new completed request, advances the
  generation, supersedes active work, emits `reused`/`done` events and points
  `current()` at the latest request, output and revision.
- `requests()` and `events()` give an audit trail (`submitted`, `started`,
  `cancel_requested`, `cancelled`, `published`, `reused`, `failed`).

## Measured evidence (synthetic fixture)

Run on 2026-12-20 on the Linux WSL2 host described in [REVISION.md](REVISION.md)
(16 logical CPUs, Python 3.12.3, FFmpeg 6.1.1-3ubuntu5):

```bash
python examples/benchmark_incremental.py /tmp/osc-bench-incr
```

All numbers are from the synthetic `waterline-synthetic-twin/1` fixture with a
generated 1280×720 H.264 proxy, 20 warm samples and 3 full-rebuild samples. No
real-media or hardware-transcode claim is made.

| Target | Measured | Result |
| --- | --- | --- |
| Warm 720p proxy seek p95 < 250 ms | p50 2.69 ms, p95 3.12 ms, max 5.02 ms (cold 60-frame region warm-up 577.23 ms reported separately; 20/20 frames verified) | met |
| Changed 2 s loop ready p95 < 2 s | p50 612.10 ms, p95 665.60 ms, max 706.87 ms; 2 aligned region misses per unique revision across 20 revisions; all 60-frame previews validated | met |
| Warm title revision ≥ 3× faster than full rebuild | warm p50 1530.01 ms / p95 1550.06 ms vs full rebuild p50 4773.74 ms / p95 4894.27 ms; speedup p50 3.12×, p95 3.16× | met |
| Safe delivery reuse | 13 segments, 11 reused, 2 encoded (192 changed frames per warm export); cached audio mix reused; baseline 960 frames encoded once to populate cache | measured |
| Test suites | `tests/test_cost.py`, `test_segmented.py`, `test_cache.py`, `test_incremental_preview.py`, `test_segment_reuse.py`: 30 passed in 18.88 s | passing |

Reproduction command for the targeted tests:

```bash
python -m pytest -q tests/test_cost.py tests/test_segmented.py \
  tests/test_cache.py tests/test_incremental_preview.py \
  tests/test_segment_reuse.py
```

## Honest limitations

- Measurements are synthetic; real-footage decode cost, proxy quality and
  multi-layer compositing are not represented.
- Proxy seek timing measures warm frame-cache extraction. Cold region fill is
  reported as `warm_up` and excluded from the p95 target.
- Delivery speedup compares warm reuse against a measured full rebuild of the
  same revisions. A revision whose changed segments span most of the timeline
  will show little or no gain, and a full render is chosen when boundaries are
  unsafe.
- Transitions spanning internal segment boundaries conservatively trigger a
  full render; the safety check and reason are reported rather than forcing a
  split.
- Final export container/codec output is H.264/AAC; segment reuse is not claimed
  for other codecs or for external NLE interchange.
- Content identity hashes each referenced source once per session (memoized by
  resolved path, device, inode, size, mtime and ctime). The benchmark rows above
  were re-measured after the content-key change on 2026-12-20 and still meet
  all targets; warm paths remain stat-and-memo lookups after the first hash.
  First access in a fresh process pays a SHA-256 pass proportional to source
  bytes, which is reported as cold warm-up for proxy seek and is amortized
  across repeated reads.
