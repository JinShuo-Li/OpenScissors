---
name: voice-direction
kind: task
title: Direct, assemble and mix a voice track
summary: Compare recorded takes, preserve pauses, schedule dialogue and flag lines that need another take.
tags: [dubbing, dialogue, recording, narration]
---
# Direct, assemble and mix a voice track

Break the script at meaning changes. Record speaker, text, available seconds,
pronunciation of names and numbers, emphasis, and a reference take. Ask for
one conversational take and one more restrained take. Maintain microphone
distance. Save unmodified takes and a short stretch of room tone.

Use recorded or previously synthesized local PCM WAV files. In a UTF-8 JSON
sheet, specify speaker, text, start, end and file per line. Time is in seconds.
The file path is relative to the sheet. A line starts at the start of its take,
so keep leading silence intentional. Run the commands in a fresh folder.

```sh
openscissors scoring dub lines.json --out dialogue
openscissors scoring voice dialogue/dub.wav --profile narration --out voice.wav
```

Inspect dialogue/report.json for rerecord_lines. Shorten the wording or choose
a different take if speech extends past the picture. Preserve breaths and listen
to overlapping speakers separately on their stems. Use lecture for dense
explanations, intimate for a close mic and narration for general voice-over.
When voices differ strongly, process the aligned stems separately and check
their combined peaks. Use either the mix or stems in the final session.

Offset speech_seconds by the stem placement before proposing music ducking.
These intervals can include noise. Correct false triggers and bridge short gaps.
Compare the dry take and processed take at similar loudness. Check sibilants,
room noise, final syllables and the first beat after the speaker stops.
