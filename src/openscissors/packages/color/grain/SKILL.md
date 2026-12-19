# color.grain

Use this component to add reproducible monochrome film grain to selected video
clips. It writes ordinary `picture.grain` amplitude and `picture.grain_seed`
fields; the native optical renderer derives per-frame noise deterministically
from the stored seed and frame index. Other picture fields and grade remain
untouched.

## Selection

- Select one or more video clips directly, select their track, or use
  `selection.roles.target` / `selection.roles.targets`.
- Alternatively pass `inputs.target` or `inputs.targets` as a clip, track or
  asset ID, or a list of IDs.
- `selection.range` narrows targets to clips overlapping the window.
- Targets are sorted by span start, track ID and clip ID before seed
  assignment.

## Parameters and deterministic seeds

- `amount` (greater than 0, at most 0.5): monochrome grain amplitude as a
  fraction of full scale.
- `seed` (integer 0..2147483647): base deterministic seed. The first target in
  sorted order receives this seed verbatim. Each subsequent target receives
  `(seed + index * 104729) % 2147483647`, keeping every seed in the
  supported Picture range and giving clips distinct noise fields. Reapplying
  or rendering the same project reproduces identical grain because the seed
  lives in the project JSON.

Presets provide `default`, `fine`, `coarse` and `heavier` amounts/seed
variants. Choose the preset, then update the instance if delivery scale needs
finer or coarser grain.

## Ownership, conflicts and repair

The builder owns both `picture/grain` and `picture/grain_seed` per target
clip. If an unowned clip already has non-zero grain or a non-zero grain seed,
the build fails before emitting operations so existing work is never silently
overwritten; remove that field, detach the conflicting component, or select a
clean clip. When this instance owns the fields, reapply/update regenerate them
from the new parameters (preserving manual edits as overrides). `reset` a
field or instance to regenerate, detach to keep values without ownership, or
`delete` to restore the original grain and seed. Invalid amounts, non-integer
or out-of-range seeds are rejected by parameter validation.

Inspect with `inspect peek`, `inspect sheet` and `inspect scopes` at delivery
scale. Metadata records target count, clip IDs, base seed, per-clip seeds and
amount.
