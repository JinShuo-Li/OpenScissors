# audio.mastering

Set the sequence's stereo master bus for finishing: a validated integrated
loudness target (`sequence.lufs`), optional static master gain trim, compressor
and limiter switches, and gentle low/presence/high-shelf EQ trims. The component
updates only those editable fields and preserves the rest of the master mix,
including existing gain keys, pan, high-pass, denoise, de-esser and fades.

## When to use

- Finishing a cut for a delivery target such as streaming (-14 LUFS) or
  broadcast (-16 LUFS, with the actual broadcaster specification taking
  precedence).
- You want an adjustable loudness and master chain that can be updated or
  removed later without touching individual tracks.
- Sequence-level loudness normalization is required on the render graph.

## Contraindications and alternatives

- Per-clip or per-track balance should be fixed with `audio.leveling`,
  `audio.cleanup` or fader changes before mastering; heavy master limiting cannot
  repair raw balance problems.
- `target_lufs` must lie between -70 and -5 LUFS. Pass `null` only when you
  intentionally want to disable loudness normalization and control level with
  the master bus alone.
- Gain and EQ trims are layered onto the original master baseline, so changing
  `gain_db` or EQ parameters on update does not compound. Extremely large
  combination trims raise a validation error.
- Compression and limit booleans set the requested state directly; if you need
  to preserve an existing manual compressor state, match it explicitly.

## Repair and ownership

- Too quiet or too loud after normalization: adjust `target_lufs` within the
  validated range, or use `gain_db` for a small static trim.
- Pumping or crushed transients: disable or reduce compression and rely on the
  limiter and loudness target; inspect true peak after rendering.
- Manually edit `master/gain_db`, `master/compress`, `master/limit`, `master/eq`
  or the sequence `lufs` field after applying. Reapplying reports manual changes
  as overrides and preserves them; reset restores generated values and delete
  restores the original master fields and loudness target.

## Useful optional inspections

- `inspect measure` to verify integrated loudness and peaks on a render.
- `inspect listen` to check dynamics and tonal balance at the master output.
- `inspect plan` to inspect the resulting master settings and LUFS target.
