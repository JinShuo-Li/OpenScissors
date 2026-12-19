# color.backlit_face

Use this component on one selected video clip to lift a dark subject/face in a
backlit scene. It measures or accepts subject and background encoded luma,
computes a target lift and writes ordinary editable `picture.grade.exposure`,
`picture.grade.gamma` and, when safe, a local `picture.mask` with
`action: "grade"`. The mask is an ellipse fitted to the normalized subject box
(with crop mapping when needed) so the correction is localized without
retiming or generating media.

## Selection and inputs

- Select exactly one video clip directly, via `selection.roles.subject`,
  `selection.roles.face`, `selection.roles.target`, `selection.roles.clip`, or
  `inputs.clip`.
- `selection.range` restricts sampled frames to the overlap window; selected
  clips outside the window are rejected.
- When no `inputs.analysis` is supplied, the builder samples up to
  `sample_frames` evenly spaced decoded source frames (before picture grade),
  computes mean sRGB display-encoded luma inside the subject box and outside
  the box plus `background_margin`, and records frame picks and input
  transform. For media assets it decodes the referenced file; native
  solids/cards/images rasterize directly.
- For deterministic synthetic examples or offline measurements, pass
  `inputs.analysis` with `subject_luma` and `background_luma` in 0..1 and
  optionally `subject_region` normalized `[x, y, width, height]`. Unknown keys,
  missing values, non-finite/out-of-range luma and invalid regions are
  rejected. `inputs.subject_region` (or alias `inputs.region`) overrides the
  analysis/parameter box. A stored provided analysis is reused by reapply and
  update unless `inputs.analysis` is explicitly replaced or set to `null`.
- Region precedence is explicit input region, stored explicit region,
  analysis `subject_region`, then `params.subject_box`.

## Parameters

- `subject_box` normalized `[x, y, width, height]` inside the frame; default
  `[0.35, 0.2, 0.3, 0.4]`.
- `target_gap_fraction` (greater than 0, at most 1): fraction of the
  background-minus-subject luma gap to close; the desired subject luma is
  `subject + gap * target_gap_fraction`, clamped at 0.98.
- `correction_strength` (greater than 0, at most 2): multiplier on
  `log2(desired / subject)` stops.
- `gamma_weight` (0..1): share of stops routed to midtone gamma; the remainder
  routes to exposure stops. `1` leaves exposure unowned; `0` leaves gamma
  unowned.
- `max_exposure_stops` (greater than 0, at most 8): upper clamp for total
  correction stops.
- `min_backlight` (0..1): minimum background-minus-subject luma gap required
  to act; default `0.12`.
- `feather` (0..1): generated mask feather.
- `background_margin` (0..0.5): margin excluded around the subject box when
  sampling background luma.
- `sample_frames` (1..31): number of evenly spaced sampled frames.

Presets provide `default`, `gentle`, `strong`, `gamma-only` and
`exposure-only` variants.

## Correction, mask policy and fallbacks

Total correction stops are `log2(desired / subject) * correction_strength`
clamped to `max_exposure_stops`; `gamma_steps = stops * gamma_weight`,
`exposure_steps = stops - gamma_steps`, `gamma_factor = 2 ** gamma_steps`,
new exposure is `base exposure + exposure_steps` clamped to Picture bounds,
and new gamma is `base gamma * gamma_factor` per channel clamped to 0.05..8.
Baselines come from the original owned fields when reapply/update is running
so corrections never compound.

Mask policy preserves existing mask rules and existing grade semantics:

- A clean clip (no mask and neutral grade/no exposure-only keys) gets a new
  ellipse `Mask(action="grade")` centered on the subject box; only exposure
  and gamma picture fields change.
- When this instance already owns the mask and the clip still has that exact
  mask, reapply updates the generated mask geometry and grade fields.
- If the clip has an unowned clip/blur mask, the mask is preserved unchanged
  and the correction is applied globally (`method: "global_existing_mask"`,
  fallback hint).
- If the clip has no mask but an existing non-neutral global grade or
  exposure/saturation keys, the correction is applied globally instead of
  adding a mask that would localize the pre-existing grade
  (`method: "global_existing_grade"`, fallback hint). The same global fallback
  applies when the subject box lies outside the visible crop or when a
  previously owned mask was manually removed.
- A manually overridden owned grade mask is preserved and the correction is
  applied through it (`method: "existing_grade_mask"` with a fallback hint).
- A pre-existing unowned grade-action mask is not overwritten: the build
  skips with `method: "none"`, reason `existing_grade_mask_conflict`, a
  fallback hint and unchanged project.

If the clip is not backlit (`gap` below `min_backlight`), the subject region
is black/clipped, correction would not change fields (clamped), or media
cannot be decoded, the proposal emits no operations, leaves the timeline
untouched, reports stats/reason/method/measurement, adds a fallback hint, and
for media decode failures attaches a `raw-frame-statistics` analysis task.
Nested sequences and invalid parameters/regions/analysis are explicit errors.

## Ownership and repair

Only changed grade fields (`picture/grade/exposure`, `picture/grade/gamma`)
and a newly generated mask (`picture/mask`) are owned; other picture fields,
keys, existing masks and other grade stages remain untouched. Manual edits to
owned fields survive reapply/update as overrides; `reset` a path or instance
to regenerate, detach to keep values and drop ownership, or `delete` to
restore original exposure, gamma and mask. Metadata records subject and
background luma, gap, desired luma, ratio, correction breakdown, region,
method, measurement, mask creation, fallback reasons, stored input analysis
and target details. Inspect with `inspect compare`, `inspect scopes`,
`inspect sheet` and `inspect peek`, then tune strength, gamma weight or
feather if the face looks uneven.
