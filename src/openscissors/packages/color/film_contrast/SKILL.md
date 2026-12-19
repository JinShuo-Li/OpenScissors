# color.film_contrast

Use this component to give selected video clips a filmic contrast response
without discarding an existing grade curve. It builds an S-curve from
`strength`, `toe_lift` and `shoulder_rolloff`, composes it piecewise over every
target clip's existing `picture.grade.curve`, and optionally scales
`picture.grade.saturation`. All other picture and grade fields stay untouched.

## Selection

- Select one or more video clips directly, select their track, or use
  `selection.roles.target` / `selection.roles.targets`.
- Alternatively pass `inputs.target` or `inputs.targets` as a clip, track or
  asset ID, or a list of IDs.
- `selection.range` narrows targets to clips overlapping the window.
- Targets are ordered deterministically by span start, track ID and clip ID.

## Parameters

- `strength` (0..1): S-curve contrast around mid-grey.
- `toe_lift` (0..0.2): raised black floor for soft matte shadows.
- `shoulder_rolloff` (0..0.2): lowered white endpoint for highlight rolloff.
- `saturation` (0..2): multiplier applied to the clip's original grade
  `saturation`; `1` leaves saturation unowned and unchanged. Results clamp to
  the Picture grade bounds.

Defaults produce a restrained filmic look. Presets provide `default`,
`strong`, `matte` (lifted matte look with lower saturation) and `rich` (contrast
with increased saturation).

## Curve composition

The filmic knots are `(0, toe_lift)`, `(0.25, low)`, `(0.5, 0.5)`,
`(0.75, high)` and `(1, 1 - shoulder_rolloff)` where `low` and `high` move
outward with `strength`. When a clip already has a `grade.curve`, the builder
solves the piecewise-linear composition `film(existing(x))`: it keeps all
existing breakpoints, adds the x positions where the existing curve crosses
each film knot, evaluates the film curve at each resulting point, and merges
duplicate rounded x values. Existing curves with non-increasing inputs are
rejected; tone-reversing (non-monotonic output) existing curves are preserved
and flagged in metadata/hints. Setting `strength`, `toe_lift` and
`shoulder_rolloff` to zero skips the curve entirely.

## Ownership and repair

Only changed fields are owned: `picture/grade/curve` and, when the multiplier
changes saturation, `picture/grade/saturation`. Existing owned curves are
treated as the original baseline on update/reapply so curves never compose
twice. Manual edits to owned fields survive reapply/update as overrides; use
`reset` on a field or the instance to regenerate it, or `delete` to restore
the original curve and saturation. Detach keeps generated values and drops
ownership. The metadata reports per-target point counts, composed flags,
monotonicity, existing point counts, saturation changes and strength settings.

Check `inspect compare`, `inspect scopes` and `inspect sheet`; if shadows crush
or skin highlights roll off, reduce `strength` / `shoulder_rolloff` or update
the instance. If a target already has an intentional non-monotonic curve, the
component preserves its reversals and adds a review hint.
