# captions.speaker_labels

Use this component to add small, top-positioned speaker name labels above
existing dialogue captions. It reads speaker attribution from existing cue
`speaker` fields or from word/speech observations, groups consecutive units
spoken by the same person into turns and emits one ordinary editable cue per
turn. Existing cues and every unowned style are preserved.

## Inputs and turn grouping

`source=auto` (default) prefers existing cues that carry a non-empty speaker
and otherwise falls back to word observations with speakers, then speech
observations with speakers. Force either path with `source=cues` or
`source=observations`. `inputs.labels` (object mapping speaker names to
display labels) can override labels per request; overrides are remembered for
reapply/update. `label_template` defaults to `{speaker}` and only supports that
replacement field.

Adjacent units by the same cleaned speaker are merged while the gap between
the previous unit end and next unit start is at most `max_gap_ms` (evaluated
on the sequence frame rate); a speaker change, larger pause, or non-speech gap
starts a new turn. Turns are clamped to the selection range when one is set.
`label_mode=turn` spans the whole turn; `label_mode=lead` spans only
`lead_ms` at the turn start. `max_turns` caps how many turns are labelled and
records the truncation count in metadata.

## Styles, ownership and repair

The generated style is named by `style_name` (default `SpeakerLabel`), uses
top-center alignment (`alignment=8`) and reads `caption.label_*` and shared
outline/shadow tokens. Requesting a style name already used by an unowned
style raises a collision error. The component owns every field of each
generated label cue and every field of its style; generated cue IDs are
deterministic (`<cue_prefix>-<sanitized speaker>-<turn number>`, suffixed on
collision).

Detach keeps the generated label cues and style. Delete removes unmodified
generated cues and the style after checking references and restores original
cue/style lists; manually edited owned fields are preserved and reported as
overrides on update/reapply. Reset one field path or the entire instance to
regenerate it. Changing `style_name` on update moves generated cues to the new
style and refuses to drop an old owned style still referenced by unowned cues.
Changing the source or grouping parameters removes the previous generated
labels before emitting the new ones; unowned cues with the same speakers are
never treated as generated labels.

When no speaker names are available, no label cues are generated, no operations
are proposed, and a fallback hint plus `speaker-labels` analysis tasks for
media audio assets tell you to add speaker attribution. Inspect results with
`inspect captions --scope bounds` or `inspect sheet`.
