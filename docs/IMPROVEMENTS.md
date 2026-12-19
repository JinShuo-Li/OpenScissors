# Field Notes & Improvement Opportunities

Concrete friction points and high-leverage improvements observed while assembling, inspecting, and rendering multi-track 1080p edits (mixed-FPS live-action footage, 4-up multicam zooms, speed ramps, optical-flow tracking, color-grade wipes, and Remotion overlays) with OpenScissors.

These items complement the higher-level catalog and workflow roadmap in [M4.md](M4.md).

---

## 1. Timeline & Compositing Primitives

### Native Still Image, Shape, and Rich-Card Layers
- **Current behavior**: [`probe`](../src/openscissors/media.py) requires a finite playable stream duration, so single-frame PNG/WebP assets (such as `inspect scopes` or `inspect sheet` outputs and graphic cards) cannot be placed directly on the timeline without pre-looping them into video via FFmpeg. Likewise, modern lower thirds or rounded frosted-glass cards require spinning up the Node/Remotion/Chromium toolchain via [`motion.py`](../src/openscissors/motion.py) because `libass` captions are limited to basic subtitle styling.
- **Improvement**: Add lightweight native layer/asset types (`image`, `solid`, `card`/`shape`) rasterized directly via Pillow (already a core dependency) with cached RGBA buffers. Callers could place PNG artifacts or clean lower-third pills without external browser dependencies or intermediate `.mkv` wraps.

### Modern PiP Polish (`corner_radius`, `drop_shadow`, Layer Blur)
- **Current behavior**: [`Picture`](../src/openscissors/effects.py) supports crop, perspective corners, elliptical/rectangular feathered masks, and chroma keying, while [`composite.layer`](../src/openscissors/composite.py) performs `blur` only inside a [`Mask`](../src/openscissors/effects.py). Creating rounded-corner PiP cards or subtle depth separation currently requires baking pre-masked ProRes 4444 overlays externally.
- **Improvement**: Add optional `corner_radius`, `drop_shadow`, and full-layer Gaussian blur properties on `Picture` so polished picture-in-picture layouts stay purely declarative inside `.osc.json`.

### Eased & Feathered Transitions
- **Current behavior**: In [`video.compose`](../src/openscissors/video.py) and [`composite.transition`](../src/openscissors/composite.py), transitions (`dissolve`, `wipe`, `push`, `luma`, `dip`) advance linearly (`(j + 1) / (length + 1)`), and `wipe`/`push` use hard pixel boundaries.
- **Improvement**: Allow an optional `ease` field (reusing [`animation.Ease`](../src/openscissors/animation.py)) and optional edge `feather` on [`Transition`](../src/openscissors/effects.py) so `push` and `wipe` cuts accelerate/decelerate naturally on musical beats.

### Cross-Track Transitions
- **Current behavior**: [`Project.check_sources`](../src/openscissors/model.py) enforces that a `Transition` sits on a clip with an immediately adjacent predecessor on the **same track** (`prev.span.end == clip.span.start`). When transitioning out of a multi-track layout (e.g., a 4-track `V1`–`V4` multicam grid zooming `V4` to full screen before pushing into the next scene on `V1`), the entire subsequent main sequence must be shifted onto `V4` (or duplicated) just to satisfy same-track adjacency.
- **Improvement**: Support composited/topmost transition boundaries across tracks (or an explicit sequence-level cut transition) when an upper layer finishes covering the frame.

---

## 2. Built-in Media Analysis & Tracking

### Beat / Onset & Shot-Boundary Detection
- **Current behavior**: [`multicam.sync`](../src/openscissors/multicam.py) aligns cameras by audio envelope or timecode, and [`tracking.track_region`](../src/openscissors/tracking.py) tracks sparse optical flow. Cutting strictly to musical downbeats or locating clean shot boundaries inside longer rushes still requires external FFmpeg/Python pre-analysis scripts.
- **Improvement**: Expose local `analyze` / `query` primitives for **audio onset/beat grid detection** (emitting `beat` markers) and **scene/shot boundary detection** (emitting `event` markers), bridging directly into the observation pipeline planned in [M4.md](M4.md).

### Optical-Flow Tracking Robustness
- **Current behavior**: [`track_region`](../src/openscissors/tracking.py) runs sparse Lucas–Kanade translation on features inside the initial normalized box. If the box slightly overlaps background texture during a camera pan, background points can pull the center off-target; scale changes are not modeled, and occlusion stops at `lost_at` for manual resumption.
- **Improvement**: Add optional foreground-weighted feature sampling (e.g., center-weighted median or color-histogram backprojection), optional scale estimation, and a `--resume-at` or multi-anchor workflow helper that chains segments cleanly.

---

## 3. Rendering Performance, Ergonomics & Cache Lifecycle

### Hybrid Per-Segment Rendering
- **Current behavior**: [`native.eligible`](../src/openscissors/native.py) keeps simple cut/aligned-inset sequences inside one `libavfilter` graph, but any color grade, keyframe, transition, speed ramp, or caption anywhere on the window falls back to full-timeline frame-by-frame Python/PyAV/OpenCV rendering piped as `rawvideo` ([`video.frames`](../src/openscissors/video.py)). On 30s 1080p30 timelines, full software renders took ~44–69s in local runs, including unmodified straight-cut segments.
- **Improvement**: Partition the plan into contiguous native-eligible segments vs. software-composited spans, rendering each with the fastest path and concatenating stream-copied/re-encoded chunks (or running software compositing across worker processes per 2-second region).

### Progress Reporting & Non-Blocking Feedback
- **Current behavior**: CLI `render` blocks silently until completion, and MCP [`jobs`](../src/openscissors/server.py) exposes only `queued`, `running`, `done`, `failed`, or `cancelled` without frame progress.
- **Improvement**: Emit structured progress updates (rendered frames / total frames, phase) on `jobs` and optional stderr/JSON-lines progress for long CLI exports.

### Cache & Media Garbage Collection (`openscissors gc`)
- **Current behavior**: Preview caches (`.osc/frames/*.zip`), nested intermediates (`.osc/nested/*.mkv`), proxies (`.osc/proxies/*.mkv`), and historical content-addressed Remotion bakes (`motion-media/`) accumulate across revisions with no automated or CLI eviction.
- **Improvement**: Add an `openscissors gc` command (with `--dry-run`) that prunes unreferenced `.osc/` cache artifacts and optionally prunes `motion-media/` files not referenced by `current` or retained `undo`/`redo` snapshots.

### Iterative CLI Ergonomics & Diagnostics
- **`--overwrite` flag**: [`media.render`](../src/openscissors/media.py) and [`inspection.inspect`](../src/openscissors/inspection.py) fail with `FileExistsError` if the target file exists. Keeping safe-no-clobber as the default while adding an explicit `--overwrite` flag speeds up iterative color/timing passes.
- **Actionable handle errors**: When [`Project.check_sources`](../src/openscissors/model.py) raises `Insufficient transition handles on <clip>`, including the exact shortfall in frames/seconds (available handle vs. required handle) lets both scripts and agents correct `source_in` or transition length in one step without trial and error.
- **Headless Remotion library check**: [`motion.py`](../src/openscissors/motion.py) relies on `chrome-headless-shell`; on minimal Linux/WSL2 environments missing `libnspr4.so` / `libnss3.so`, surfacing a clear preflight hint (including `LD_LIBRARY_PATH` or conda `nspr`/`nss` guidance) saves debugging opaque signal-127 browser launch failures.
