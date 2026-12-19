# transitions.dip_to_color

Place an editable dip-through-color transition on each selected video cut. The
transition is centered on the cut and blends the outgoing picture through an
opaque color to the incoming picture without moving, retiming or silencing
either clip. The component creates ordinary `Transition(kind="dip")` records
on incoming clips through the shared cut planner, using real source handles.

## Parameters and fallbacks

`frames` is the requested total transition length, `color` an opaque CSS/hex
color, `ease` one of `linear`, `smooth`, `in`, `out` or `in-out`, and `blend`
either `linear` or `display`. With `allow_shorter=true`, cuts that lack
handles receive the longest feasible shorter dip and a fallback hint with the
suggested frame count. With `allow_shorter=false`, such cuts are skipped with a
hint suggesting the exact `frames` value for `update`. Cuts overlapping
protected ranges are skipped with details naming the protected range. If no
adjacent cuts match the selection, the component returns a fallback hint and
makes no edits.

## Ownership and inspection

Each incoming clip's `transition` field is owned by the instance. Manual
changes to that transition are retained as overrides on reapply; reset
regenerates the dip; delete or reset to original clears the transition while
preserving other edits; detach keeps the generated transitions as ordinary
editable records. Inspect the midpoint frame and both sides of each cut, and
check continuity of tone and action before rendering.
