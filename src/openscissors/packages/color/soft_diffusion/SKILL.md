# color.soft_diffusion

Use this component to give selected video clips a soft glowing diffusion
look. It owns `picture.diffusion` (blend toward a blurred copy) and
`picture.diffusion_radius` (blur sigma as a fraction of the canvas's shorter
side). The renderer blends the frame with a deterministic gaussian blur; all
other picture and grade fields stay unchanged.

## Selection

- Select one or more video clips directly, select their track, or use
  `selection.roles.target` / `selection.roles.targets`.
- Alternatively pass `inputs.target` or `inputs.targets` as a clip, track or
  asset ID, or a list of IDs.
- `selection.range` narrows targets to clips overlapping the window.
- Targets are sorted by span start, track ID and clip ID.

## Parameters

- `amount` (greater than 0, at most 1): blend toward the blurred copy, from
  sharp at 0 toward fully diffused at 1.
- `radius` (greater than 0, at most 0.25): diffusion blur radius as a
  fraction of the canvas's shorter side.

Presets provide `default`, `gentle` (tight light blend), `dream` (stronger
glow) and `haze` (broad atmospheric blur). Strength and spread are independent
so you can make a subtle large bloom or a strong tight softness.

## Ownership, conflicts and repair

Both diffusion fields are owned on each target clip. If an unowned clip
already has non-zero diffusion or a non-default diffusion radius (`0.015`), the
build fails before applying operations so existing optical work is preserved;
remove those fields or detach the conflicting instance first. Parameter ranges
are validated against the Picture bounds. Manual edits to owned fields survive
reapply/update as overrides; use `reset` on a path or the instance to
regenerate, detach to retain values without ownership, or `delete` to restore
the original diffusion fields.

Inspect with `inspect compare`, `inspect peek` and `inspect sheet`, paying
attention to skin texture, specular highlights and burned-in subtitles. If
detail is lost, lower `amount` or `radius`; if highlights halo too tightly,
increase `radius` at a lower `amount`. Metadata reports target count, clip
IDs, amount, radius and per-target entries.
