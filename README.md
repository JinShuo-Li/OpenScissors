# OpenScissors

A local, programmable video editor for people and coding agents. The Python
SDK, JSON CLI and stdio MCP server share one project format and edit engine.
Build a cut from typed operations, inspect any range and export without a cloud
service. A saved edit opens without rerunning a script or model.

[Roadmap](docs/ROADMAP.md) · [Progress](docs/PROGRESS.md) · [Component catalog](docs/CATALOG.md)

**Development build.** See the [workstation guide](docs/WORKSTATION.md) for
the supported editing surface, five reproducible workflows, architecture
and current limits. For caption burn-in install an FFmpeg build with libass
and fonts covering the languages you use.

See [Color, type and motion](docs/MOTION.md) for CSS colors, project fonts,
animation curves and optional React/Remotion authoring.
See [Typed components and field ownership](docs/COMPONENTS.md) for the frozen package
format, component actions and the 48 bundled catalog components (with per-component evidence and failure modes in [CATALOG.md](docs/CATALOG.md)). See
[Editorial Skills and brand packs](docs/SKILLS.md) for workflow/craft/task Skills,
bundled brand packs and `STUDIO.md` precedence, and
[Tuning workbench](docs/TUNING.md) for sweeps, blind comparisons, recordings,
reports and preset promotion. See [Optional local analysis providers](docs/PROVIDERS.md)
for ASR adapters, speaker attribution and visual/transcript search, and
[Reproducible brief workflows](docs/WORKFLOWS.md) for the four end-to-end synthetic
example projects and their verification scope. See
[Live preview, collaboration and managed color](docs/LIVE.md) for the opt-in
loopback preview server, local multi-client editing protocol and explicit
input/working/display color transforms compiled to `.cube` LUTs. See
[Delivery, interchange, workers, player and packaging](docs/DELIVERY.md) for EDL/
FCPXML/OTIO round trips and loss reports, relinkable bundles, chunked render
workers, the offline player and deterministic release artifacts. See
[Native motion scenes](docs/MOTION_NATIVE.md) and
[Remotion 4.0.549 compatibility coverage](docs/REMOTION_COVERAGE.md) for the typed
scene engine, Python/TypeScript authoring SDKs, rendering/deployment surfaces,
the pinned 73-item inventory and trust-gated compatibility worker. See
[Scoring-to-picture, composition and instruments](docs/SCORING.md) for the rational
one-clock model, editable score/performance plans, mixing, interchange and the
instrument ecosystem. Research pins, alternatives and measured fixture results
are recorded in [DECISIONS.md](docs/DECISIONS.md). See
[CI and clean-install verification](docs/CI.md) for supported environments and
markers, [revision fixtures and cost baseline](docs/REVISION.md) and
[incremental preview and safe segment reuse](docs/PREVIEW.md) for synthetic
benchmarks, [portable handoff](docs/HANDOFF.md) for relinking and release
packaging, [rushes](docs/RUSHES.md), [editing lessons](docs/LESSONS.md) and
[catalog evidence](docs/CATALOG_EVIDENCE.md) for footage and calibration
evidence, [editorial tools](docs/EDITORIAL_TOOLS.md) for contact sheets, exact
source/timeline mapping, feathered picture repair and typography revisions, and
[review desk](docs/DESK.md) for the loopback browser review desk with
annotations, candidates and handoff.

## Sound palette

Try [six score styles, stereo effects and voice-over](docs/SCORING.md#sound-palette).
Each cue stays editable as a score, a performance and MIDI alongside the mix.

```sh
openscissors scoring palette
openscissors scoring style chamber --bars 4 --out trio-study
openscissors scoring sfx rain --seconds 6 --out rain.wav
```

## Waterline

A 32-second campus study cut from Shanghai Jiao Tong University's
[Aerial Footage of SJTU](https://global.sjtu.edu.cn/file/video). Three vertical
views enter on consecutive harp notes. The score returns to its opening motif
as the two boats give way to a single scull.

[The example](examples/waterline.py) builds a 1706 × 720 timeline at 30 fps,
writes the original piano and harp parts to JSON, MIDI and stereo WAV, then
reopens the saved project for its final render. It uses the built-in instruments,
card layers and compositor. No Node runtime, external instrument bank or
network service is needed during the edit.

After installing the package and FFmpeg, run from the repository root with
a local copy of the [source film](https://global.sjtu.edu.cn/storage/file/2023/06/3eabce8b81fea17698e5991660bfe229.mp4)
and a CJK serif font. Use a fresh output folder and keep the inputs in place
for subsequent edits. The example checks the source SHA-256 before cutting.

```bash
mkdir -p demo/waterline
cd demo/waterline
python ../../examples/waterline.py /path/to/aerial.mp4 /path/to/NotoSerifCJK-Regular.ttc
```

The output is `Waterline.mp4`. Open `project.osc.json` to revise the cut.
For the brush edition, run these commands in a fresh output directory instead.
The [original lettering](examples/waterline.svg) stays editable as vector paths.
Inkscape rasterizes it once. Both title shots reference that transparent image.
The English signature uses [Kaushan Script](https://github.com/google/fonts/tree/main/ofl/kaushanscript).

```bash
inkscape ../../examples/waterline.svg --export-filename=waterline.png
python ../../examples/waterline.py /path/to/aerial.mp4 /path/to/NotoSerifCJK-Regular.ttc \
  --lettering waterline.png --script-font /path/to/KaushanScript-Regular.ttf
```

The original film and fonts remain external to the repository.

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
openscissors preview preview.mp4 --range 15 75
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

The planner reports the hard-cut view in `video`, all contributing video
reads including transition handles in `layers`, and the audio reads in
`audio`. Read spans are relative to the requested window. Missing picture
becomes black and missing sound becomes silence. The default export is
H.264/AAC in an MP4 with even dimensions. Use trusted local projects.

## Agent entry points

```bash
openscissors schema
openscissors view timeline.html
openscissors inspect sheet cuts.png --range 0 4s
openscissors inspect listen microphone.wav --solo A1
openscissors inspect measure
openscissors components list
openscissors components show captions.bilingual --include schema,presets,skill
openscissors -p project.osc.json mcp
```

The last command starts a stdio server. Configure it as a local process in
an MCP client. Start with `discover`, then request the schema for one
operation. Inspection is optional throughout the workflow.

## Development

```bash
python -m pytest -q
```

The media tests synthesize sources and decode the resulting frames and audio.
The full suite needs FFmpeg, ffprobe, libass and a working font installation.
Timing, editing, storage and planning work without either executable.
