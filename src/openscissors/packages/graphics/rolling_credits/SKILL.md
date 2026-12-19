# graphics.rolling_credits

Build transparent multi-line credits on one declarative `Card` asset and roll
the card vertically from below the frame to above it using two `Picture` y
keys (plus optional opacity fade keys). Lines come from `params.lines`; empty
strings create intentional spacing between credit groups. Text wraps through
the shared card helpers and shrinks automatically when needed to fit inside the
card while preserving legibility; overflow past the minimum legible size fails
and asks for multiple instances.

## Timing and motion

A selected timeline range wins; otherwise the clip spans `start_frame` to
`start_frame + duration_frames`. Spans shorter than two frames fail. `start_y`
must be greater than `end_y` (defaults `1.5` to `-0.5` completely clear the frame
below and above for a full-canvas card), and non-zero `fade_frames` requires at
least `2 * fade + 1` frames. The y keys interpolate with `ease` (linear by
default), while opacity fades in at the start and out at the end when enabled.

## Tokens and styling

Credit text color resolves `graphics.credits_color`, then
`graphics.subtitle_color` (`subtitle.color`). The card fill defaults to fully
transparent (`graphics.credits_fill`) and can fall back to `graphics.card_fill`
(`card.fill`) for a panel background. Optional font files resolve from
`type.font_file` or `graphics.font_file`; missing or escaping paths fail and
omitted fonts use the DejaVu fallback. `font_size`, `leading`, `weight` and
`align` control the text block.

## Fallback, ownership and repair

Empty or whitespace-only lines emit a fallback hint with no timeline operations
and `fallback=true`; more than 200 lines or lines over 500 characters fail.
Apply registers the card, places the clip on an owned `Graphics` track (or a
suffixed `Graphics2`, `Graphics3`, ... when occupied) and owns the generated
fields. Update/reapply reuse the recorded track, remove the old clip before
placing the replacement and update the asset in place, preserving manual edits
as overrides unless reset. Delete removes the generated clip, unreferenced
asset and empty owned track; detach keeps the editable credits clip.
