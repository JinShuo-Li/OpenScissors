# Workstation guide

The project document is the source of truth. A script can generate ordinary
clips, tracks, markers and captions, then exit. Edits to those records work
through the same API that created them.

## Five local workflows

Run from a checkout with Python 3.11 or later. Use a fresh folder. The long
run generates four 65-second test charts with different frame rates and
delayed sync signals. Use the default lengths of both commands for a smoke run.

```bash
python -m pip install -e ".[dev]"
python examples/fixtures.py demo/charts --seconds 65
python examples/workflows.py demo/charts --seconds 60
cd demo/charts
openscissors -p interview.osc.json plan --range 29s 31s
openscissors -p interview.osc.json view timeline.html --range 29s 31s
openscissors -p interview.osc.json inspect sheet cut.png --range 29s 31s
openscissors -p lecture.osc.json captions export lecture.vtt
```

| Project | What to try |
| --- | --- |
| interview | Inspect the six frames centered on the switch. Replace the double-speed insert. The continuous master stays on its own track. |
| monitor | Open four synchronized angles, then make a camera proxy and preview again. |
| promo | Adjust scale keys and shot exposure independently. |
| music | Compare a speed ramp with nearest sampling, frame blending and optical flow. |
| lecture | Move the inset, change bilingual text or export a subtitle sidecar. |

Open `timeline.html` in a browser beside its generated MP4. Click a clip to
select its range, step through the edit, loop playback or copy the stable
IDs and frame boundaries. This offline viewer shows a single revision.
Regenerate it under a new name after editing.

The fixtures exercise editing mechanics. They provide no evidence about
aesthetic quality on client footage. The first interview preview fills two
cache entries. Only the first entry should miss after changing the insert.

## Media and time

`ingest rushes --bin day1 --tag interview` scans supported media recursively.
`catalog interview` searches IDs, paths, bins and tags and groups identical
SHA-256 fingerprints. `import camA path.mov` gives a file an explicit ID.
`update_asset` replaces one complete record, including tags and rating (0–5).
`relink camA new.mov` checks identity where known. Use `--replace` for
different content. `proxy camA --height 540` creates a short-GOP local copy.
The original remains the source for audio and final picture.

Sequence boundaries are integer frames, left inclusive and right exclusive.
Asset offsets are rational seconds. Audio boundaries are rounded on the
absolute sample clock. Ranges accept bare frame numbers, `12f`, `2.5s`,
`1/3s`, SMPTE labels or `@item` for a clip or marker. Quote drop-frame
labels such as `'00:01:00;02'` in a shell. Drop-frame display supports
30000/1001 and 60000/1001. Use `Clock.timecode`, `Sequence.resolve_time`,
`Clip.source_time` and `Clip.timeline_frame` in scripts.

## Editorial operations

Use `openscissors schema` for exact field names and defaults. The following
batch runs on the four-second project in the README after the original cut.

```json
[
  {"op":"mark","marker":{"id":"hit","kind":"beat","at":30}},
  {"op":"bind","track":"V2","clip_id":"detail","anchor":{"target":"hit","offset":0}},
  {"op":"retime","track":"V2","clip_id":"detail","rate":"1/2","end_rate":"3/2"},
  {"op":"picture","track":"V2","clip_id":"detail","settings":{
    "x":0.8,"y":0.2,"scale":0.32,"grade":{"exposure":0.25},
    "keys":[{"channel":"opacity","frame":0,"value":0},{"channel":"opacity","frame":6,"value":1}]
  }}
]
```

| Operation | Result |
| --- | --- |
| insert / overwrite | Supply a clip. Insert splits at its in-point and shifts later material. Overwrite clears its span. |
| lift / extract | Supply a span. Extract also closes the gap. A surviving second piece receives a deterministic ID. |
| split / join | Split inside the clip with an explicit right ID. Join rejoins a continuous split with matching settings. |
| roll / slide | Supply signed `frames`. Roll moves the right cut. Slide moves the selected slot between adjacent clips. |
| slip / trim | Slip changes source seconds only. Trim retains the mapped source times of surviving frames. |
| retime | A duration alone fits the old source interval. A signed rate preserves the slot by default. Use zero to hold, a negative rate to reverse, and `ripple: true` to move later clips when changing duration. |
| mark / bind | Word, beat and event markers or another clip can drive a clip's start plus an offset. Unbound clips keep absolute positions during anchor changes. An explicit move detaches a clip. |
| enable / lock | Disable one clip without removing its slot. Track locks also reject indirect moves. |
| sequence / place | Create a child sequence, then place a clip with `nested: true` and the child ID in `asset`. Place audio and video separately to control J and L cuts. |

Each destructive timeline operation targets its named track. Send operations
for multiple tracks in one batch for a shared undo step. Each intermediate
state must be valid. Remove an affected transition before deleting its
neighbor. Cyclic dependencies fail and deleted anchor targets leave followers
in place, listed under `orphans` in the inspection response.

Speed ramps integrate linearly varying velocity analytically. Split a ramp
into pieces to add more segments. Direction changes require a split. The
audio renderer chains pitch-preserving tempo stages, approximates ramps in
quarter-second sections and uses silence during a hold.

## Cameras and tracking

`sync mic left right --by audio` returns source offsets in seconds, correlation
scores and a tail drift estimate when there is enough material. A positive
offset means the same event occurs later in the camera file. Audio uses a
90-second head window, a 30-second search radius and a 1 ms amplitude envelope.
Inspect scores on repetitive music or weak signals. Use `--by timecode` for
tagged streams or supply manual offsets in the switch list.

Save a switch list as JSON and run `openscissors multicam switches.json`.
Set `grid` to true for up to four angles. Choose a common start frame at which
every requested source is available. All times refer to the master clock.

```json
{
  "master":"mic","offsets":{"left":0,"right":"2/25"},"end":120,
  "switches":[{"at":0,"angle":"left"},{"at":60,"angle":"right"}]
}
```

`track-region V1 wide 0.2 0.3 0.25 0.15 --start 12 --end 90` uses
normalized source x, y, width and height. The result includes `lost_at`,
`segments` and an `operations` array. Review or change the keys and pass that
array to `apply`. The default mask blurs the tracked region. The tracker
estimates translation from sparse optical flow with forward/backward
consistency and a 15-pixel window.

Add `--weighting center` or `--weighting histogram` when the box overlaps
background texture: center applies a strong Gaussian around the box center
and histogram backprojects an HSV model from the central target patch onto
the features before taking the weighted displacement median. `--scale` fits a
robust similarity transform (`cv2.estimateAffinePartial2D`) to good
correspondences and emits editable `mask_w` and `mask_h` keys alongside
`mask_x` and `mask_y`; the compositor animates the mask dimensions. Tracking
replaces all existing `mask_` channel keys inside the requested range.

Occlusion stops a segment with an unresolved `lost_at`. Supply one or more
repeatable anchors with `--resume-at FRAME [X Y W H]` (timeline frames and an
optional normalized box) to skip the gap and restart with a corrected box.
Without a box the last tracked box is reused. `segments` records each
segment's start, tracked end, requested end, loss and anchor box; `resumed`
lists restart frames; top-level `lost_at` is the final unresolved loss, or
null when the last segment completes. The same options are available through
MCP `query` kind `track`.

## Finishing

See [Color, type and motion](MOTION.md) for working edits and optional
Remotion project setup.

- `picture` supplies the complete shot settings. Use normalized canvas centers,
  contain/cover/stretch fit, crop edges, scale, rotation, perspective corners,
  opacity, screen/multiply/add, a chroma key or an elliptical/rectangular
  feathered mask. Mask actions clip, blur or restrict the grade. Keys use
  clip-local frames with linear, smooth, hold, cubic and spring easing.
- `grade` inside a picture supports temperature, exposure, contrast, saturation,
  RGB lift/gamma/gain/offset, a piecewise curve and a normalized RGB 3D
  `.cube` LUT. `inspect scopes scopes.png --range 12 13` produces a luma
  waveform, vectorscope and RGB parade from a review encode.
- `transition` goes on the incoming clip. Its `value` contains `frames` and
  `kind` (dissolve, wipe, push, luma or dip). A six-frame dissolve needs three
  source frames of overlap on each side at normal speed and matching rates.
  Set the value to null to remove it.
- `mix` targets a clip, an audio track, or the master when the track is omitted.
  Supply complete settings for gain, stereo balance, high-pass, three EQ
  bands, noise reduction, de-essing, compression, limiting and fades.
  `gain_keys` adds editable piecewise-linear dB automation in timeline seconds
  (`[{"at": 0.9, "gain_db": 0}, ...]`); keys quantize to absolute samples and
  multiply the signal in the continuous graph without replacing manual
  `gain_db`. `sound.duck_envelope` builds ducking keys from speech regions
  with lead/attack/hold/release timing, strongest-reduction overlap merging
  and media-edge clamping. Track `duck_by` takes a post-fader, pre-duck key
  from another track. Set master `lufs` for single-pass normalization. Export
  a track as 24-bit PCM with `inspect listen stem.wav --solo music`. Use
  `inspect measure` for integrated loudness, range and true peak.
- `captions import file.srt` replaces cues unless `--append` is passed.
  SRT, VTT and ASS share plain text and timing. Source styling and override
  tags are discarded. The `captions` edit accepts named styles, speaker
  names, multiline text and overlapping cues. ASS output preserves the
  supported project styles. SRT/VTT are text delivery formats. Captions
  burn into picture automatically using installed or project fonts and libass.

## Observations and protected ranges

`observe import words.json --asset interview --kind word` accepts JSON, SRT or
VTT timing (words, speech regions, beats or shots). JSON entries may use
`observations`, `items`, `words` or `cues` and aliases such as `at`/`time` for
source start, `source_end` for end and `word` for text. Pass `--append` to keep
existing observations from the same provider/settings. `analyze ASSET --kind
speech|beats|onsets|shots` runs local VAD, spectral-flux onsets, a beat grid or
PyAV shot detection, caches results by asset fingerprint/provider/version/
settings under `.osc/analysis`, preserves manual corrections, and commits one
`analysis` edit unless `--dry-run`. `observe query [--timeline] [--range START
END] [--clip ID]` lists source facts or maps them through repeated, reversed
and rate-mapped clip occurrences; ambiguity requires `--clip` or an occurrence
index. Replacing an asset invalidates only observations with a stale
fingerprint.

`protect` creates, updates or removes a `ProtectedRange` (`span`, optional
label and optional `tracks`; empty tracks cover every track). Protected
frames reject destructive clip edits, direct overlap by clear/splice/range
edits, and ripple or linked movements that would change protected coverage.
`range` applies one atomic set of sorted disjoint spans with `mode: "extract"`
(ripple selected tracks left) or `mode: "lift"` (leave gaps); clip source
mapping is preserved exactly, the first surviving piece keeps the clip ID and
later pieces receive deterministic `.at<frame>` IDs. Omit `tracks` to edit all
tracks; locked tracks are rejected. Both operations use the regular JSON batch
surface shared by CLI `apply` and MCP `edit`.

## MCP

Initialize a project once using the CLI. Configure a stdio client with the
absolute executable and project paths.

```json
{
  "mcpServers":{
    "openscissors":{
      "command":"/path/to/venv/bin/openscissors",
      "args":["-p","/path/to/project.osc.json","mcp"]
    }
  }
}
```

| Tool | Typical call |
| --- | --- |
| discover | `{"operation":"retime"}` returns only the relevant schema definitions. |
| query | Use kind project, sequence, catalog, probe, sync, multicam or track. Probe and tracking can propose operations. |
| edit | Submit `operations` and optionally `expected_revision`. The history actions are undo and redo. |
| inspect | Request plan, peek, sheet, scopes, listen or measure. File outputs return paths. |
| render | Queue a preview or export from a pinned revision. |
| jobs | Poll a job ID or request cancellation. Jobs are local to the server session. |

Use trusted local projects. New MCP media and output paths are scoped to
the project folder. CLI imports may reference existing external media.
The server exposes no generic code runner. Inspection is always optional.

## Engine notes and limits

- Python owns the document, scheduling and planning. FFmpeg/libav owns
  decoding, native filters, continuous audio and encoding. Straight,
  frame-aligned cuts on matching CFR sources can stay inside a filter graph.
  Other shots use PyAV presentation timestamps and native OpenCV operations
  orchestrated frame by frame from Python. Nested sequences use lossless
  FFV1 and float PCM intermediates. A changed child invalidates its bake.
- Preview caches two-second picture regions before caption burn-in. Cache
  keys include the contributing layers, handles, media file stats and LUT
  timestamps. Audio is evaluated continuously to avoid resetting dynamics.
  Repeated previews still encode output. There is no automatic disk eviction.
  Close jobs before deleting generated caches. Retain the original media.
- The baseline targets square-pixel SDR footage with aligned stream starts.
  It selects the first video and audio streams and uses their common duration.
  Compositing is 8-bit RGB. Managed color is opt-in through explicit
  input/working/display transforms compiled to `.cube` LUTs, not automatic
  log/HDR ingestion or scene-referred compositing (see [LIVE.md](LIVE.md)).
  Live preview, local collaboration, offline/worker delivery and release
  packaging are described in [LIVE.md](LIVE.md) and [DELIVERY.md](DELIVERY.md).
  There is no real-time playback guarantee, persistent job daemon or
  cross-platform performance claim. Reverse seeking and large layer counts can
  be expensive.
- The benchmark compared the same two seconds of a 30000/1001 chart through
  MLT and FFmpeg at 720p30. Both produced 60 frames. In this environment the
  audio stream durations were 2.005 and 2.000 seconds respectively. This is
  a smoke test. FFmpeg keeps filtering,
  probing and encoding on the same deployment path.
- Design references include Ripple's frame-sheet and proxy workflow,
  OpenEdit's derived timeline cache, FFmpeg filter graphs, the PyAV time
  base API, OpenCV Lucas–Kanade tracking, pysubs2 and the Python MCP SDK.
