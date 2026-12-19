# Typed components and field ownership

This document freezes the first component package format (format version 1,
project `schema_version` 1, 2026-12-19). The engine, CLI and MCP server share
one project format and one edit path; components expand into ordinary
editable timeline records in a single store commit.

## Package layout

A bundled package lives under `src/openscissors/packages/<family>/<name>/`.
A local package can live under `<project-root>/.osc/components/` or any
directory passed to `Registry(search_paths=...)`.

```text
component.toml      declarative manifest (required)
params.py           pydantic Params model with units and bounds (required for builds)
build.py            build(context) -> Proposal (optional for static presets)
presets/*.json|toml editorial defaults, optional tokens and metadata
examples/*.json     small project, request and flat expected metadata
SKILL.md            editorial guidance, fallbacks and repairs
```

`component.toml` declares:

| Field | Meaning |
| --- | --- |
| `id`, `version` | Stable package ID and semantic version stored on each instance. |
| `title`, `summary`, `intents`, `selection` | Discovery text used by list/search/intent queries. |
| `builder`, `params` | Relative paths inside the package; path traversal is rejected. |
| `providers` | Optional analysis providers the component can request as tasks. |
| `presets` | Preset names; each needs a matching file under `presets/`. |
| `project_versions` | Compatible project schema versions (currently `[1]`). |
| `outputs`, `cost` | Human- and agent-readable output types and local cost notes. |
| `tokens` | Default built-in style tokens, flattened with dotted keys. |
| `skill` | Relative path to `SKILL.md`. |

Reading a manifest, listing packages, reading preset JSON/TOML, examples,
skills or project files never imports or executes package Python. `params.py`
is loaded only for schema generation or a build; `build.py` is loaded only
for an apply/update/reapply/reset. Static components omit `builder` and keep
operations, generated fields, tasks, hints and metadata declaratively in a
preset wrapper. Local directories are trusted only when a caller explicitly
builds them; archives, remote downloads and installers are not loaded.

## Builder contract

The builder receives an immutable `BuildContext` with the pinned project and
selection, resolved parameters (`context.params` typed model and
`context.params_dict`), resolved tokens, `context.inputs`, optional
`context.window`, `context.existing` instance, and helpers:

- `tracks(kind=..., role=...)`, `track(role_or_id, kind=...)`,
  `track_for_role(...)` resolve explicit track IDs and named roles.
- `clips(kind=..., tracks=..., selected_only=True)` returns selected track /
  clip pairs, respecting a selection range when present.
- `observations(kinds, tracks=..., track_ids=..., clip_ids=..., assets=...,
  observation_ids=..., occurrence=...)` maps source observations through
  clip rate maps into timeline frames with stale filtering and explicit
  ambiguity/occurrence errors.
- `token(name, default, *aliases)`, `own(path, value)`, `current(path)`,
  `original(path)`, `existing_paths()` and `existing_under(prefix)` implement
  field ownership and token lookup.

A builder returns a `Proposal` with:

- `operations`: ordinary operations (for example `Mixdown`, `Crossfade`,
  `RangeEdit`, `RetimeSegments`, `Visual`, `Captions`), all applied in one
  batch. An empty proposal is valid.
- `generated`: `OwnedField` records describing JSON paths the instance owns
  and their values.
- `tasks`: `TaskRequest` analysis/bake/measure requests with a content key or
  asset+provider, stream and options.
- `affected`: half-open timeline ranges for optional review.
- `hints`: advisory `InspectionHint` entries with a reason, optional
  commands/range/details and `fallback` flag. Hints never block editing.
- `metadata`: deterministic JSON summary stored on the instance.

`parameters` are validated by a strict pydantic `Record` model. Units are
documented in field descriptions/`json_schema_extra` and exported through the
JSON schema on demand. Non-finite values and invalid states are rejected at
the validation boundary.

## Selection resolution

`ComponentSelection` carries `sequence` (default `main`), explicit `tracks`,
`clips`, `assets`, optional half-open `range`, `roles`, `observations` and
`occurrences`. Unknown selection keys are accepted as shorthand roles, so
`{"voice": "voice", "music": "music"}` resolves to
`roles={"voice": "voice", "music": "music"}`. Duplicate IDs, invalid role
names and negative occurrence indices fail validation. Role targets can be
track IDs, clip IDs or asset IDs depending on the builder; unknown targets
raise an explicit error. Repeated occurrences of the same source observation
must be narrowed or identified with `occurrences` (`{"observation-id": index}`).

## Ownership and component actions

Owned paths are slash-separated JSON paths with list selectors by `id` or
`name`, for example:

```text
sequences/main/tracks/music/mix/gain_keys
sequences/main/tracks/V1/clips/right/transition
sequences/main/tracks/V1/clips/target-clip/picture/grade/exposure
sequences/main/styles/BilingualPrimary/color
sequences/main/cues/bilingual-w1.primary/text
```

Each `OwnedField` stores the generated `value`, the `original` value before
the component first wrote the path, and `existed`. A path is manual when its
current value differs from the stored generated value.

All actions validate the candidate project and commit atomically; a stale
`expected` revision fails without writing. A no-op reports `changed: false`
and preserves the revision.

| Action | Semantics |
| --- | --- |
| `apply` | Build a proposal, apply operations, record owned fields and metadata. |
| `update` | Rebuild an existing instance with new params, preset, tokens, inputs or selection; manual fields are retained unless reset. Stored params are the base when the preset is unchanged. |
| `reapply` | Rebuild the existing instance with its stored request, retaining manual fields. |
| `reset` | Regenerate owned fields. Optional reset paths accept exact paths, prefixes, `*` or `all`; `reset` with no paths regenerates every owned field. Manual values on those paths are replaced and reported in `reset`. |
| `detach` | Remove the instance record and ownership, keeping all ordinary generated clips, keys, cues and styles unchanged. |
| `delete` | Remove the instance and restore unmodified owned fields to their originals. Unmodified owned objects that did not exist before (for example generated cues, styles or sibling retime clips) are removed after reference checks. Modified fields, modified objects and styles still referenced by surviving cues, or clips still referenced by anchors, are preserved and reported in `preserved`. |

The merge report contains `updated` paths, `overrides` entries with `path`,
`current`, `generated`, `retained` (the previously stored generated value)
and `restored`, plus `reset`, removed objects, restored fields and preserved
entries. `inspect_instances` computes live overrides per field and marks
missing paths. Metadata from the builder describes the latest proposal; the
owned fields and project records remain authoritative when a manual override
is retained.

## Brand and style tokens

Token layers resolve from lowest to highest precedence:

1. package `component.toml` token defaults;
2. the selected preset's `tokens`;
3. brand pack tokens selected by `brand.pack` in `STUDIO.md`;
4. explicit `STUDIO.md` tokens in the project root;
5. instance token overrides stored on apply and updated by later edits.

See [SKILLS.md](SKILLS.md) for bundled brand packs, local `.osc/brands`
packs, workflow Skills and the `skills`/`brands` CLI and discover surfaces.

Tokens are flattened to dotted keys. Later layers win even when an earlier
layer defines the canonical key and a later layer defines an alias. Supported
`STUDIO.md` forms are front matter (simple YAML-like mappings), a JSON object,
TOML tables, or Markdown headings with `key: value` / `key = value` lines.
Inline backticks around values are unwrapped.

Canonical aliases for caption styling:

| Canonical key | Aliases in priority order |
| --- | --- |
| `caption.primary_color` | `color.caption`, `brand.primary`, `color.text`, `brand.text` |
| `caption.secondary_color` | `brand.secondary`, `color.caption`, `caption.primary_color`, `brand.primary`, `color.text` |
| `caption.outline_color` | `color.outline`, `brand.background`, `color.background` |
| `caption.primary_font` | `type.caption_font`, `type.font` |
| `caption.secondary_font` | `type.secondary_caption_font`, `type.caption_font`, `type.font` |

## Reference components

All six bundled components live under `src/openscissors/packages/` and carry
presets, an example project with expected metadata, and a `SKILL.md`.

| ID | Default behavior and owned records | Presets | Fallbacks and known limits |
| --- | --- | --- | --- |
| `audio.duck` | Builds a sample-timed gain-key envelope on the music track's `mix/gain_keys`: lead-in, linear attack, hold, release and gap bridging. Existing manual keys in the base track are retained and restored on delete. | `default`, `interview`, `gentle`, `strong` | Without speech/word observations, uses the clip span and requests a VAD task; clamps at timeline edges with hints. Explicit `speech_seconds` avoids the fallback. |
| `dialogue.tighten` | Computes eligible inter-sentence gaps and emits one linked `RangeEdit(mode="extract")` across selected tracks with retained handles and room-tone metadata. | `default`, `interview`, `tight`, `gentle` | Keeps speaker handoffs, laughter, breaths, marked pauses and protected ranges by default; any protection later than a proposed cut skips extraction because ripple would move pinned frames. Without speech observations uses clip spans and requests VAD. The emitted `RangeEdit` is a destructive ordinary timeline edit: actions manage the instance record, while undo (not delete) restores extracted frames. |
| `dissolve.motion` | Places a centered linear-light dissolve `Transition` on each incoming clip's `transition`, leaving cut timing and master audio unchanged. | `default`, `six-frame`, `soft`, `quick` | Picks the longest handle-feasible length up to the request and explains shorter suggestions; `allow_shorter=false` skips with a suggested update; skips transitions overlapping protected ranges; reports no-cuts fallback. |
| `motion.ramp` | Fits a piecewise-linear speed curve on beat anchors and emits `RetimeSegments` with editable sibling segment clips plus an exact discrete source-time integration. Preserves source extent or output length. | `default`, `source-extent`, `output-length`, `dramatic` | Missing beats use evenly spaced knots with a beat-grid task hint; output-length requests are scaled to available source with a fit hint; ripple shifts following clips and owns their new spans for delete restore. Requires forward playback; audio uses the existing pitch-preserving atempo path. |
| `color.match` | Decodes sampled native or media frames at full sRGB display space, computes exposure, neutral RGB gain and saturation against a reference patch, and writes independent `picture/grade/exposure`, `gain` and `saturation` fields per target clip. | `default`, `exposure-only`, `balance-only`, `gentle` | Rejects all-excluded crops with a clear error; clamps are reported with a review hint; supports `reference`/`target`/`targets` roles or inputs, normalized regions, separate temporal ranges, and records source transform metadata. |
| `captions.bilingual` | Groups word observations into phrases, protects names/numbers/units, measures glyph widths, wraps lines, and emits primary/secondary `Cue` records with `CueWord` source links plus two independent `Style` records. | `default`, `compact`, `lecture`, `punchy` | Missing translations produce primary-only cues with a fallback hint; speech-only input falls back to phrase cues without word links and requests word timestamps; no observations returns an empty proposal with tasks; missing fonts or missing glyph coverage select installed fallbacks or report missing characters; line overflow, reading speed and overlapping language blocks are advisory review hints; existing style name collisions and dangling renamed-style references are rejected. |

Captions measure installed fonts through fontconfig and Pillow/fontTools.
Coverage fallback selects the first installed face covering missing code
points, so the exact fallback family depends on the host installation.
Line breaking is measured per glyph run without full complex-script shaping.

## CLI and MCP surfaces

CLI:

```bash
openscissors components list [search] [--intent INTENT]
openscissors components show ID [--include schema,presets,examples,skill,cost]
openscissors components schema ID
openscissors components skill ID
openscissors components apply [COMPONENT] --instance NAME \
  --preset P --selection JSON --params JSON --tokens JSON --inputs JSON \
  [--track V1 --clip C1 --role NAME=VALUE --range START END] [--expected N] [--dry-run]
openscissors components update|reapply INSTANCE [options]
openscissors components reset INSTANCE [PATH ...] [--reset PATH ...]
openscissors components detach INSTANCE
openscissors components delete INSTANCE
```

Selection JSON or individual flags (`--track/--clip/--asset/--role/
--observation/--occurrence/--range/--sequence`) feed the same
`ComponentEdit`. Errors are JSON on stderr with exit 1; `--expected` returns
`revision_conflict`.

The six MCP tools remain `discover`, `query`, `edit`, `inspect`, `render`,
`jobs`. `discover` lists components by intent or returns one component's
schema, presets, examples, Skill and cost on demand. `query` adds
`components`, `instances` (including live overrides) and `handles` (exact
source handle availability). `edit` accepts component fields, actions and
`dry_run` through the same `ComponentEdit` path, validates paths with the same
scope guard and commits one revision. No MCP tool is added per component.

## Verification and held-out footage

Automated coverage lives in:

- `tests/test_components.py`: declarative discovery/no code execution, local
  packages, static presets, path guards, `STUDIO.md` parsing, selection
  validation, proposal/task/hint models, source handle availability.
- `tests/test_component_packages.py`: all six examples and expected metadata,
  every preset schema, ownership flows (reapply/update/reset/detach/delete,
  modified-object and style-reference preservation), fallbacks, clamps, missing
  translations, media decode and multi-target matching.
- `tests/test_component_surfaces.py`: CLI and real stdio MCP discovery,
  dry-run, expected-revision conflicts, ownership flows, handles and error
  handling.
- `tests/test_component_core_edits.py`: linear-light transition blending and
  `RetimeSegments` replacement, ripple, property preservation and validation.

The bundled examples and tests use deterministic synthetic projects and
synthetic media. A held-out real-footage editorial comparison for each
component is not collected in this repository and is recorded separately
when measured; no real-media superiority or quality claim is made here.
