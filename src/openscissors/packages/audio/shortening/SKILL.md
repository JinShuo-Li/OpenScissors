# audio.shortening

Shorten one selected audio clip so it ends at a target timeline frame (or to a
target duration) while staying musical. Beat positions are grouped into phrases;
the component drops the largest contiguous block of interior phrases that fits
the required excess, trims any residual frames from the tail, and emits an
editable `RetimeSegments` operation. The first kept segment reuses the original
clip ID and each additional kept segment is created as `<clip-id>.cut1`,
`<clip-id>.cut2`, ... with exact `source_in`, `rate` and `end_rate` values.

## Beat sources

1. **Explicit beats** — pass `inputs.beats` (also `beat_frames` / `beat_grid`)
   as a list of timeline frame integers or `{"at"/"frame": n}` objects, for
   example `[0, 12, 24, 36, 48, 60, 72, 84, 96]`. Beats must be timeline frames.
2. **Beat observations** — when no explicit beats are supplied, existing
   `beat` observations attached to the clip's asset are resolved through the
   clip time map into timeline frames.
3. **Fallback grid** — when neither source yields beats and
   `fallback_beat_frames > 0`, an evenly spaced grid is built from the clip
   start. This is recorded as `grid_used` / `fallback` with a fallback hint and
   an analysis task (`beat-grid`), and still allows an editable phrase edit.
4. **Missing beats** — with no beats and `fallback_beat_frames == 0`, the
   component makes no edits, returns a fallback hint and `beat-grid` task, and
   records `missing_beats: true`. Supply beats or run beat analysis, then
   update the instance.

Explicit beats and resolved observations are persisted in instance metadata so
updates and resets recompute from the same beat map without re-supplying
inputs. Supplied beats/inputs are preferred over observation re-query on
update.

## Phrase cutting

- Phrase boundaries are the clip start, every `beats_per_phrase`-th interior
  beat, and the clip end.
- Droppable blocks are contiguous interior phrases (excluding the first and
  last phrase). The component chooses the block whose total length is closest
  to the excess without exceeding it, preferring the earliest start on ties.
- Remaining frames are trimmed from the clip tail (`tail_trim_frames`). If no
  interior block fits, the component falls back to a tail-only trim
  (`tail_only: true`) with a fallback hint.
- Output spans stay adjacent starting at the original clip start and total
  exactly the requested target length. The original source offset is preserved
  through `source_in`, with the original `rate`/`end_rate` copied. Only
  constant-speed forward clips are supported.
- `join_fade_frames` adds short editable fades around each join via clip mix
  updates; the original clip's outer `fade_in` / `fade_out` are preserved and
  all other baseline mix fields carry over to each kept segment. The component
  owns every field of the base clip and each newly created `.cutN` segment.
- `ripple: true` shifts later clips on the same track earlier by the shortening
  amount using the native retime ripple behavior.

## Repair and ownership

- Join feels abrupt or clips a consonant/vowel: move the join fade or adjust
  `beats_per_phrase`, or edit individual kept clips/source offsets directly.
- Update `target_end_frame`/`target_duration_frames` or parameters to
  recompute from the stored baseline clip; updates never stack on previous
  shortened spans.
- Manually edit generated clip fields after applying; reapply reports overrides
  and preserves them, reset regenerates from the baseline, and delete restores
  the original clip and removes generated `.cutN` segments.

## Useful optional inspections

- `inspect listen --solo <track>` to judge musical phrase transitions.
- `observe query --timeline --kind beat` to inspect the beat map.
- `inspect plan` to review generated segments, source offsets and join fades.
