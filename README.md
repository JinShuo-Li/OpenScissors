# OpenScissors

A programmable editing kernel for local video projects. Use the Python API or
send typed JSON edits from a terminal. Both paths share one timeline model,
one set of edit operations, and one render planner.

**Development snapshot.** This repository contains the foundation for an editor.
The reference renderer handles opaque cuts and additive stereo mixes. Effects,
retiming, linked edits, a viewer, MCP, and agent skills are future work.

## Run a four-second edit

Use Python 3.11+ and FFmpeg with ffprobe, libx264 and AAC on PATH. From the
repository root in a fresh virtual environment, run these commands in Bash.
Use a new working directory for each run. All footage is generated locally.

```bash
python -m pip install -e ".[dev]"
mkdir demo && cd demo
ffmpeg -n -v error -f lavfi -i testsrc2=size=320x180:rate=30:duration=4 -f lavfi -i sine=frequency=440:sample_rate=48000:duration=4 -c:v ffv1 -c:a pcm_s16le camera.mkv
ffmpeg -n -v error -f lavfi -i color=blue:size=320x180:rate=30:duration=2 -c:v ffv1 insert.mkv
openscissors init --fps 30 --width 320 --height 180
openscissors import camera camera.mkv
openscissors import insert insert.mkv
openscissors apply ../examples/cut.json --expected 2
openscissors plan --range 15 75
openscissors render preview.mp4 --range 15 75
openscissors render final.mp4
```

The insert covers frames 30–59. At frame 60 the main camera resumes at its
two-second mark. The original audio continues across both cuts. Preview and
export use the same planner. Inspecting the plan is optional.

Move only the insert, then undo or redo the batch.

```bash
echo '[{"op":"move","track":"V2","clip_id":"detail","at":45}]' | openscissors apply - --expected 3
openscissors undo --expected 4
openscissors redo --expected 5
openscissors show
```

## Scripting

Run this from the demo directory. The first operation splits the main
camera at frame 90. The second lifts its last second, leaving the locked
microphone intact. Both edits share one undo step.

```python
from openscissors.edit import Remove, Split
from openscissors.store import Store

store = Store("project.osc.json")
before = store.load()
after = store.commit(
    Split(track="V1", clip_id="wide", at=90, right_id="tail"),
    Remove(track="V1", clip_id="tail"),
    expected=before.revision,
)
print(after.sequence("main").duration_frames)  # 120, including audio
```

Use `openscissors.edit.apply(project, *ops)` for pure in-memory editing.
Use `openscissors.plan.plan(sequence, window)` to resolve an optional
`FrameRange` into source reads without opening media files.

## Command contract

- Select a project with `openscissors -p path/to/project.osc.json COMMAND`.
  The default is `project.osc.json` in the current directory.
- `schema` prints the edit array's JSON Schema. `apply FILE` or `apply -`
  accepts a nonempty array. Each operation sees the previous operation's
  result. A failed operation discards the entire batch.
- Commands return JSON on stdout. Execution errors return JSON on stderr
  and exit 1. Argument syntax errors use argparse and exit 2.
- `--expected N` is optional for import, apply, undo and redo. A stale
  revision returns `revision_conflict`. Re-read the project before retrying.
- Changed batches, undo and redo increment the revision. No-ops preserve it.
  Project files contain the current snapshot and up to 32 undo steps.
  Keep the file on a local filesystem with file locking and atomic rename.
- Imports store absolute paths. A manually registered relative path resolves
  against the project directory during CLI rendering. Media stays external.

| Operation | Semantics |
| --- | --- |
| register, sequence, track | Add an asset, a sequence, or a track. Later video tracks cover earlier ones. |
| place | Add a clip to a free interval. Video and audio are placed independently. |
| split | Keep the left ID and assign a new right ID. Preserve source timing. |
| move | Move a clip within its track, keeping its duration and source offset. |
| trim | Set new timeline bounds while preserving the underlying source mapping. |
| replace | Change the asset and source offset while keeping the same slot. |
| remove | Leave a gap by default. With ripple enabled, shift later clips on this track only. |
| lock | Block clip mutations until the track is unlocked. |

## Timing and scope

Timeline spans are half-open integer frames. Frame 0 is the first frame.
Source offsets and asset durations are seconds. Use integers or strings such
as `"1/2"` or `"30000/1001"` for exact rational values. IDs are explicit.
Clip IDs are unique within a sequence. Asset IDs are unique within a project.

The planner resolves all video visibility before rendering. It reports clip
spans relative to the requested window and source offsets relative to media
start. Audio is aligned to frame boundaries on a sample clock. Missing
picture becomes black and missing sound becomes silence.

The FFmpeg adapter targets short, constant-frame-rate, square-pixel SDR
sources with aligned stream starts. It uses the first video and audio streams,
limits imported duration to their common length, fits frames inside an even
canvas, and writes a new H.264/AAC MP4. Simultaneous audio is summed without
normalization and may clip. Large graphs, variable frame rates, color
management and sample-accurate editing outside frame boundaries are out of
scope for this adapter. Use trusted local paths and projects.

## Development

```bash
python -m pytest -q
```

The media tests synthesize sources and decode the resulting frames and audio.
They skip if ffmpeg or ffprobe is missing. Timing, editing, storage and
planning work without either executable.
