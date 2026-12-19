# graphics.tracked_label

Attach an animated label card to one video clip. The component resolves a
target video clip through the `subject`/`clip`/`target` role or `inputs.clip`
(or the single selected video clip) and places the generated label overlay on
its own owned `Graphics` video track. Each tracked subject center is offset by
`offset_x` and `offset_y` and emitted as clip-local `Picture` x/y keys.

## Tracking inputs

Manual points come from `inputs.track`, a non-empty list of clip-local objects
`{frame, x, y}` or `{frame, center: [x, y]}` with normalized source-frame
centers, validated by the shared parser (duplicate frames, out-of-range frames,
unknown fields and non-finite values fail). Automatic tracking requires a
recorded media clip and uses `region`, `sampling_step` and `weighting`
(`uniform`, `center`, `histogram`); native cards and solids fail with a clear
message unless manual points are supplied. `smoothing_frames` applies the shared
distance-weighted smoothing to the trajectory. Update and reapply reuse stored
raw track points when the target clip is unchanged instead of retracking.

## Fallback and loss

If both `label` and `sublabel` are empty, the build emits a fallback hint with no
edits. If tracking produces no points, it also emits a fallback hint with
`point_count=0`. When automatic tracking reports `lost_at`, the label clip is
trimmed to the tracked range (never shorter than the last key), partial keys
are emitted, `fallback=true` and `lost_at` are recorded, and a fallback hint
explains how to supply resume points or trim the target clip. A tracked range
shorter than two frames falls back instead of creating a one-frame card.

## Tokens, ownership and repair

Label and sublabel colors resolve `graphics.title_color` and
`graphics.subtitle_color`; panel fill uses `graphics.label_fill`, then
`graphics.card_fill`; the border uses `graphics.accent_color`. Font files come
from `type.font_file` or `graphics.font_file`; missing files fail and omitted
fonts fall back to DejaVu. Apply owns the generated card asset, overlay clip and
newly created overlay track. Reapply/update reuse the track, remove the previous
clip before placing the replacement, update the asset, preserve manual field
edits as overrides and regenerate them on reset. Delete removes the owned clip,
unreferenced asset and empty owned track; detach keeps the label editable.
