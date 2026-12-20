# Portable handoff, offline preflight and release evidence

This document records the R8 handoff implementation and its measured evidence:
a portable manifest, offline preflight, explicit per-dependency policy
(`include`, `reference`, `freeze`), checksum-aware relink, license-notice
preservation, a single rebuild recipe, archives with Unicode/space paths,
an isolated installed-wheel check, an independent NLE exchange loss-report
audit, limited preview rendering and a full machine-move revision workflow.

The implementation lives in
[`src/openscissors/handoff.py`](../src/openscissors/handoff.py) without changing
existing project records, the render pipeline or the six MCP tool names. The
example fixture is [`examples/handoff.py`](../examples/handoff.py); tests are
[`tests/test_handoff.py`](../tests/test_handoff.py) and
[`tests/test_portable_release.py`](../tests/test_portable_release.py).

## Public API and CLI

Python functions return JSON-ready dictionaries (no local absolute paths in
manifest or bundle output unless a caller explicitly relinks a project to an
outside path):

| API | Purpose |
| --- | --- |
| `engine_info()` | Exact engine/library versions without host identifiers (`openscissors`, schema versions, Python, pydantic, av, numpy, pillow) |
| `detect_tools(required=..., extra_required=...)` | Detects required/optional tools (`ffmpeg`, `ffprobe`, `node`, `npm`, `bwrap`, `unshare`, `fluidsynth`, `sfizz`) with versions; never stores executable paths |
| `create_handoff_manifest(project, root, *, sequence, selection, name, policies, default_policy, dependencies, licenses, allow_missing, allow_non_redistributable, freeze_provider, verify_sources, tools, output)` | Builds a validated `openscissors.handoff/1` manifest without copying media |
| `write_handoff_manifest(manifest, output, *, overwrite=False)` | Validates, rejects non-finite values, checks path portability and writes atomically; refuses overwrite by default |
| `create_handoff_package(project, root, output, ...)` | Builds a directory or `zip`/`tar`/`tar.gz`/`tgz` bundle with copied/frozen dependencies, project rewrite, `NOTICE.txt`, optional preview, rebuild recipe and checksums |
| `verify_handoff(bundle, *, check_unlisted=True)` | Verifies manifest/files/checksums/project/notice/recipe/preview and bundled or reference dependency digests; reports `ok` (integrity) and `ready` (required dependencies available) |
| `preflight_handoff(target, *, root=None, search_roots=(), resolve=None, check_tools=True, strict_engine=False, check_unlisted=True)` | Offline preflight for a manifest dict, manifest JSON file, package directory or archive: blockers, warnings, dependency resolution, tools and engine compatibility |
| `relink_handoff(bundle, mappings=None, *, resolve=None, search_roots=(), write=True, relative=True, copy=False, replace=False, require_online=False)` | Checksum-aware relink/preflight; resolves moved or renamed files by explicit map, project path, portable path, content hash/size search, or relative paths; `--copy` turns reference deps into content-addressed bundled bytes; `--replace` accepts changed bytes explicitly |
| `reseal_handoff(bundle)` | Refreshes project checksum/revision, selection revision, preview checksum, file list and `checksums.sha256` after an ordinary edit |
| `edit_handoff_project(bundle, *operations, expected=None)` | Applies the shared edit engine (`Store.commit`) to a package project, removes the empty lock file and reseals |
| `exchange_loss_audit(project, *, sequence="main", formats=("edl","fcpxml","otio"), include_extensions=False)` | Exports formats and independently validates content structure plus the `openscissors.loss-report/1` report, checking expected loss codes and extension presence; records external editor/OpenTimelineIO limitations |
| `add_commands(commands)` / `execute(store, args)` | Optional argparse integration for the shared CLI (`handoff manifest|package|verify|preflight|relink|reseal|edit|audit-exchange`) |
| `python -m openscissors.handoff verify|preflight|reseal|relink ...` | Standalone module CLI used by `rebuild.sh` and usable without CLI wiring |

## Manifest format (`openscissors.handoff/1`)

Top-level fields:

| Field | Meaning |
| --- | --- |
| `format`, `layout`, `revision`, `sequence`, `name` | Format identifier, `manifest` or `bundle`, project revision, sequence ID, optional name |
| `clock` | Sequence clock: `sequence`, exact rational `fps`, `sample_rate`, `width`, `height`, `duration_frames` |
| `selection` | Optional half-open selection window or `null` |
| `engine` | Exact OpenScissors/package versions from `engine_info()` |
| `tools` | Detected required/optional tools with `found` and `version` only |
| `dependencies` | Sorted dependency records (see below) |
| `effects` | Engine/built-in effect catalog plus `used` effect tags and component usage |
| `licenses` | `openscissors.license-notices/1`: deduplicated notices with verbatim license texts, `redistributable` flags and dependent IDs |
| `preview` | Preview policy (`redistributable-only`), `permitted`, `reason`, window/frames, file digest/size when rendered |
| `project` | Project file name, SHA-256, size, revision and schema version when bundled |
| `rebuild` | `openscissors.rebuild-recipe/1` recipe and script names, digests, steps and outputs |
| `notice` | `NOTICE.txt` file name, SHA-256 and size |
| `files` | Every bundled file with size and SHA-256 (excluding `handoff.json` and `checksums.sha256`) |
| `warnings` | Non-blocking advisories (optional dependency missing, reference missing, redistribution override, component unavailable) |

Each dependency contains `id`, `kind`, `label`, `policy`, `required`,
`embedded`, `online`, `redistributable`, `license`, portable `path` (relative
to the source root or logical `external/<slug>/<basename>` when outside the
root; never an absolute host path), `bundle_path` (content-addressed path in
the bundle), `outside_root`, `sha256`, `size`, optional directory `files`,
`frozen`, `frozen_sha256`, `owners`, `origin`, `metadata` and
`redistribution_override`.

Dependency kinds cover `media`, `source_art`, `proxy`, `composition`,
`embedded_asset`, `font`, `lut`, `component`, `sound_bank`, `frozen_audio` and
caller-declared external kinds. Components are discovered from bundled
`openscissors/packages` and local `.osc/components`; local component files are
shipped inside the bundle and never executed by opening or verifying a manifest.

### Explicit policies

`policies` maps a dependency ID or kind (and `"default"`) to one of:

| Policy | Behavior |
| --- | --- |
| `include` | Copy the original bytes into the content-addressed bundle; checksum recorded in `sha256` |
| `reference` | Keep a portable path reference; not copied; relink/preflight resolves and checks it against `sha256` |
| `freeze` | Bundle a playable/frozen artifact (`frozen_path` or `freeze_provider(dep, location)` for a sound bank, otherwise a snapshot); original checksum in `sha256`, frozen checksum in `frozen_sha256` |

A dependency marked `redistributable: false` may be `reference`d but is refused
for `include`/`freeze` unless `allow_non_redistributable=True` is passed; an
override is recorded on the dependency and produces a
`redistribution_override` warning.

The preview is permitted only when requested and every non-embedded dependency
is bundled/frozen (`include`/`freeze`), redistributable and online. If any
dependency is reference-only or non-redistributable, `preview.permitted` is
`false`, `preview.file` is `null` and `preview.reason` names the blockers.

## Package layout

A bundle directory contains:

```text
handoff.json                  manifest (validated)
checksums.sha256              digest list for manifest files + handoff.json
project.osc.json              standalone Store document (no script/model rerun)
selection.json                optional selection window snapshot
NOTICE.txt                    deterministic license notices (verbatim texts)
preview/preview.mp4           only when preview is permitted and requested
rebuild.json                  single rebuild recipe (preflight + render steps)
rebuild.sh                    POSIX executable wrapper for the recipe
dependencies/sha256/aa/<digest><ext>   copied/frozen file dependency
dependencies/trees/aa/<digest>/...     copied directory dependency (components)
.osc/components/...           local components when present
```

`rebuild.sh` runs the offline preflight (`python -m openscissors.handoff
preflight .`) and then renders `project.osc.json` to the requested output path
using `OPENSCISSORS`/`PYTHON` overrides; it protects existing outputs through
the normal renderer overwrite rules. When a selection window is supplied, the
rebuild command passes `--range` and the recipe `outputs[].frames` reports the
selected frame count rather than the full sequence duration. Archives contain the same files with
deterministic timestamps/order and preserve the executable bit on `rebuild.sh`.

## Verification and preflight behavior

`verify_handoff` checks manifest portability, every listed file digest, the
`checksums.sha256` file, project schema, notice digest and every license text
substring, rebuild recipe/script digests, preview digest and bundled dependency
digests. Reference dependencies are resolved reader-side without modifying the
package and reported as `verified`, `changed` or `reference`; `ready` requires
all required dependencies to be available. `check_unlisted=True` reports extra
files (runtime output or cache) as blockers; use the package on a pristine tree
or pass `check_unlisted=False` after local renders.

`preflight_handoff` never executes downloaded code or builders. It validates
JSON strictly (rejecting `NaN`/`Infinity`), blocks local-path disclosures,
resolves dependencies in this order:

1. explicit `resolve` map entries by dependency ID, bundle path, path or basename;
2. bundled `bundle_path` inside the package root (checked against `frozen_sha256`/`sha256`);
3. project path mappings applied through bundle mappings/owner paths;
4. portable `path` relative to the base directory (absolute values are skipped);
5. project owner paths and mapping rewrites;
6. `search_roots` indexed by matching file size and content SHA-256 (then basename);
7. failure with `dependency_missing` (required) or a warning (optional/reference).

`relink_handoff` uses the same resolution order plus explicit `mappings`,
reports per-dependency status (`verified`, `relinked`, `replaced`, `copied`,
`unresolved`, `changed`, `missing`, `embedded`), refuses required unresolved
dependencies with `require_online=True`, rewrites project asset/proxy/motion/
font/LUT paths and asset fingerprints only when verified, preserves
`NOTICE.txt`, and updates `handoff.json`/`checksums.sha256` atomically.
`copy=True` converts reference dependencies to bundled `include` entries using
content-addressed copies; `replace=True` explicitly accepts changed content and
records old/new digests. For bundled `include`/`freeze` dependencies,
`replace=True` also atomically writes replacement bytes to the content-addressed
bundle copy, updates the manifest `bundle_path`/`files`/checksums and project
paths/fingerprints, and removes superseded unreferenced artifacts so a following
verify stays clean. `write=False` returns a prospective report.

### Safety and privacy guarantees

- Manifest dependency paths, including nested `dependencies[].files[].path`
  entries, are validated as safe relative paths; absolute values are reported as
  `local_path_disclosure` blockers rather than silently accepted, and unsafe
  dependency paths become structured blockers rather than raw exceptions during
  verification or preflight. Manifest serialization checks that the source root
  string is absent.
- Outside-root assets and resources are represented as logical
  `external/<slug>/<basename>` paths, never as host absolute paths.
- Metadata path-like keys (for example `source_path`, `file`, `dir`) are checked
  for absolute disclosures.
- Output paths are guarded against overwriting existing directories/files unless
  `overwrite=True`; package output equal to the project root, any ancestor
  directory containing the project root, or any path whose replacement would
  delete the source tree is refused with `ValueError` before mutation.
- Archive extraction rejects traversal, absolute paths, symlinks/hardlinks,
  duplicate members, encrypted members and size/count limit violations.
- Non-finite floats, invalid policy names, duplicate dependency IDs, invalid
  checksums and unsafe paths are rejected at validation boundaries.

## Independent NLE exchange loss-report audit

`exchange_loss_audit` generates EDL, FCPXML and OTIO content, validates each
format's structure independently (CMX3600 event layout, FCPXML XML
resources/spine references, OTIO JSON schema/rates), validates the
`openscissors.loss-report/1` report (counts, counts-by-category/severity,
duplicates, details and `preserved_by_extension` consistency), verifies
extension presence matches the requested flag and checks that expected feature
loss codes (`captions.unsupported`, `nested.sequence`, `embedded.asset`) are
present. It reports whether NLE binaries or the OpenTimelineIO package are
installed; absence is recorded as an explicit limitation rather than hidden.

For the example fixture the standard (no-extension) audit produced valid loss
reports:

| Format | Losses | Codes |
| --- | --- | --- |
| EDL | 9 | `asset.still`, `caption.style`, `captions.unsupported`, `effect.picture`, `embedded.asset`, `layer.unsupported`, `marker.unsupported`, `sequence.resolution`, `sequence.sample_rate` |
| FCPXML | 5 | `caption.style`, `captions.unsupported`, `effect.picture`, `embedded.asset`, `layer.compositing` |
| OTIO | 7 | `caption.style`, `captions.unsupported`, `effect.picture`, `embedded.asset`, `layer.compositing`, `sequence.canvas`, `sequence.sample_rate` |

The extension-carrying audit was also structurally valid for all three formats.

## Installed release check

`tests/test_portable_release.py` builds a deterministic `py3-none-any` wheel
with `packaging.build_wheel` into two separate directories whose names include
spaces and Unicode, compares wheel SHA-256 (identical across output paths),
extracts it into a new directory with spaces/Unicode outside the source tree,
and checks:

- wheel RECORD integrity, tags, metadata name/version and presence of
  `openscissors/handoff.py` and package data;
- `packaging.smoke_verify` import origin is inside the extracted tree, not the
  source checkout, plus CLI schema discovery;
- importing `openscissors.handoff` resolves inside the installed tree and
  `importlib.metadata.version("openscissors")` / `engine_info()` report the
  built version (`9.9.9` in the test);
- a short real render from the installed copy via
  `python -m openscissors -p project.osc.json render ... --sequence main
  --no-segmented` produces a probe-verified 32x24 12 fps output;
- CLI schema discovery works in the same isolated environment.

The example performs the same wheel build/smoke check at version
`0.1.0.dev0` (537 files, including `handoff.py`) and runs a 6-frame CLI render
from the extracted wheel tree (return code 0, 160x90, 30 fps, 6419 bytes).

Package-data/packaging review: `handoff.py` is a normal Python module, so both
the stdlib wheel builder (`packaging.build_wheel`) and setuptools include it
automatically; `pyproject.toml` package-data needs no change for this module.
`packaging.REQUIRED_CORE_FILES` does not list `handoff.py` yet; adding it there
is an optional integrator change for completeness enforcement.

## Measured evidence (synthetic fixture)

Recorded on Linux/WSL2, 2026-12-20, running
`python examples/handoff.py /tmp/osc-handoff-example-Aka4Pn/run 发布`:

- Hardware: `Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.39`,
  x86_64, 16 CPUs, 25,201,328,128 bytes RAM; Python 3.12.3; OpenScissors
  `0.1.0.dev0`; pydantic 2.14.4, av 19.1.0, numpy 2.5.5, pillow 13.0.0.
- Tools: FFmpeg/FFprobe 6.1.1-3ubuntu5 (required, found), Node v24.18.1,
  npm 11.16.0, bwrap 0.9.0, unshare 2.39.3; fluidsynth and sfizz absent
  (optional); no NLE binary; no OpenTimelineIO; no pip.
- Fixture: synthetic 160x90 30 fps film with 48 kHz audio, 96x64 24 fps and
  30000/1001 fps charts, frozen WAV score, PNG panel, synthetic TrueType font,
  2x2x2 LUT, SVG mark, SFZ sound-bank source and license notices. All media is
  generated locally; no third-party media is present.
- Because synthetic MKV inputs are regenerated per run, per-run file digests are
  run-specific evidence; deterministic package construction for identical
  inputs is verified in `tests/test_handoff.py` (two builds produce identical
  manifests, file bytes and checksum lists).

Timings (seconds, one run):

| Step | Seconds |
| --- | --- |
| generate studio media/font/art | 0.2438 |
| manifest build | 0.1833 |
| manifest offline preflight | 0.1676 |
| review package (reference policies) | 0.2722 |
| review verify + preflight | 0.0135 |
| distribution package (preview rendered) | 0.4945 |
| distribution verify + preflight | 0.0162 |
| distribution archive + zip build | 0.3854 |
| archive extract + verify | 0.0365 |
| wheel build + extract + smoke | 1.4094 |
| installed CLI 6-frame render | 0.5824 |
| exchange loss audits (standard + extensions) | 0.2661 |
| mixed-rate long timeline checks | 0.6309 |
| mixed-rate window render | 0.0774 |
| vertical 540x960 render | 0.1489 |
| moved package preflight + verify | 0.0112 |
| relink search + verify + preflight | 0.0880 |
| before-revision window render | 0.0784 |
| Store edit + reseal checks | 0.0845 |
| after-revision window render | 0.0683 |
| final full render | 0.1111 |
| final verify | 0.0123 |
| **total** | **6.1467** |

End-to-end results:

- Manifest: `openscissors.handoff/1`, layout `manifest`, 36-frame 30 fps
  160x90 48 kHz sequence, 9 dependencies (film/font `reference`; bank/frozen
  score `freeze`; art/panel/score/embedded/LUT `include`), 4 license notices,
  effects used `captions`, `cards`, `picture.lut`; offline preflight `ok=true`.
- Review package: 9 files, 479,623 bytes, integrity `ok=true`, `ready=false`;
  preflight `ok=false` with `dependency_missing` for `asset:film` and
  `font:fonts/OpenScissorsTest.ttf`; preview refused with reason naming both
  reference-only dependencies.
- Distribution package: 12 files, 1,454,358 bytes, `ok=true`, `ready=true`,
  preflight `ok=true`; preview permitted: 6 frames, 6,429 bytes (17.2% of the
  36-frame 37,425-byte final film); archive: 14 files, 519,033 bytes,
  `ok=true`, `ready=true`; archive extracted into `installed package 安装`:
  14 files, `ok=true`, `ready=true`, preflight `ok=true`.
- Installed wheel release: 1,355,820 bytes, 537 files, includes `handoff.py`;
  smoke import inside installed tree, CLI schema ok, installed CLI render
  6,419 bytes at 160x90 30 fps.
- Mixed-rate long timeline: `cut24` (24 fps), `cut30` (30 fps) and `cutntsc`
  (30000/1001 fps) each 18,000 frames / 150 contiguous clips; source bounds
  verified (max 5.0 s, 4.0 s, 4.004 s); manifests and offline preflight ok;
  windowed `cutntsc` render at frames [17996, 18000) produced 4,251 bytes,
  0.133 s, 96x64 at 30000/1001 fps.
- Vertical export: 540x960, 24 fps, 8 frames / 0.333 s, 5,929 bytes, video
  stream probe verified.
- Machine move to `machine two 机器二/delivered handoff 交付` after removing
  the original studio (including original font and bank): frozen bank/score
  stayed `verified`; film/font reported `missing`; relink found both in search
  libraries with checksum verification; manifest did not disclose library or
  work paths; `NOTICE.txt` bytes unchanged (SHA-256 recorded in the report;
  4 notices); post-relink `ok=true`, `ready=true`, preflight `ok=true`.
- Ordinary `Store` edit changed the closing credit to
  `Closing credit — Revised 2026` (revision 0 → 1), `reseal_handoff` refreshed
  the manifest/checksums; verify/preflight stayed `ok=true` and notices were
  preserved. Before/after window render SHA-256 changed; final 36-frame render
  produced 37,425 bytes, 160x90 30 fps, video+audio streams, probe verified.
- Full `handoff-report.json` with tool/probe details, per-run hashes, commands,
  known losses and exceptions is written into the work directory.

## Known losses and remaining exceptions

Known losses/behaviors:

- Exchange exports are lossy where target formats lack captions, embedded
  cards/solids, layered compositing or exact canvas/sample-rate metadata; the
  per-format loss reports above list each code and severity.
- Archive bundles are verified read-only; relink/edit/reseal require extracting
  them first.
- Reference-only or non-redistributable dependencies omit the package preview
  and require relink/storage next to the package before offline rendering.
- Rendering inside a package writes runtime cache entries (`.osc/frames`,
  `.osc/active`); clean them before resealing or use `check_unlisted=False` for
  post-render verification. Strict unlisted-file checks target pristine
  packages.
- Frozen sound-bank artifacts are a playable frozen audio snapshot, not a
  re-audition of the original bank; real instrument/bank playback was not
  exercised (`fluidsynth`/`sfizz` absent).
- The fixture is tiny synthetic media; timings and sizes are not real-media
  benchmarks.

Remaining external exceptions (recorded by the example):

- No NLE binary (Kdenlive, Shotcut, Resolve, melt, Blender) is installed;
  exchange validation used the independent structural validator, not an editor
  import.
- OpenTimelineIO Python package is not installed; OTIO JSON was validated by
  independent schema checks.
- Optional `fluidsynth` and `sfizz` are not installed.
- No pip/network dependency installation was available: the installed-release
  check builds a deterministic pure-Python wheel, extracts it into a new
  directory with spaces/Unicode, validates RECORD/smoke import/CLI origin and
  renders from that isolated tree. A fresh-venv dependency resolution remains
  an external environment step.
- Only Linux/WSL2 was exercised; Windows and macOS runtime behavior is not
  claimed.

## Verification commands and results

```sh
.venv/bin/python -m pytest -q \
  tests/test_manifest.py tests/test_delivery.py tests/test_player.py \
  tests/test_packaging.py tests/test_interchange.py tests/test_handoff.py \
  tests/test_portable_release.py
.venv/bin/ruff check src/openscissors/handoff.py examples/handoff.py \
  tests/test_handoff.py tests/test_portable_release.py
.venv/bin/python examples/handoff.py /tmp/osc-handoff-example-Aka4Pn/run 发布
```

Observed results:

- Targeted suite: **111 passed** (57 warnings) in **38.84 s**, including
  `tests/test_handoff.py` (10 tests, ~10 s) and
  `tests/test_portable_release.py` (1 test, ~3 s); all pre-existing
  `test_manifest`, `test_delivery`, `test_player`, `test_packaging` and
  `test_interchange` tests remained green.
- Ruff: **All checks passed** for all changed/new Python files.
- Example run: **6.1467 s** total, every assertion in the workflow passed and
  `handoff-report.json` was written with the measured evidence above.

## CLI and MCP integration

The shared CLI registers `handoff` (`manifest`, `package`, `verify`,
`preflight`, `relink`, `reseal`, `edit`, `audit-exchange`), and
`packaging.REQUIRED_CORE_FILES` includes `handoff.py`. The standalone
`python -m openscissors.handoff ...` module CLI remains available for
`verify`, `preflight`, `reseal` and `relink`, including inside `rebuild.sh`
without CLI registration.

The six-tool MCP server keeps its exact tool names and exposes read-only
handoff operations through `query(kind="handoff", options={"action":
"verify"|"preflight", "target": "<project-relative path>", ...})` with local
path validation, plus handoff format metadata in `discover`. Package creation,
relink, reseal and edits stay in the CLI/Python API because they write files.
