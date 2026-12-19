# multiview.data_overlay

Render timed data readouts as native declarative card assets and ordinary timed
clips on an owned overlay track (default `DataOverlay`, or a track named by the
`data` / `readout` / `overlay` / `graphics` / `titles` role). Each series entry
starts a readout at its absolute timeline frame and holds until the next entry;
the last entry holds to the end of the timeline, or for `hold_frames` frames
after its start when `hold_frames` is nonzero. Identical rendered text reuses
one card asset, while distinct readouts generate distinct assets and clips.

## Series formats and formatting

`inputs.series` is either a list or a frame-keyed map:

- A list of objects `{frame, value}` or `{frame, "text": "..."}` (or `at`
  instead of `frame`), in strictly increasing frame order.
- A frame-keyed map such as `{"0": 1.5, "24": "done"}` or
  `{"0": {"value": 1.5, "unit": "%"}, "24": {"text": "done"}}`; keys must be
  non-negative integer strings and are sorted numerically, rejecting duplicate
  normalized frames.
- A list of `[frame, value_or_text]` shorthand pairs in strictly increasing
  order.

Frames must be non-negative integers, numeric values finite numbers (booleans
rejected), and each entry must contain exactly one of `value` or `text`.
Optional per-entry `label`, `prefix`, `suffix`, `unit`, `decimals` (0-6) and
`template` override the component parameters. Numeric values format with the
configured decimals; `template` supports `{label}`, `{value}`, `{unit}`,
`{prefix}` and `{suffix}` and rejects unknown fields. An empty rendered string
fails explicitly. If the series is missing or empty the component returns a
fallback proposal with no operations, a fallback hint and `fallback=true`
metadata.

## Card design and tokens

`box`, `font_size`, `text_color`, `fill`, `border`, `border_width`, `radius`,
`padding`, `weight`, `align` and `leading` configure the native `Card` and
wrapped `CardText` lines. Colors accept studio tokens through aliases
(`brand.primary`, `color.text`, `brand.background`, `color.background`,
`brand.secondary`) and an optional `type.font_file` token supplies an existing
project-relative font file for card text. Invalid card geometry, colors or
templates fail during validation.

## Ownership and repair

Generated assets are registered (or updated on reapply), clips are placed on an
owned overlay track, and every field of generated `Asset`, `Clip` and created
`Track` records is owned. Reapply removes previous generated clips before
placing replacements and drops unreferenced stale card assets. Manual edits to
an owned field are reported as overrides; reset recomputes it. Delete or
detach removes created clips and the created track, and deletes created card
assets only when unchanged and unreferenced, preserving manually modified or
still-referenced objects.
