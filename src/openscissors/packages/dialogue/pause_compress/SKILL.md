# dialogue.pause_compress

Shorten silences between spoken runs so the pacing follows the target pause.
The component works on word or speech observations mapped onto the selected
tracks and emits one linked `range` extraction across all selected tracks, so
picture and sound stay synchronized.

## When to use

- Rough cuts, interviews and narrations with long dead air.
- You want a deterministic target pause rather than a speed change.
- You have imported transcript timings or generated speech observations.

## Contraindications and fallback

- Do not run across a deliberate comedic beat, a reaction or a live musical
  phrase unless the gap is protected or the marker is removed.
- Without speech or word observations the component returns no edits, a
  fallback hint and analysis tasks for recorded audio assets. Import SRT/VTT or
  run `analyze <asset> --kind speech`, then apply again.
- Extractions ripple every selected track by the same amount; only select
  tracks whose sync must be preserved together.

## Output and repair

Metadata records `pauses_found`, `compressed`, `removed_frames`, each removed
range and retained handles. Protected ranges, markers and speaker handoffs
can be kept or skipped according to parameters. If a cut sounds abrupt,
increase `handle_ms` or `target_pause_ms`; if too much air remains, lower
`min_pause_ms`. Use `reset` on the instance to rebuild after manual edits.
