# transitions.foreground_occlusion

Hide cuts behind an editable foreground element sweeping across the frame
instead of blending the two pictures. For each selected source video cut, the
component places an ordinary video clip on an owned overlay track (default
`Occlusion`, or a track selected through the `occluder`/`overlay`/`occlusion`
role). The overlay starts fully offscreen, sweeps to a centered plateau that
covers the cut frames, then sweeps offscreen again. Picture x keys implement
the motion, so the foreground can later be retimed, restyled, replaced or
deleted like any other clip. No source handles on the cut are required.

## Foreground source

Supply `inputs.foreground` (or `inputs.foreground_asset`) with an asset ID that
has a video stream, including media, image, card or solid assets. When omitted,
the component registers a deterministic embedded full-frame opaque card panel
in `params.color` and owns that generated asset. Passing `null` for the input on
an update explicitly returns to the generated panel. Provided media must be at
least as long as the occlusion window. Every generated clip references
external or embedded media without baking or duplicating files.

## Sweep timing, fallbacks and geometry

`lead_frames` takes the foreground from offscreen to the centered covering
position, `hold_frames` is centered on the cut so both sides of the seam are
hidden, and `tail_frames` carries it offscreen. `ease` shapes both sweep
segments. The clip window and keys are clamped to the current timeline bounds;
lead or tail truncation still covers the cut frames and reports explicit
fallback hints with suggested frame counts. Cuts whose windows overlap a
protected range, another generated sweep or existing clips on a target overlay
track are skipped with hints naming the conflict. If no adjacent source cuts
match the selection, the component makes no edits and returns a fallback hint.

## Ownership and repair

For generated foregrounds the component owns the embedded card asset, the
overlay track when it creates it, and every field of its generated clips.
Manual edits to generated clip fields are retained as overrides on reapply and
reset; detach keeps the overlay track, clips and asset as ordinary project
objects; delete removes unmodified generated objects and preserves manual
edits and reference guards. Unsafe asset collisions, missing video streams,
unknown foreground IDs and media shorter than the sweep fail explicitly.
Inspect start, midpoint, hold and exit frames plus audio to verify the
foreground truly masks the cut and feels motivated by the action.
