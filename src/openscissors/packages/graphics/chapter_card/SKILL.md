# graphics.chapter_card

Create a centered full-frame chapter card with an optional number, title and
subtitle. The build registers one declarative `Card` asset and places a clip on
an owned `Graphics` video track (suffixing `Graphics2`, `Graphics3`, ... when
the name is occupied). Opacity fades in and out when `fade_frames` is non-zero;
a scale move runs from `scale_start` to `scale_end` over the full clip.

## Timing and validation

A selected timeline range is used directly; otherwise the card spans
`start_frame` to `start_frame + duration_frames`. Spans shorter than two frames
fail, and non-zero fades require at least `2 * fade_frames + 1` frames. At least
one of `number`, `title` or `subtitle` must contain non-whitespace text.

## Tokens and styling

`graphics.title_color` (`title.color`, `brand.text`) styles the title,
`graphics.subtitle_color` (`subtitle.color`, `brand.secondary`) styles the
subtitle and `graphics.accent_color` (`accent.color`, `brand.accent`) styles the
chapter number and border. Panel fill resolves `graphics.chapter_fill`, then
`graphics.card_fill` (`card.fill`). Optional font files resolve from
`type.font_file` or `graphics.font_file`; bad paths fail validation and omitted
fonts use the built-in DejaVu fallback. Text wraps and shrinks to fit.

## Fallback, ownership and repair

All-empty text emits a fallback hint with no timeline operations and
`fallback=true`. Apply owns the generated asset, overlay clip and, when newly
created, the overlay track. Update and reapply reuse the recorded track, remove
the old generated clip, update the asset in place and preserve manual overrides
unless reset. Delete removes the generated clip, unreferenced asset and empty
owned track; detach keeps the editable card clip.
