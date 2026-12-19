# transitions.directional_wipe

Create an editable directional wipe on selected video cuts. The incoming shot
is revealed from one of four directions (`left-to-right`, `right-to-left`,
`top-to-bottom`, `bottom-to-top`) using a feathered edge whose width is a
fraction of the canvas's shorter side. The component writes ordinary
`Transition(kind="wipe")` records through the shared cut planner and preserves
all clip timing and audio.

## Parameters and fallbacks

Set `frames`, `direction`, `feather` (0 to 0.5), `ease` (`linear`, `smooth`,
`in`, `out`, `in-out`) and `blend` (`display` or `linear`). Handles are checked
before any edit: with `allow_shorter=true` a shorter feasible wipe is applied
and reported in fallback hints with its suggested frame count; with
`allow_shorter=false` the cut is skipped and the hint suggests the exact
`frames` value for `update`. Cuts overlapping protected ranges are skipped with
the protected range ID. If no adjacent cuts match, the component makes no
changes and returns a fallback hint.

## Ownership and inspection

Transition fields are owned per incoming clip. Reapply retains manual edits as
overrides, reset regenerates the wipe, delete removes generated transitions
when unmodified, and detach keeps them as ordinary records. Inspect start,
midpoint and end frames for direction continuity and check that optical flow
or action does not fight the wipe direction; reduce `feather` for crisper
editorial wipes or increase it for softer organic reveals.
