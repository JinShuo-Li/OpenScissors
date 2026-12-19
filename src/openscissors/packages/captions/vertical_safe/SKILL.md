# captions.vertical_safe

Use this component to move existing caption styles inside a safe area computed
from sequence dimensions and orientation. It updates each target style's
vertical `margin` and horizontal `margin_x`, optionally scales its font `size`,
and leaves cue timing, text, emphasis, source links and every unowned style
field untouched. It does not create or delete styles.

## Safe-area computation

The orientation is `portrait` when height exceeds width, `landscape` when width
exceeds height, and `square` when equal. Horizontal side margin is
`round(width * side_fraction)` and is written to `margin_x`. Vertical margin is
`round(height * effective_vertical_fraction)` and is written to `margin`, where
`effective_vertical_fraction` is `vertical_fraction` for landscape/square and
`vertical_fraction + vertical_boost` (capped at 0.45) for portrait sequences.
Defaults are `side_fraction=0.06`, `vertical_fraction=0.08` and
`vertical_boost=0.04`; the validator rejects `vertical_fraction +
vertical_boost` above 0.45. Metadata records `orientation`, `width`, `height`,
the fractions, `margin`, `margin_x`, `safe_width = width - 2*margin_x` and
`safe_height = height - 2*margin`.

`scale` defaults to 1.0. When it differs from 1.0, every target style's size is
multiplied once by `scale` (rounded to the nearest integer, minimum 1).
Reapply and update derive the scaled size from the original pre-instance size
recorded by ownership, so repeated applies never compound scaling.

## Styles, ownership and repair

`style_names` selects specific caption styles; empty updates every style on the
sequence. Unknown or duplicate style names raise validation errors; an existing
unowned style with no match is preserved unchanged. The instance owns only the
`margin`, `margin_x` and (when scaling) `size` fields of targeted styles.
Previously owned fields of styles that are no longer targeted are restored to
their original values on update.

Detach keeps the new margins and scaled sizes. Delete restores every modified
style field to its original value while preserving unowned fields and all
cues. Manual edits to owned fields are reported as overrides and preserved on
update/reapply; reset an individual style field path (for example
`sequences/main/styles/Default/margin`) or the whole instance to regenerate
it. If a sequence has no caption styles, no operations are proposed and a
fallback hint asks you to create a style first. Inspect applied results with
`inspect captions --scope bounds` or `inspect sheet`.
