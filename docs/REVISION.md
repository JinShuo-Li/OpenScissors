# Revision fixtures and cost baseline (R1)

This document covers the R1 workstream: a redistributable synthetic twin of the
Waterline edit, five named revisions built through the public edit engine, a
deterministic structural test suite and a reproducible cost benchmark.
Everything here is **synthetic fixture evidence**; the real Waterline film
remains external, recorded by source URL and SHA-256 only.

See [PREVIEW.md](PREVIEW.md) for the R2 incremental preview, cache-accounting and safe segment-reuse benchmark.

## Synthetic Waterline twin

`examples/revision_fixture.py` generates all media outside the project document
into a caller-chosen directory. No third-party media is downloaded or bundled,
and generated files are never committed.

| Element | Design |
| --- | --- |
| Aerial source | FFmpeg `testsrc2` moving texture, H.264 (`libx264`, `veryfast`, CRF 20, `yuv420p`), 640x360, 30 fps, 960 frames / 32 s. |
| Embedded label | Pillow-drawn plate composited over frames `[768, 840)` with 8-frame alpha fades at both ends, matching the repair window and fade. |
| Proxy | 320x180 H.264 (`libx264`, `veryfast`, CRF 26), 960 frames; used by the existing preview cache path. |
| Bilingual captions | Three pairs of English (`DejaVu Sans`) and Chinese (`Noto Sans CJK SC`) cues via libass, frames `[12,84)`, `[420,492)`, `[876,948)`. |
| Panel entrance | Three crop panels on `Left`, `Center`, `Right` at `[288,384)`, `[312,384)`, `[336,384)`, matching the 24-frame staggered entrances. |
| Stereo score | Deterministic numpy synthesis, 75 BPM, 10 bars, 48 kHz stereo 16-bit WAV, exactly 1,536,000 samples. |
| Title art | Two Pillow RGBA brush-like PNGs (320x96) plus opening/closing title cards and a shade card. |
| Corrected gain key | Score clip mix keys `(0, -1.5)`, `(768/30, -6.0)`, `(840/30, -6.0)`, `(864/30, -1.5)` dB with 12-frame fade-out. |
| Timeline markers | `bar-1` through `bar-10` every 96 frames, plus the 11 contiguous shots covering `[0,960)`. |
| Real film | URL and SHA-256 copied from `examples/waterline.py` into `REAL_FILM` with `included: false`; never downloaded. |

### Named revisions

All revisions are ordinary saved projects produced through `Store` / `edit.apply`.

| Revision | Operations | Content dependency | Saved revision / undo depth |
| --- | --- | --- | --- |
| `original` | none | none | revision 0, undo 0 |
| `repair` | 1 `Place` on `Repair` track | video `[768, 840)` | revision 1, undo 1 |
| `brush-title` | 1 `Register` + 2 `Replace` on `Brush` | video `[0, 96)`, `[864, 960)` | revision 1, undo 1 |
| `audio-only` | 1 `Mixdown` on the `Score` clip | audio whole timeline | revision 1, undo 1 |
| `noop` | empty commit | none | revision 0, undo 0; byte-identical to `original` |

The repair layer samples the nearby clean source window (`source_in = 840/30`)
with a feathered rectangle clip mask covering the label box, and is a normal
editable clip (`repair-patch`, frames `[768,840)`). The brush revision swaps
both title-art clips to `media/title-brush.png` while preserving each clip's
picture settings. Source assets keep content fingerprints from `probe()`;
`brush-title` adds only the fingerprinted `title-brush` asset.

## Public API

Import `examples/revision_fixture.py` (or run it as a CLI):

- Generation and inspection: `generate_media(directory, force=False)`,
  `media_manifest(directory)`, `media_paths(directory)`, `build_project(directory)`.
- Revisions: `revision_operations(directory, name)`, `apply_revision(project, name, root=None)`,
  `save_revisions(directory, force=False)`, `revision_path(directory, name)`,
  `load_revision(directory, name)`.
- Structure and verification helpers: `timeline_boundaries(project)`,
  `asset_identities(project)`, `dependency_windows(name)`,
  `boundary_mismatches(before, after)`,
  `source_identity_mismatches(before, after, allowed_added=())`,
  `unrelated_track_mismatches(before, after, changed)`,
  `override_mismatches(project)`, `manual_override_operations()`,
  `manual_override_pictures()`, `repair_clip()`, `audio_revision_mix()`,
  `frame_in_windows(frame, windows)`.
- Constants: `FIXTURE_ID`, `REVISION_NAMES`, `DEPENDENCY_WINDOWS`,
  `REVISION_CHANGED_TRACKS`, `REVISION_ADDED_ASSETS`, `REAL_FILM`.

`examples/benchmark_revision.py` exposes `benchmark(directory, samples=20)` and
its CLI. Structural tests live in `tests/test_revision_fixture.py` (7 tests,
3.09 s on the host below; FFmpeg/ffprobe required, otherwise skipped).

## Commands

```bash
python examples/revision_fixture.py demo/revision
python -m pytest -q tests/test_revision_fixture.py
python -m ruff check examples/revision_fixture.py examples/benchmark_revision.py tests/test_revision_fixture.py
python examples/benchmark_revision.py demo/revision --samples 20
```

`demo/` is git-ignored; generated media, caches, exports and reports are never
committed. The benchmark refuses to write into the repository root, replaces
its own `.osc/`, `exports/` and named revision/media files in the chosen
directory, writes `report.json` (sorted keys, fixed schema) and `report.txt`,
and prints the readable summary. Each `--samples` value must be at least 20.

## Measured synthetic benchmark

Run on 2026-12-20 from the shared checkout at base `6ace478` with this R1
worktree present and refreshed after R2 landed at `395c78f`:

```text
.venv/bin/python examples/benchmark_revision.py /tmp/osc-bench-r1 --samples 20
```

The tables below show the post-R2 refresh; the pre-R2 run produced the same
invariants and hit/miss/frame-work counts with host-timing variation (TTFF cold
21.75 ms, loop cold 649.22 ms, exports 4,706.03–5,206.99 ms).

- **Host:** Linux `6.18.58.1-microsoft-standard-WSL2` x86_64, Intel Core Ultra 9
  285H, 16 logical CPUs, 25,201,328,128 bytes RAM, Python 3.12.3.
- **Tools:** FFmpeg/ffprobe `6.1.1-3ubuntu5`.
- **Media:** source `aerial.mp4` 3,817,375 B (640x360 H.264 CRF 20, 960 frames,
  30 fps), proxy 476,662 B (320x180 H.264 CRF 26), `score.wav` 6,144,044 B
  (48 kHz stereo 16-bit, 1,536,000 samples), title PNGs 12,623 B and 11,419 B.
- **Run counts:** 20 warm samples per timing mode (p50/p95 by nearest-rank),
  1 cold sample per target; warm comparison executed with preview frame reuse
  enabled and disabled (`.osc/frames` cleared before every disabled sample) on
  the same checkout, machine, fixture and render path.
- **Label:** synthetic fixture results only. The real Waterline film was not
  downloaded or measured.

### Timings (milliseconds)

| Target | Cold | Warm reuse enabled p50 / p95 | Warm reuse disabled p50 / p95 |
| --- | ---: | ---: | ---: |
| Time to first correct frame (repair frame 768, preview) | 25.86 | 0.87 / 1.10 | 23.34 / 29.61 |
| Loop readiness (repair `[768,828)`, 60 frames / 2 s preview MP4) | 628.68 | 397.43 / 434.45 | 632.26 / 666.50 |

First correct frame was validated byte-identical to a fresh recomposite
reference for the repaired revision and different from the original revision
frame. The preview loop output was validated as 60 H.264 frames at 640x360 plus
AAC 48 kHz stereo; decoded loop PCM is 96,256 samples (96,000 nominal samples
rounded up to 94 AAC frames of 1,024 samples), aligning with the full export
window at offset 0 (correlation 0.99652).

### Frame work and cache statistics

| Target | Regions | Recomposited work per cold/disabled run | Warm enabled totals (20 samples) | Warm disabled totals (20 samples) |
| --- | --- | --- | --- | --- |
| First frame | 1 frame | 1 recomposited frame, 2 source reads, 1 miss | 20 hits, 20 reused frames, 0 recomposited, 0 source reads | 20 misses, 20 recomposited frames, 40 source reads |
| Preview loop | `[768,780)` 12 + `[780,828)` 48 frames | 60 recomposited frames, 120 source reads, 2 misses | 40 hits, 1,200 reused frames, 0 recomposited, 0 source reads | 40 misses, 1,200 recomposited frames, 2,400 source reads |

`decoded_source_frames` counts media source frames sampled by the compositor
for recomposited output frames; cached hits sample no source frames. Cache hit
and miss counts are the existing preview region statistics (60-frame step /
2-second regions).

### Final exports

Full 960-frame renders with `segmented=False` (baseline default in
`examples/waterline.py`), H.264 medium + AAC 48 kHz, one measured run each:

| Revision | Duration (ms) | Bytes | Decoded PCM |
| --- | ---: | ---: | ---: |
| `original` | 4,938.66 | 3,178,989 | 1,536,000 samples |
| `repair` | 5,059.40 | 3,181,329 | 1,536,000 samples |
| `brush-title` | 4,875.03 | 3,173,245 | 1,536,000 samples |
| `audio-only` | 5,481.16 | 3,178,933 | 1,536,000 samples |
| `noop` | 4,940.48 | 3,178,989 | 1,536,000 samples |

All five exports probe as 960 video frames, 640x360, 30 fps, 32.0 s, AAC 48 kHz
stereo. Decoded PCM after FFmpeg's default MP4 edit-list trim is exactly
1,536,000 samples; `repair`, `brush-title` and `noop` decode to the original PCM
byte-for-byte, and the `noop` export file is byte-identical to `original`.
`audio-only` decoded PCM differs with gain deltas matching the declared keys:
+1.502 dB measured vs +1.500 dB expected over 26-28 s, and -1.487 dB vs
-1.500 dB expected over 29-31 s (within 0.1 dB AAC tolerance).

### Resources and structured operations

- **Peak RSS:** 345,816 KiB (337.7 MiB) process peak, including the streamed
  five-project pre-encode comparison; 193,268 KiB peak in FFmpeg children.
- **Disk:** media 10,462,123 B; project documents 706,516 B; preview cache
  6,111,667 B; exports 16,007,055 B (five exports plus the 115,570 B loop);
  working total 33,287,361 B.
- **Structured agent-equivalent operations:** revision operations total 5
  (`repair`: `Place` 1; `brush-title`: `Register` 1 + `Replace` 2; `audio-only`:
  `Mixdown` 1), plus 2 manual `Visual` override operations. The benchmark also
  recorded 121 structured measurement requests (43 first-frame preview requests,
  41 loop renders, 5 full exports, 5 pre-encode frame streams, 6 PCM decodes,
  6 ffprobe inspections, 5 project loads, 5 change reports, 2 undo, 2 redo,
  1 no-op commit). These are structured API/MCP-equivalent request counts, not
  language-model turns.

### Invariants verified

- **Frames and samples:** all five revisions report 960 timeline frames and
  `sample_at(960) == 1,536,000`; all five revisions' boundaries match the
  original (repair adds only the `[768,840)` clip on the dedicated `Repair`
  track; no original clip span, marker or cue changes).
- **Pre-encode frames:** all 960 post-composite RGB frames were streamed for all
  five projects and compared against `original` (captions are burned later).
  Outside declared windows there were zero mismatches: `repair` changed 72
  frames inside `[768,840)`; `brush-title` changed 94 frames inside each of
  `[0,96)` and `[864,960)`; `audio-only` and `noop` changed zero frames.
- **Model preservation:** manual picture overrides on `brush-opening` and
  `last-light` survive every revision; unrelated tracks are unchanged; existing
  asset paths, fingerprints, proxies and stream identities are preserved
  (`brush-title` only adds `title-brush`); boundary mismatches are empty.
- **Undo/redo:** the store lifecycle passed 8 steps (commit overrides, repair,
  brush-title, no-op commit with unchanged history, undo brush-title, undo
  repair, redo repair, redo brush-title), ending at revision 7 with overrides
  and source content intact.
- **Decoded PCM and codec delay:** full exports decode to exactly 1,536,000
  samples (1,500 AAC frames, so no trailing padding); the 2-second preview loop
  accounts for the 1,024-sample AAC frame boundary; audio-only gain deltas match
  the declared keys.
- **Baseline change-cost reports:** `cost.change_report` reports no video change
  for `audio-only`/`noop` with audio unchanged for `noop`, and cache-segment
  spans `[720,840)` for `repair` and `[0,120)`/`[840,960)` for `brush-title`.
  Segment spans are wider than the declared content windows; pre-encode
  equality is checked against the declared content windows.

## Known limits and external gaps

- The real Waterline film, its fonts, instrument banks and local devices are
  external dependencies. Only its fingerprint is recorded; no real-media
  timings or aesthetic judgments are claimed here.
- The synthetic twin verifies structure, invariants and cost mechanics; it
  cannot establish editorial or visual quality.
- These measurements cover the baseline preview frame cache. The baseline
  full export path (`segmented=False`) does not reuse work across revisions;
  R2's incremental preview/delivery reuse and its 720p/2-second targets remain
  to be implemented and measured against this fixture.
- Captions resolve DejaVu Sans and Noto Sans CJK SC through fontconfig. A host
  without those fonts may substitute fonts and render different caption
  pixels; tests require FFmpeg/ffprobe and skip otherwise.
- Preview frames use the 320x180 proxy scaled to the 640x360 canvas, so proxy
  preview pixels differ from full-resolution pre-encode frames. First-frame
  correctness is validated against a fresh preview recomposite and the
  original revision frame; pre-encode equality is validated separately at full
  resolution.
- Codec delay handling relies on FFmpeg/libav's MP4 edit-list and AAC behavior
  (6.1.1 here). A different FFmpeg build may change priming/padding details;
  the benchmark asserts exact full-export sample counts and reports loop frame
  padding explicitly.
- Timing values vary with host load and scheduler; the JSON schema and key
  ordering are deterministic, while measured values are from one run. The JSON
  report deliberately records no absolute paths or timestamps.
- Agent tool-call counts are deterministic structured operation/request counts
  from the benchmark workflow, not recorded model-agent traces or separate
  stdio MCP invocations.
