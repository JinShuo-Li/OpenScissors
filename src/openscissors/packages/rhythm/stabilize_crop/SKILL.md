# rhythm.stabilize_crop

Reduce camera shake on one video clip by tracking a feature region trajectory
and applying inverse translation keys. The picture is translated so the
smoothed/smoothed-to-median trajectory stays steady at the frame center, while
the scale is raised enough to keep the image covering the canvas. The result is
ordinary `Picture` x/y/scale keys with `fit="cover"`, fully editable and
renderable through the existing compositor.

## Track inputs

Automatic tracking uses the local optical-flow tracker over `region` with
`sampling_step` and `weighting`; it requires a recorded media clip. For stills,
tests, annotations or externally tracked footage, pass clip-local points in
`inputs.track` (`{frame, x, y}` or `{frame, center: [x, y]}`) with normalized
source-frame positions. `smoothing_frames` averages nearby points with
distance weighting; `strength` scales the correction; `zoom` adds optional
extra crop-in beyond the computed border-covering scale.

## Fallbacks and repair

Lost tracking emits partial keys with a fallback hint and `lost_at` metadata.
Trajectories touching the frame edge impossible to stabilize within the
scale-64 limit fail explicitly; reduce strength, smooth more or crop. Existing
x/y/scale keys not owned by the instance conflict and must be removed first.
Manual edits to unowned picture fields survive reapply; edits to owned fields
are overrides; reset and delete restore generated or original picture values.
Inspect frames across the full range for residual jitter and border exposure.
