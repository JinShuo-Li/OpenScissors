# graphics.opening_title

Create a centered, full-frame opening title card with optional kicker, title and
subtitle lines. The component generates one declarative `Card` asset, registers
it under a deterministic ID and places an animated clip on an owned `Graphics`
video track (suffixed `Graphics2`, `Graphics3`, ... when occupied). The clip uses
fade-in/fade-out opacity keys and a scale move between `scale_start` and
`scale_end`; when `fade_frames` is zero only the scale keys are emitted.

## Inputs and timing

Use the selected timeline range when one is supplied; otherwise the clip spans
`start_frame` to `start_frame + duration_frames`. Timelines shorter than two
frames fail. A non-zero fade requires at least `2 * fade_frames + 1` frames.
Long title lines wrap through the shared card helpers and shrink to fit inside
the panel; content that still overflows fails explicitly.

## Tokens and styling

Colors come from `graphics.title_color` (`title.color`, `brand.text`),
`graphics.subtitle_color` (`subtitle.color`, `brand.secondary`),
`graphics.accent_color` (`accent.color`, `brand.accent`) and
`graphics.card_fill` (`card.fill`, `brand.background`). An optional project font
file is read from `type.font_file` or `graphics.font_file`; missing or escaping
font paths fail validation and omitted fonts fall back to the bundled DejaVu
font. STUDIO.md tokens override built-in defaults and explicit instance token
overrides win over both.

## Fallback, ownership and repair

If title, subtitle and kicker are all empty, the build emits a fallback hint,
creates no assets or clips and records `fallback=true`. Apply creates and owns
the asset, clip and (when newly created) the overlay track. Reapply or update
removes the previous generated clip before replacing it, updates the existing
asset, preserves manually edited owned fields as overrides and reports them in
`overrides`; reset restores generated values. Delete removes the generated
clip, unreferenced asset and empty owned track while leaving manual edits and
other references intact. Detach keeps the editable timeline objects.
