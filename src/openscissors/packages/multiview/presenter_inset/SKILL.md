# multiview.presenter_inset

Place a presenter as a rounded inset over the main picture. The component works
in two modes: by default it reframes an existing presenter video clip (from the
`presenter`, `inset`, `clip` or `target` role, `inputs.presenter` /
`inputs.clip`, or the single selected clip); if `inputs.asset` is provided (or
`inputs.presenter` names a registered asset with no matching clip) it creates a
synchronized overlay clip on an owned `PresenterInset` track spanning the
selection range or full timeline, with optional `inputs.source_in` /
`inputs.source_in_frames`.

The inset geometry is a normalized `box = [x, y, width, height]` on the canvas.
The source is cover-cropped around normalized `focus` to match the box's pixel
aspect and mapped exactly to the box with a four-corner quad, so there is no
bending or stretching at any canvas size. `corner_radius` is a fraction of the
inset's shorter side; `shadow`, `shadow_color`, `shadow_offset` and
`shadow_blur` configure the canvas-space drop shadow. When `border_width` is
nonzero a transparent native `card` asset with a matching rounded border is
registered and placed above the presenter on an owned `InsetBorder` track
(`border_track` / `inset_border` roles override the track). Set
`border_width=0` to omit the border clip.

## Validation and fallbacks

`box` must lie inside normalized bounds with positive width and height,
`focus` inside `[0, 1]`, `shadow_offset` inside normalized canvas bounds, and
colors must be valid CSS colors. Overlay mode requires a non-empty timeline
span and rejects media source offsets at or past the asset duration. Studio
tokens `brand.background`, `caption.primary_color` and `type.font_file` are not
consumed by this component; border and shadow colors come from parameters.

## Ownership and repair

Transform mode emits an ordinary `picture` operation and owns only the changed
`crop`, `corners`, `x`, `y`, `scale`, `corner_radius` and `drop_shadow` fields
of the presenter clip, preserving masks, keys and all other picture settings.
Overlay mode owns the generated track only when it creates it plus every field
of the generated inset clip and border card clip. The border card asset is
owned when generated. Manual edits to generated clips or pictures are reported
as overrides on reapply; reapply removes and recreates generated clips without
touching the source clip. Delete restores original picture fields and removes
created clips, tracks and unreferenced card assets; detach keeps the ordinary
timeline records.
