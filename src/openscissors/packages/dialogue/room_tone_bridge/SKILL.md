# dialogue.room_tone_bridge

Fill free gaps left between clips on a dialogue audio track with editable
room-tone clips. Each inserted clip is an ordinary timeline clip referencing
external media, with its own gain and short fades, so it can be moved,
trimmed, replaced or deleted later like any other sound edit.

## Sources

Supply `inputs.room_tone` (an audio asset ID) to reuse a dedicated room-tone
recording. When it is omitted, the component decodes the neighbouring media
asset and selects the quietest source window long enough for each gap; this
requires a local `ffmpeg` binary. Gaps shorter than `min_gap_frames`, locked
tracks and gaps overlapping protected ranges are skipped with clear hints.
Room-tone assets shorter than a gap are gently stretched with an exact
rational clip rate, preserving timeline length.

## Inspection and repair

Listen across each filled gap and adjust `level_db`, `fade_frames` or
`source_in` directly. Reapplying preserves manual edits and reports them as
overrides; reset regenerates the clips. Deleting the component removes the
generated tone clips while leaving the surrounding dialogue untouched.
