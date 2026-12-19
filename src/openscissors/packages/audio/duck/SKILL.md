# audio.duck

Use this component when a spoken voice track runs over a continuous music bed and
the bed should stay audible while words remain clear. It expands into editable
`gain_keys` on the music track, leaving the track's static gain and any existing
manual key envelope as a separate base layer.

## When to use

- Interviews, explainers and dialogue scenes with a music bed.
- You want sample-accurate, human-editable ducking points rather than a fixed
  compressor.
- A source has speech observations (`speech` or word timestamps), or you can
  pass explicit timeline `speech_seconds`.

## Contraindications and alternatives

- Music is synchronized to picture and must not breathe: skip ducking or lower
  the reduction. A live sidechain alternative is to set `duck_by` on the music
  track to the voice track.
- Speech overlaps continuously with music vocals: ducking will not fix masking;
  edit the music or use a band-limited mix instead.
- No speech observations exist: the component falls back to the voice clip span
  and emits an analysis task and hint. Run `analyze <asset> --kind speech`, then
  update the instance.

## Repair

- Word endings buried: increase `hold_ms` or `release_ms`.
- Pumping on rapid turns: bridge short gaps with a longer hold or run the speech
  analysis with a larger `min_gap_ms`.
- Missing lead-in at timeline zero: the envelope clamps at zero and emits a hint;
  increase `lead_ms` only if the speech does not start at frame zero.
- Manually edit individual gain keys after applying. Reapplying preserves fields
  changed by hand and reports them; use `reset` to restore generated values.

## Useful optional inspections

- `inspect listen --solo <music track>` to hear the duck envelope.
- `inspect measure` to check the mixed loudness and speech band.
- `observe query --timeline --kind speech` to inspect the resolved speech regions.
