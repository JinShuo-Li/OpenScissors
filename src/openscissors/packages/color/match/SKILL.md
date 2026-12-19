# color.match

Use this component to bring a target camera or shot toward a selected reference
region. It measures a small number of evenly spaced frames from the reference
and each target clip, keeps independent exposure, neutral-balance and
saturation stages, and writes ordinary `picture.grade` fields on each target
clip.

## Selection and region

Pass clip or track IDs through roles (`selection.roles.reference` and
`selection.roles.target`), through `inputs.reference` / `inputs.targets`, or
select at least two video clips with the first as reference. A temporal window
may come from `selection.range`, `inputs.reference_range` and
`inputs.target_range`. Spatial regions are normalized `[x, y, width, height]`
boxes in `inputs.region`, `inputs.reference_region` or `inputs.target_region`.

## Stages and exclusions

Exposure is a stop correction from encoded-luma means; neutral balance is an
RGB gain ratio from normalized channel means; saturation matches mean chroma
deviation after applying the first two corrections. Each stage can be disabled,
blended with a strength between 0 and 2, or reset individually by field path.
Pixels at or beyond the shadow/highlight luma thresholds or with clipped
channels are excluded and counted in shot statistics. Other grade controls
(curves, LUT, temperature, contrast, lift) remain untouched. Sampling treats
decoded frames as full-range sRGB display-encoded 8-bit input before the clip
grade; metadata records this input transform, regions, frame picks and stats.

## Repair

If a hint reports heavy exclusions or clamping, move the region onto a neutral
mid-tone subject area or adjust thresholds/limits and update the instance.
Manual edits to `grade/exposure`, `grade/gain` or `grade/saturation` survive
updates and are listed as overrides; reset just the field or instance to
regenerate it. Detach keeps the grade fields and drops ownership.
