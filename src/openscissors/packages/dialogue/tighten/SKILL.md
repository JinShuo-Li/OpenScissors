# dialogue.tighten

Use this component to create a tighter dialogue cut by shortening eligible
inter-sentence gaps while preserving performance details that carry meaning.

## When to use

- Interviews, talking-head lessons and narrative dialogue with long silence
  between sentences.
- You have word timestamps or speech detections so gaps can be measured in the
  exact timeline rate map.
- Protected ranges or markers identify a deliberate pause, a speaker handoff,
  laughter or a breath that must stay.

## Contraindications and fallback

- Without speech or word observations the component does not guess; it returns
  a task and fallback hint so you can run local analysis or import a transcript,
  then apply again.
- Do not tighten across a musical beat, an intentional comedic pause or a live
  reaction. Mark or protect the range first.
- Protected ranges overlapping an eligible gap are preserved without partial
  extraction. Speaker handoffs, laughter and breath markers are kept by default
  and can be adjusted through typed parameters.

## Output and repair

The proposal expands into one atomic linked `range` extraction across the
selected tracks, so video and audio stay in sync. Metadata records each removed
gap, the retained handles and the suggested room-tone fade. If a cut feels
rushed, lower the gap threshold, raise the target gap or increase the handle
size; reapply the instance and inspect the preserved overrides.
