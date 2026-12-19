# multiview.side_by_side

Frame two video clips in half-canvas panels separated by a normalized `gap` and
optional outer `margin`. Either `layout="left-right"` (default) or
`layout="top-bottom"` splits the remaining canvas evenly; panel boxes must stay
inside normalized bounds with positive size.

## Clip resolution and framing

Clip A and clip B resolve from roles `left`/`right` (aliases `a`/`b`), from
`inputs.a` / `inputs.b` (aliases `left`/`right`), or from exactly two selected
video clips. Each reference may name a clip, track or asset that resolves to
exactly one clip; both slots must resolve to distinct clips. Supplying only one
slot reference fails explicitly, as do duplicate references.

Each clip is cover-cropped around its normalized `focus_a` / `focus_b` so the
cropped source pixel aspect matches its panel's pixel aspect; the crop is
mapped exactly onto the panel by a four-corner normalized quad. `corner_radius`
rounds each panel's corners as a fraction of its shorter side. With
`shadow=true`, a canvas-space drop shadow is attached using `shadow_color`,
`shadow_offset` and `shadow_blur`.

## Ownership and repair

The component emits an ordinary `picture` operation per clip and owns only the
changed `crop`, `corners` and `corner_radius` fields, plus `drop_shadow` when
`shadow` is enabled. Masks, keys, grade, opacity and all other picture settings
are preserved. Manual edits are reported as overrides on reapply; reset
recomputes geometry; delete restores the original crop, corners, radius and
shadow. Detach keeps the framed clips as ordinary editable records.
