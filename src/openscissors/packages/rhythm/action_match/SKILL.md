# rhythm.action_match

Roll an existing video cut within its real source handles so the edit lands on
an action peak. Provide explicit timeline peaks in `inputs.actions` (or
`action_frames` / `peaks`) when peaks are annotated or supplied by a provider;
otherwise the component decodes the handle window on both sides of each cut
and scores local motion continuity from frame differences. Only the cut seam
rolls; clip content, order and timeline coverage stay intact.

## Inputs and fallbacks

Select a video track, specific clips or a range. The search is clamped to
actual source handles, neighbouring clip lengths, timeline zero and protected
ranges. Cuts with transitions attached, locked tracks, missing peaks and
static or low-motion windows are skipped with explicit fallback hints that
include the suggested roll range. Native still or solid clips have no motion
and normally use supplied action peaks instead.

## Repair and ownership

Reapplying after an update reuses the stored baseline cut layout, so changing
`search_frames` or action peaks recomputes cleanly instead of rolling relative
to the previous edit. Manual edits to affected clip fields are reported as
overrides; reset restores the generated cut positions, and delete restores the
original clip fields exactly. Inspect both sides of each seam before rendering.
