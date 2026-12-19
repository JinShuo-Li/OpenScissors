# rhythm.still_push_pull

Give a still, solid, card or video clip a controlled push in, pull out or
focus drift. The builder writes three pairs of linear/eased `Picture` keys
(x, y and scale) at the first and final clip frames over a cover-fit picture,
so the movement is resolution independent and renders through the ordinary
compositor. The focus point is the normalized source-frame point that should
sit at canvas center; x/y anchors are derived from it and the scale.

## Framing and validation

Focus points must lie strictly inside the frame. `ensure_fill=true` raises the
start or end scale to the minimum needed to keep the image covering the canvas
at the chosen focus. A clip shorter than two frames, an unchanged transform
(with no motion) or an existing x/y/scale key set not owned by the component
fails explicitly. Easing accepts `linear`, `smooth`, `in`, `out` or `in-out`.

## Ownership and repair

The component owns `fit`, `scale`, `x`, `y` and `keys` on the selected clip's
picture; other picture settings and non-transform keys are preserved. Manual
edits to owned fields are reported as overrides on reapply, reset recomputes
the keys, detach keeps the animation and delete restores the original picture
transform. Inspect the first, middle and final frames before rendering.
