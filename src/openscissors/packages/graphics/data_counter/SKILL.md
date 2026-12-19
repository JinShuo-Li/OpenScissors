# graphics.data_counter

Animate a numeric progression as `steps` sequential step cards. The component
interpolates from `start_value` to `end_value`, applies the chosen `ease` across
step indices (a single step shows the final value), formats each value with
`decimals`, thousands `grouping`, `prefix` and `suffix`, and renders an optional
`label` line below the number. Each step gets its own deterministic `Card`
asset (`<instance>-card-N`) and clip (`<instance>-step-N`) placed back-to-back
on an owned `Graphics` video track, with clip durations split evenly across the
selected span (earlier steps absorb remainder frames).

## Timing and validation

A selected timeline range wins; otherwise the sequence spans `start_frame` to
`start_frame + duration_frames`. The span must contain at least two frames and
at least `steps` frames, otherwise the build fails clearly. `steps` must be
between 1 and 100, `decimals` between 0 and 6, and numeric endpoints must be
finite. Formatted texts are always non-empty because every step displays its
number.

## Tokens and styling

The main number and border resolve `graphics.counter_color`, then
`graphics.accent_color` (`accent.color`); the label uses
`graphics.subtitle_color` (`subtitle.color`, `brand.secondary`) and panel fill
uses `graphics.card_fill` (`card.fill`, `brand.background`). Optional fonts come
from `type.font_file` or `graphics.font_file`; missing paths fail and omitted
fonts fall back to DejaVu. Card text wraps and shrinks to fit each panel.

## Ownership and repair

Apply registers all step assets and places all step clips on a newly owned
overlay track or reused empty track; track names suffix automatically when
`Graphics` is occupied. Update and reapply remove old generated clips before
placing new ones, update existing assets, drop assets for removed steps, and
preserve manually edited owned fields as overrides unless reset. Delete removes
generated clips, now-unreferenced assets and the empty owned track; detach keeps
the editable sequence of cards.
