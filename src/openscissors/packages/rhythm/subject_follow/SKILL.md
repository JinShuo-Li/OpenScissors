# rhythm.subject_follow

Keep a moving subject framed at a chosen canvas anchor. The component tracks a
normalized region with the repository's local optical-flow tracker (or reads
precomputed clip-local points from `inputs.track`) and emits ordinary `Picture`
x/y keys plus a cover-fit scale.

## Tracking inputs

Select exactly one video clip, or use a `subject`/`clip`/`target` role or
`inputs.clip`. Automatic tracking requires a recorded media clip and uses
`region`, `sampling_step` and `weighting` (`uniform`, `center`, `histogram`).
Precomputed or manual points are a list of clip-local objects
`{frame, x, y}` or `{frame, center: [x, y]}` with normalized source-frame
subject centers; this also supports image sequences, stills, tests and
resumed tracks. `smoothing_frames` applies distance-weighted smoothing.

## Framing, fallback and repair

The emitted picture uses `fit="cover"`, a constant minimum scale and linear
x/y keys placing the subject center at `anchor_x`/`anchor_y`. With
`fill_frame=true`, the scale is raised to the minimum required to keep the
image covering the canvas after reframing; impossible edge anchors or scales
above 64 fail explicitly. When optical-flow tracking is lost, partial keys
are emitted with a fallback hint and `lost_at` metadata. Existing x/y/scale
keys not owned by this instance conflict and must be removed first. Reapply
preserves unowned picture fields, reports manual edits to owned fields as
overrides, and delete restores the original picture transform.
