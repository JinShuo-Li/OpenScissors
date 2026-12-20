# Tuning workbench

`openscissors.tune` and the `tune` CLI expose a development namespace for
reproducible component tuning. Ordinary editing never requires tuning or a
review gate; the workbench reuses the same `Store`, planner, renderer,
inspection, compare viewer and project records as the rest of the engine.

## Case files

A case lives under `<project>/.osc/tune/cases/<case-id>/` (override with
`--cases-dir` or `cases_dir=`). Creating a case snapshots:

- `snapshot.osc.json`: the active project as an editable `Store` document.
- `reference.osc.json` / `manual.osc.json`: optional resolved variant specs.
- `case.json`: normalized component request, selection, intent, material,
  source-session, optional speaker and editor labels, protected paths,
  selection window, source manifest and per-asset SHA-256 fingerprints.
  `--speaker` is optional on `case`, `record` and `report`; reports group by
  material × shoot × speaker × editor for calibration evidence. See
  [RUSHES.md](RUSHES.md) for a full calibration run with preserved
  disagreements, synthetic-media limitations and a real preset promotion with
  rollback history.

Open a snapshot or winning project with the usual `-p` flag to revise it
manually. The case request is validated against the component registry before
the snapshot is written; an existing case is never overwritten.

## Commands

All commands print deterministic JSON and accept `--cases-dir`.

```sh
openscissors tune case CASE_ID COMPONENT --clip CLIP \
  --intent "Explain the editorial goal" --material M1 --editor alice \
  --reference current --manual branch:manual --protected voice
openscissors tune sweep CASE_ID --id SWEEP \
  --grid '{"reduction_db":[5,8,11],"release_ms":[300,600,900]}'
openscissors tune compare CASE_ID review.html default candidate-01 \
  --sweep SWEEP --blind --seed 3
openscissors tune record CASE_ID --comparison review.json --choice b \
  --reason "clearer consonants" --manual-diff '{"reduction_db":9}' \
  --correction-seconds 42.5
openscissors tune report CASE_ID
openscissors tune promote CASE_ID --preset interview-tuned --decision 1 \
  --description "Interview ducking" --use-condition "Quiet single-speaker interiors" \
  --fallback "Use the previous preset when speech overlaps" --fallback-preset interview
```

### `tune case`

`case` snapshots the project and resolves optional reference/manual variants
from the source store (`current`, `branch:NAME`, `rev:N` or a branch name). It
records exact source fingerprints and the source manifest, selection and
protected objects so later sweeps and decisions can be reproduced or audited.
Missing or moved media is reported in the manifest rather than concealed.

### `tune sweep`

`--grid` maps parameter names to value lists and expands their Cartesian
product; `--settings` accepts explicit override objects instead. Every setting
is planned against the case snapshot without mutating it. Effective resolved
parameter dictionaries are deduplicated, keeping the first candidate and
reporting skipped duplicates under `deduplicated`.

Each variant is written as its own editable `Store` file under
`sweeps/<sweep-id>/variants/`. The viewport covers the union of planned
affected spans and selection range expanded by `--context-seconds` (two seconds
per side by default), clamped to the sequence. Previews render only that
window, with cache hit/miss statistics and elapsed preview cost. The default
request, the editorial reference snapshot and the optional manual variant are
always included. Pass `--no-render-previews` to plan without encoding media.

### `tune compare`

`compare` resolves variants as `snapshot`, `reference`, `manual`,
`sweep:<sweep-id>/<variant>`, or a bare sweep variant with `--sweep`. It reuses
the synchronized A/B viewer with blind ordering, frame stepping, loops, wipe,
monitor solo and monitor-only loudness matching. Alongside the HTML page it
writes `<output>.json` with the actual variant mapping, window, costs and
tuning overlays keyed by displayed slot:

- audio waveform RMS envelopes decoded from each rendered preview;
- source-time plots sampled through each clip's exact rate map;
- scopes produced by the existing `inspect scopes` path;
- subtitle cue bounds estimated from the project's font file when resolvable,
  otherwise proportional glyph estimates, marked `measured: false`.

The page labels overlays as Variant 1/2 and keeps variant names hidden when
`--blind` is active.

### `tune record`

Records `a`, `b`, `tie` or `reject_both` with reason, explicit manual
parameter diff, parameter difference between the variants, active correction
seconds, material/session/editor metadata and preview cost. A winning project
is copied to `winners/decision-<index>.osc.json` so it stays directly editable.
A tie or rejection stores no winning project.

### `tune report`

Aggregates `decisions.json` across a case or the whole cases directory, grouped
by material, source session and editor. Each group and the overall summary
reports decision/comparison counts, choice and discard rates with standard
error, median and 90th-percentile correction time with a deterministic
bootstrap 95% median interval, preview cost totals/median, regressions
(rejections or tuned candidates losing to a default/reference/manual variant)
and individual decision rows. Filters: `--material`, `--source-session`,
`--editor`.

### `tune promote`

Promotes the latest or selected winning decision into a package preset. The
default target is the project-local override package
`.osc/components/<family>/<name>/`, copied from the resolved package when it
does not exist; `--package-dir` selects another package directory. Promotion:

- validates the winning parameters with the component's typed `Params` model;
- writes `presets/<name>.json` with versioned parameters, tokens, parameter
  units/constraints extracted from the JSON schema, use conditions, fallback
  preset/condition, generated example descriptor, change summary and rollback
  block;
- archives any preceding preset under `presets/.history/` and bumps the
  component manifest patch version for rollback;
- writes `presets/<name>.changes.json` and
  `examples/tune-<name>.json` (snapshot project, request and expected scalar
  metadata);
- updates and validates `component.toml` through the same manifest loader used
  at runtime.

Ties and rejections cannot be promoted. Existing local overrides shadow the
bundled component with the same ID and are discovered by the ordinary
registry, CLI and MCP component surfaces.

## Evidence and limits

`tests/test_tune.py` exercises the complete case → sweep → compare → record →
report → promote path on deterministic media fixtures, including blind hidden
labels, overlay outputs, deduplicated grids, rejection/regression reporting and
rollback history. Real-footage tuning benchmarks remain editorial work and are
labelled separately when recorded; this workbench does not claim quality
improvements without those records.
