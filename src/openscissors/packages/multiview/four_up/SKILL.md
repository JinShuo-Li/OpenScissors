# multiview.four_up

Arrange exactly four distinct video clips in a 2x2 grid with a normalized
central `gap`, optional outer `margin`, shared cover `focus`, rounded corners
and optional canvas-space shadows. The remaining canvas after margin and gap is
divided into four equal panels: top-left, top-right, bottom-left and
bottom-right.

## Clip resolution and validation

The four panel clips resolve from roles or inputs named `top_left`/`tl`/`a`,
`top_right`/`tr`/`b`, `bottom_left`/`bl`/`c` and `bottom_right`/`br`/`d`; or
from `inputs.clips` as an ordered list of four references; or from exactly
four selected video clips in panel order. Each reference may name a clip,
track or asset that resolves to exactly one clip. Supplying fewer than four
slots, more or fewer than four selected clips, or duplicate references that
resolve to the same clip fails with a clear error. Four distinct clips sharing
an asset are allowed.

Each panel's source is cover-cropped around `focus` to match the panel's pixel
aspect and mapped onto the panel with a normalized four-corner quad, so images
remain undistorted at any resolution. `corner_radius` is a fraction of the
panel's shorter side. When `shadow=true`, `shadow_color`, `shadow_offset` and
`shadow_blur` configure each panel's drop shadow.

## Ownership and repair

The component emits four ordinary `picture` operations and owns only the
changed `crop`, `corners` and `corner_radius` fields per clip, plus
`drop_shadow` when shadows are enabled. Existing masks, keys, grade and other
picture settings are preserved. Manual edits are reported as overrides on
reapply; reset recomputes geometry; delete restores original picture fields;
detach leaves the ordinary clips and edits intact.
