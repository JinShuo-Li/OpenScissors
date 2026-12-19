# dissolve.motion

Use this component to soften cuts with an editable transition while preserving
the cut position, clip durations and continuous master audio.

## When to use

- Adjacent video clips share a cut and you want an overlap blended around that
  cut without moving either clip.
- The source media has real handles beyond the edit or the clips are native
  stills/solids.
- A linear-light dissolve is preferred over display-encoded blending to keep
  highlights and saturated colors from darkening through the middle.

## Contraindications and fallback

- Action cuts that rely on a hard impact may lose timing in the mix; inspect the
  window before promoting.
- If handles run out, the component applies the longest feasible shorter
  transition and records `requested_frames`, `suggested_frames` and available
  before/after handles in a fallback hint. Set `allow_shorter` to false or lower
  `frames` to review without auto-shortening.
- Protected ranges overlapping the transition window are skipped rather than
  partially modified.

## Repair

- Use `query handles` (or the MCP query `handles` kind) to inspect source
  handle availability before changing frame counts.
- Change `ease`, `blend` or `frames` on the instance and update; manual edits to
  a clip's transition are preserved and reported until explicitly reset.
- A transition affects video only; the audio graph is untouched, so the master
  microphone stays continuous across the cut.
