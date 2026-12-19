# multiview.comparison_wipe

Compare two video clips on different tracks with a rectangular clip mask on the
upper clip. Clip A is the left-hand picture and clip B is the right-hand
picture; the normalized `split` position is the vertical boundary between them
(`0.01` to `0.99`). The later track in sequence order is the top clip, so the
component masks whichever of A or B is on that track: when A is on top, the
mask rectangle reveals `[0, split]`; when B is on top, it reveals `[split, 1]`.
The bottom clip is not modified and shows through the clipped region.

## Clip resolution and validation

Clips resolve from roles `a`/`left`/`before` and `b`/`right`/`after`, from
`inputs.a` / `inputs.b` (with the same aliases), or from exactly two selected
video clips ordered by track. Each reference must resolve to exactly one clip.
The two clips must be distinct, lie on different tracks and have overlapping
spans; missing slots, same-track pairs and non-overlapping spans fail
explicitly.

## Mask and animation

The top clip receives `Mask(shape="rectangle", action="clip", x, y=0.5,
width, height=1, feather=feather, invert=false)`. With `end_split` unset the
mask is static. With `end_split` set, the top clip must span at least two
frames and `mask_x` / `mask_w` keys are generated at local frames `0` and
`length - 1` with the requested easing, keeping the reveal edge synced to the
A-left/B-right convention. Existing unowned picture masks or mask picture keys
on the top clip are rejected; non-mask keys and all other picture fields are
preserved. `end_split` equal to `split` is rejected as a no-op animation.

## Ownership and repair

The component emits one ordinary `picture` operation and owns the top clip's
`picture/mask` field plus `picture/keys` when animation is active (or when
stale component-owned mask keys are removed). Manual edits are reported as
overrides on reapply; reset regenerates the mask and keys; delete restores the
original mask and keys; detach keeps the applied comparison wipe.
