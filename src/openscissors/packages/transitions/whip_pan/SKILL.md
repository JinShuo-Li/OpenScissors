# transitions.whip_pan

Create an editable whip-pan transition by pushing the outgoing picture out
while the incoming picture enters in the same direction, with directional
motion blur peaking mid-transition. The builder writes ordinary
`Transition(kind="push")` records through the shared cut planner, preserving
clip spans, timing and audio.

## Parameters and fallbacks

`frames` controls transition length; `direction` accepts `left-to-right`,
`right-to-left`, `top-to-bottom` or `bottom-to-top`; `motion_blur` ranges from
0 (sharp push) to 1 (strong directional smear); `feather` optionally softens
the moving seam; `ease` accepts `linear`, `smooth`, `in`, `out` or `in-out`;
and `blend` selects `display` or `linear`. With `allow_shorter=true` short
handles produce the longest feasible push and a fallback hint carrying the
suggested frame count; `allow_shorter=false` skips the cut and recommends the
exact `frames` value for `update`. Protected-range overlaps are skipped with
the range ID. If no adjacent cuts are selected, the component makes no changes
and explains how to target a cut.

## Ownership and inspection

Transition ownership works per incoming clip: manual edits become overrides
on reapply, reset regenerates the push, delete removes unmodified generated
transitions, and detach preserves them as ordinary records. Inspect midpoint
frames for blur direction and intensity, confirm adjacent cuts do not repeat
the same whip in conflicting directions, and check motion matches the intended
camera move.
