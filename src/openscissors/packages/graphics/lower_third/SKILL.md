# graphics.lower_third

Create a rounded lower-left panel showing a name and optional role. The build
creates one declarative `Card` asset and an animated clip on an owned `Graphics`
video track (or a suffixed `Graphics2`, `Graphics3`, ... when occupied). The
slide-in translates the full canvas card horizontally from the left while the
opacity channel fades in at the start and out at the end.

## Timing and placement

A selected timeline range wins. Otherwise an explicit `start_frame` anchors the
clip at `start_frame` for up to `duration_frames`; without either, the component
anchors to the earliest selected video clip and clamps the duration to that
clip's span, falling back to timeline frame zero when no clip exists. Spans
shorter than two frames fail. `fade_frames` must fit within `2 * fade + 1`
frames when non-zero, and `slide_frames` must be shorter than the span when
non-zero.

## Tokens and styling

Name and role colors come from `graphics.title_color` (`title.color`,
`brand.text`) and `graphics.subtitle_color` (`subtitle.color`,
`brand.secondary`); border accent and panel fill come from
`graphics.accent_color` and `graphics.card_fill` (`card.fill`,
`brand.background`). Font files resolve through `type.font_file` or
`graphics.font_file`; missing or out-of-project paths fail and omitted fonts
fall back to DejaVu. Card text wraps and shrinks to fit the panel.

## Fallback, ownership and repair

Empty name and role emit a fallback hint and skip all edits with
`fallback=true`. Reapply and update reuse the recorded overlay track, remove old
generated clips before placing replacements, update the existing asset,
preserve manual edits as overrides and report them. Reset regenerates owned
values. Delete cleans up the generated clip, unreferenced asset and empty owned
track; detach leaves the panel editable in the timeline.
