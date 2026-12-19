# Optional local analysis providers

OpenScissors imports timed observations first and treats models as replaceable
optional providers. Opening a project, reading a manifest or calling
`discover` never imports package Python, executes an ASR binary or loads a
model. Only an explicit `analyze` or `search` call runs local tools.

## ASR adapters (`analyze --kind words`)

Two local adapters share one parser and cache contract:
`whisper-cli` invokes a local whisper.cpp `whisper-cli`/`whisper-cpp` binary
with an explicit model file, extracting mono 16 kHz PCM through FFmpeg before
invocation. `whisper` invokes an OpenAI Whisper CLI executable and reads its
JSON output. Both support segment-level results; pass `--word-timestamps` to
request word-level output when the adapter and model provide it. The report
records `details.granularity` as `words` or `segments` so callers do not
mistake cue-level times for word-level times.

Selection is explicit: pass `--provider`, `--model` and optionally
`--executable`, or set `OPENSCISSORS_ASR_PROVIDER`,
`OPENSCISSORS_ASR_MODEL`/`WHISPER_MODEL` and
`OPENSCISSORS_WHISPER_CLI`/`OPENSCISSORS_WHISPER`. Missing binaries or model
files fail with the exact setup requirement; nothing is installed or
downloaded. Subprocesses run without a shell, with a reduced environment
(`PATH`, locale, home and library paths only) and an explicit timeout. Model
files and executable outputs stay outside the repository and outside project
history.

The resulting `AnalysisEdit` stores source references, provider/version,
settings JSON and fingerprint. Results cache under `.osc/analysis` keyed by
asset fingerprint, stream, provider, version and resolved settings, and
`gc` evicts them like other regenerable caches. Manual corrections survive
reruns via the existing observation merge rules.

## Speaker attribution (`analyze --kind speakers`)

The built-in `speaker-cluster` provider segments local audio into spectral
feature vectors from existing word spans, speech spans or local VAD regions
when no observations exist. It groups consecutive same-speaker chunks and
writes audio `speech` observations carrying `speaker-1`, `speaker-2`, … in
first-appearance order with confidence values. Cluster count is either fixed
with `--speakers N` or selected deterministically up to `--max-speakers` by
silhouette score over a minimum threshold; no random seed is involved.
`--chunk-ms`, `--max-gap-ms` and `--min-turn-ms` control granularity and
turn merging.

The provider is a local spectral baseline, not a neural diarization model. It
works best with distinct voices and clean speech; overlapping speakers,
music beds, heavy processing or very short utterances can merge or split
speakers. Review and edit observations before using speaker labels in
captions or edits.

## Visual and transcript search

`search index ASSET` decodes sampled video frames and stores a local
descriptor index under `.osc/search` keyed by asset fingerprint and sampling
settings (`--interval`, optional `--start`/`--end`). Descriptors combine a
normalized HSV color histogram with a 64-bit DCT perceptual hash. `search
query --image PATH` computes the same descriptor for a project-local reference
image and returns matching source spans with confidence, source context,
`handles` and timeline occurrences resolved through the project's clip time
maps. `search query --text TEXT` searches non-stale word and speech
observations, ranking phrase matches above partial token matches and returning
the same span/context/handles/occurrence fields.

Visual retrieval is nearest-neighbor similarity over handcrafted color and
structure features. It is deterministic, offline and dependency-light, but it
does not understand semantics ("find a smiling person"); use transcript search
for spoken references and review candidate frames before replacing footage.
Context spans are clipped to available media and to each mapped clip's
handles. Query images must stay inside the project directory; indexed media
stays external. `gc` evicts `.osc/search`.

## CLI and MCP surfaces

```bash
openscissors analyze talk.mov --kind words --provider whisper-cli \
  --model /models/ggml-base.en.bin --language en --word-timestamps
openscissors analyze talk.mov --kind speakers --max-speakers 4
openscissors search index broll.mov --interval 1/2
openscissors search query --image refs/red.png --threshold 0.75 --context 1
openscissors search query --text "camera dolly"
```

The same operations are available through `query`:
`{"kind":"analysis","options":{"asset":"talk","kind":"words","provider":"whisper-cli","model":"...","word_timestamps":true}}`,
`{"kind":"analysis","options":{"asset":"talk","kind":"speakers","max_speakers":4}}`,
`{"kind":"search","options":{"action":"index","asset_id":"broll"}}` and
`{"kind":"search","options":{"action":"query","image":"refs/red.png"}}` or
`{"action":"query","text":"camera dolly"}`. `discover` reports which ASR
executables are configured without running them. The six MCP tools stay
unchanged.

## Verification

`tests/test_providers.py` covers declarative discovery without execution,
fake local executable protocol tests for both ASR adapters, segment/word
granularity, cache reuse, invalid-option errors, deterministic two-speaker
clustering of synthetic alternating-tone audio, visual indexing, query-image
matching, timeline occurrence mapping and handles, transcript phrase and
partial scoring, and path/argument validation. Real model transcription and
human editorial evaluation on licensed footage are environment- and
footage-dependent and are not claimed by the synthetic tests.
