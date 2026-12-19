# captions.lyrics

Use this component to turn lyric lines into beat-aligned caption cues with a
generated bottom-centered `Lyrics` style. It reads lines from explicit
`inputs.lines`, existing caption cue text, or grouped word/speech observations,
then times them from explicit `inputs.spans`, explicit `inputs.beats`, or beat
observations in the selected tracks. Unowned cues and styles are preserved.

## Lines, beats and spans

`inputs.lines` takes precedence over every other line source. It is a list of
strings or `{"text": ..., "speaker": ...}` objects; whitespace is normalized,
speakers are cleaned, and blank lines or unknown fields raise validation
errors. Without `inputs.lines`, `source=auto` uses existing cues with text
inside the selection range and otherwise groups word observations (or speech
observations when words are unavailable) into lines using `max_gap_ms`,
`max_duration_ms`, `max_words`, `split_on_punctuation` and `split_speakers`.
Previously generated lyric cues are excluded from the line source so reapply
and update never feed the component its own output. Input lines are remembered
in metadata for later reapply/update calls without inputs.

Timing uses `inputs.spans` when supplied: a list of `{"start": frame, "end":
frame}` objects with exactly one ordered, non-overlapping span per lyric line.
Otherwise a beat grid comes from `inputs.beats` (ascending timeline frame
integers; duplicates are removed) or, when absent, from beat observations
resolved through the selected tracks and range. `beats_per_line` (default 2)
sets the beat interval count for each line: line N starts at beat index
`N * beats_per_line` and ends at the next beat index, capped at the final beat.
If the grid has fewer than two beats no cues are generated; if only some lines
fit, the fitting prefix is emitted and metadata/hints report
`insufficient_beats` and `missing_line_count`. Explicit inputs.beats and
inputs.spans are remembered for reapply/update.

Supplying both beats and spans uses spans for timing and still records the
explicit beats. Beat observations that fall outside the selection range are
ignored. Input validation rejects non-integer frames, negative beat positions,
wrong span counts and overlapping/empty spans with explicit error messages.

## Styles, ownership and fallback

The generated style is named by `style_name` (default `Lyrics`), uses
bottom-center alignment (`alignment=2`) and reads `caption.lyrics_*` and shared
outline/shadow tokens. A style name already used by an unowned style raises a
collision error. Generated lyric cue IDs are deterministic
(`<cue_prefix>-<line number>`, suffixed on collision). The component owns every
field of each generated lyric cue and its style; input cues and unowned styles
are untouched.

On reapply/update the previous generated lyric cues and style are replaced
with the newly computed ones through one `Captions` operation while unowned
cues and styles remain. Detach keeps generated lyric cues and style. Delete
restores the original cue and style lists after removing unmodified created
objects; manually edited owned fields are preserved and reported as overrides.
Reset one field path or the entire instance to regenerate it. Renaming
`style_name` refuses to drop an old owned style still referenced by unowned
cues.

Missing lines produce no operations, a fallback hint plus `word-timestamps`
analysis tasks for media audio assets (when transcription is needed); missing
or insufficient beats produce a fallback hint plus `beat-grid` analysis tasks
and, on partial fits, still generate the fitting prefix of cues. Metadata
always records `cue_ids`, `style_names`, `cue_count`, `style_count`,
`line_count`, `missing_line_count`, `line_source` (`inputs.lines`, `cues` or
`observations`), `timing_source` (`inputs.spans`, `inputs.beats`,
`beat_observations` or `none`), `beat_count`, `beats_per_line`, fallback flags
and per-line cue spans. Inspect results with `inspect captions --scope bounds`
or `inspect sheet`.
