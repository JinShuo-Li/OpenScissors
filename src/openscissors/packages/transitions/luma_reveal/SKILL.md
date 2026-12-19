# transitions.luma_reveal

Apply an editable luma-pattern transition centered on selected video cuts. The
component delegates handle checking, protected-range guards, selection
handling and ownership to the shared cut planner, writing ordinary
`Transition(kind="luma")` records onto incoming clips. No clip spans, timing
or audio changes are introduced.

## Parameters and fallbacks

Choose `frames`, an easing curve (`linear`, `smooth`, `in`, `out`, `in-out`)
and `blend` (`display` or `linear`). When handles are shorter than requested,
`allow_shorter=true` applies the longest feasible transition and emits a
fallback hint with the suggested frame count; `allow_shorter=false` skips the
cut and recommends a concrete `frames` value for `update`. Cuts whose window
intersects a protected range are skipped and reported with the range ID. With
no adjacent cuts in the selection, the component makes no edits and explains
how to select a cut or narrow the range.

## Ownership and repair

Transition fields are owned per incoming clip. Reapply preserves manual edits
as overrides; reset regenerates the luma transition; delete removes generated
owned transitions when unmodified; detach retains them as ordinary records.
Inspect both sides and the midpoint of each transition for pattern readability
and continuity, and check that graphics or captions remain legible through the
reveal.
