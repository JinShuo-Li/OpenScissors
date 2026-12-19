# color.halation

Use this component to add red-orange film halation bloom around highlights on
selected video clips. It owns the three optical halation fields on each
target's `Picture`: `halation` (strength), `halation_threshold` (highlight
luma threshold) and `halation_radius` (glow radius). The renderer applies a
deterministic highlight mask, gaussian blur and warm screen blend; no media is
generated and all other picture and grade fields are preserved.

## Selection

- Select one or more video clips directly, select their track, or use
  `selection.roles.target` / `selection.roles.targets`.
- Alternatively pass `inputs.target` or `inputs.targets` as a clip, track or
  asset ID, or a list of IDs.
- `selection.range` narrows targets to clips overlapping the window.
- Targets are ordered by span start, track ID and clip ID.

## Parameters

- `amount` (greater than 0, at most 1): red-orange bloom strength.
- `threshold` (0..1): encoded luma threshold above which highlights emit
  halation.
- `radius` (greater than 0, at most 0.25): glow radius as a fraction of the
  canvas's shorter side.

Presets provide `default`, `subtle` (tight low bloom), `strong` (lower
threshold, higher strength) and `broad` (wide radius). Update the instance to
tune strength, threshold and radius independently.

## Ownership, conflicts and repair

All three picture fields are owned per target. Because default threshold
(`0.75`) and radius (`0.012`) are meaningful starting values, the builder
rejects an unowned clip that already has any non-zero halation setting or
non-default threshold/radius instead of silently replacing it; remove the
conflicting fields or detach the owning instance first. Parameter ranges are
validated against the Picture bounds. Manual edits to an owned field survive
reapply/update as overrides, `reset` restores generated values for the chosen
field or instance, detach keeps values without ownership, and `delete`
restores the original halation, threshold and radius.

Review `inspect compare`, `inspect scopes` and `inspect peek` on bright
practicals, windows and skin speculars. Lower `threshold` or raise `amount`
when only tiny speculars glow; reduce `radius` if highlights smear too widely.
Metadata reports target count, clip IDs, amount, threshold, radius and
per-target entries.
