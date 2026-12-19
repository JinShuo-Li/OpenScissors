# motion.ramp

Use this component when an action beat or musical accent calls for a speed ramp
that remains fully editable after generation. The builder places speed knots on
beat anchors, integrates the piecewise-linear rate curve and emits ordinary
retime clip segments with exact rational source offsets.

## Modes

- `source_extent` preserves the selected clip's full source interval and changes
  the output duration. With `ripple` enabled, following clips shift to remain
  contiguous.
- `output_length` preserves the clip's output length (or `target_frames`) and
  shows a different source extent. If the requested curve would run past the
  asset end, rates are scaled uniformly to fit and a fallback hint reports the
  scale.

## When to use

- Promo or music-led edits where speed changes should land on realized beats.
- A clip has beat observations through its exact time map, or you accept evenly
  spaced fallback knots and can run local beat analysis afterwards.

## Contraindications and repair

- Reverse clips and non-forward source mappings are rejected; make a reversed
  copy with an ordinary retime first.
- Missing beats cause a deterministic evenly spaced fallback with a task/hint.
  Run `analyze <asset> --kind beats` and update the instance.
- Each retime segment is a normal clip: edit its rate, boundaries or source
  offset directly. Reapplying preserves manually changed generated fields and
  reports them; reset selected fields or the instance to restore generated
  values. Audio remains pitch-preserving through the existing atempo path.
