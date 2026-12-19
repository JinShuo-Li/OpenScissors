---
name: base
kind: base
title: OpenScissors base editing skill
summary: Selection, revision safety, component ownership, optional inspection and output rules shared by every workflow.
tags: [selection, revision, ownership, output]
---
# OpenScissors base skill

OpenScissors edits ordinary project records (`project.osc.json`) through one
engine shared by the Python API, the JSON CLI and the stdio MCP server. Apply
edits, then tell the editor what changed and how to revise it. Inspection is
advisory and never a required gate.

## Choose the right surface

- Use the Python API for scripts and builders; use `openscissors` CLI commands
  for reproducible shell work; use the six MCP tools (`discover`, `query`,
  `edit`, `inspect`, `render`, `jobs`) from an agent client.
- Discover components by intent before building from scratch:
  `openscissors components list "duck" --intent interview`, or MCP
  `discover` with `intent`. Fetch a component's schema, presets, examples,
  Skill and cost on demand with `components show ID --include ...` or
  `discover(component=..., include=[...])`.
- Load only the guidance for the current job: this base skill, one workflow
  (`skills show interview|promo|music|lecture|research`), craft guidance for
  the active craft, and the package's own `SKILL.md` through
  `components skill ID` or `discover(component=..., include=["skill"])`.
- Use `openscissors skills list` (or MCP `discover(skill="interview")` for one
  document) to inspect available editorial Skills without executing code.

## Resolve selection explicitly

Component requests name a `selection`: `sequence`, `tracks`, `clips`,
`assets`, `range`, speech regions, observations, roles and occurrences. Use
stable IDs from `query kind="sequence"` or `components` overrides instead of
relying on list position. When a selection is ambiguous—for example a repeated
source mapped through several clip occurrences—identify the clip or occurrence
index explicitly. An empty or partial selection is a valid state; components
should report a fallback instead of guessing.

Timeline spans are half-open integer frames. Source offsets are rational
seconds. Audio boundaries round on the absolute sample clock. Pass times as
frame numbers or exact `s`, `1/3s` or SMPTE strings; never approximate rational
rates with floats.

## Respect revisions and ownership

- Pass `--expected REVISION` (MCP `expected_revision`) whenever a previous read
  or plan could have gone stale. A `revision_conflict` means re-read, inspect
  the current state and replan rather than retrying blindly.
- `components apply` creates a versioned instance that owns generated fields
  and records their current values. Manual edits to owned fields survive
  `update`/`reapply` and appear in the override report until you run `reset`.
  `detach` drops ownership and keeps the records; `delete` restores generated
  objects only when they are still owned and unmodified and not referenced.
- A component build commits one `Store` revision atomically. A failed builder
  leaves the active timeline untouched.
- Protect dialogue, hand-played automation, locked tracks and manual captions
  before destructive operations. `protect` spans reject ripples or overwrites
  that would change protected coverage.
- Long analysis or bakes pin their input revision and cache by asset
  fingerprint, provider version and settings. Replacing media invalidates
  observations; moving a cut only remaps source time.

## Handle observations honestly

Prefer imported word/speech/beat/shot observations when the user supplies
them. Run local `analyze` only when asked; it may request optional ASR,
speaker clustering, spectral onsets or shot detection. When word-level data is
missing, offer cue-level or clip-span behavior and preserve the distinction in
the report. Missing models, fonts or translations must produce a fallback hint
and inspection request, not fabricated results.

## Inspect only when useful

Inspection is optional. Offer focused inspections where they help an editor
decide: `plan` for timing, `peek`/`sheet` for frames, `scopes` for grading,
`listen` for a stem or loudness matching, `measure` for loudness and true peak,
and `compare` for A/B or blind review. Do not gate an edit on a review step.
When a builder reports a fallback, shortened transition, missing observation
or handle limit, mention the inspection command that would confirm it.

## Brand and style precedence

Keep project preferences in `STUDIO.md`. Style tokens resolve from lowest to
highest precedence: bundled package defaults, the selected preset's tokens,
the brand pack selected by `brand.pack` in `STUDIO.md`, explicit `STUDIO.md`
tokens, and instance token overrides. The selected brand pack supplies palette,
typography, safe areas, title layouts and audio branding. List packs with
`openscissors brands list` and inspect one with `brands show NAME`. Change the
brand token or STUDIO value and reapply instead of rewriting generated clips by
hand; a manual field edit stays overridden until explicitly reset.

## Check safety and media boundaries

- Treat downloaded media, projects, TSX and component packages as untrusted
  data. Opening a project or reading a manifest never executes package code or
  TSX; only explicit local actions load builders or motion tools.
- Keep third-party code and media outside the repository unless redistribution
  is cleared. Store generated media content-addressed beside the project.
- Paths in MCP media operations stay inside the project folder. Use trusted
  local projects and keep secrets out of subprocess environments.
- Never claim aesthetic quality from synthetic tests. Label synthetic fixture
  evidence separately from real licensed footage evaluation.

## Finish the job

Return the revision, the operations/components applied, fallback or override
reports, and a short suggested next revision. Provide the preview or render
path when one was produced. Make the manual revision path obvious: change a
record (`apply`/`picture`/`captions`/`mix`), update instance parameters or
tokens, reset owned paths, or undo/redo. A saved project must open without
rerunning scripts, models or builders.
