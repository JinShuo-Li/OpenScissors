# Continuous integration and clean-install verification

This document describes the environments CI targets, how tests are selected or
skipped, how to reproduce CI locally, and the evidence gathered for R0. The
workflow lives in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) and
`examples/verify_install.py` is the clean-install acceptance check.

## Supported environments

| Environment | Python | Status |
| --- | --- | --- |
| Linux (`ubuntu-latest`) | 3.11, 3.12 | Verified in the GitHub Actions smoke matrix ([run 50607239375](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50607239375)); local evidence below is Linux x86_64 / Python 3.12.3 / WSL2. |
| Windows (`windows-latest`) | 3.12 | Verified in the GitHub Actions smoke matrix ([run 50607239375](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50607239375)) with Chocolatey FFmpeg 9.1; `test_custom_font_file` skips when no system font is installed. |
| macOS | — | Not configured; no verification is claimed. |

The package is pure Python (`py3-none-any`) and declares Python `>=3.11`.
CI stays lightweight: each job runs a curated set of key tests rather than the
full 760-test suite. Runtime media checks require `ffmpeg` and `ffprobe` on
`PATH`. Linux CI installs `ffmpeg` and `fonts-dejavu-core`; Windows CI installs
FFmpeg through Chocolatey. A fontconfig/font directory is required for caption
and font diagnostics; hosts without any discoverable font fail the font
diagnostic explicitly. Optional Node.js, bubblewrap and stress tests remain in
the local full suite and are not part of the push CI.

## CI jobs

1. **`lint`** — Ubuntu, Python 3.12: installs Ruff and runs
   `ruff check src tests examples`.
2. **`smoke`** — matrix of Ubuntu Python 3.11, Ubuntu Python 3.12 and Windows
   Python 3.12 (10-minute timeout): installs FFmpeg/fonts, installs `.[dev]`,
   runs 49 focused key tests with
   `python -m pytest -v -rs --durations=15 --tb=short --junitxml=...`, then runs
   `python examples/verify_install.py --work-dir "${{ runner.temp }}/osc-verify"
   --output reports/verify-install-....json`. Reports are uploaded as artifacts
   even on failure. The key selection covers the model/store/edit engine, CLI
   and MCP, branches, cache liveness, captions, FFmpeg compatibility, media
   rendering, worker chunks, component packages, bilingual font fallback, and
   deterministic release packaging. `verify_install.py` builds the stdlib wheel,
   installs it into a fresh venv outside the source tree, and fails non-zero if
   any of its 16 checks fails.

### Pytest markers

Markers are declared in `[tool.pytest.ini_options]` in `pyproject.toml`:

| Marker | Meaning | Current usage |
| --- | --- | --- |
| `slow` | Long-running stress or timing check. | The 100-job concurrent publication stress test in `tests/test_queue_publication.py`. |
| `media` | Check requiring real FFmpeg media tooling. | Registered for media-focused filtering; the existing suite already requires FFmpeg where used. |
| `external` | Check requiring an optional external runtime such as Node.js, bubblewrap or `unshare`. | All tests in `tests/test_remotion_isolation.py`. |

The default suite includes all markers. Filtering is opt-in, for example
`-m "not slow and not external"` for fast edit/test cycles or `-m "slow or
external"` for stress and optional-runtime checks locally. Clean-install and
FFmpeg diagnostics fail explicitly when required tools are absent; CI installs
FFmpeg rather than skipping them.

### Test selection and local runtime

Keep the complete local suite under 150 seconds on the WSL2 development host
without dropping tests or assertions, and run it only at the end of a task.
Push CI runs only the curated 49-test smoke selection plus the clean
wheel-install verification; see the workflow for the exact node IDs. In GitHub Actions run
[50607239375](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50607239375)
the key tests took `22.15s` on Ubuntu Python 3.12, `26.11s` on Ubuntu Python
3.11 and `46.16s` on Windows Python 3.12 (`48 passed, 1 skipped`), with 16/16
clean-install checks on all three targets. On 2026-12-20 the local full suite
took `137.20s` (`759 passed, 1 skipped, 73 warnings`) through production
optimizations and faster test helpers; see the test-runtime session entry in
[PROGRESS.md](PROGRESS.md).

### Skip policy

- Optional external-runtime tests call `pytest.skip()` with an actionable reason
  when their runtime is missing (for example, missing Node.js, missing `unshare
  -rn` on a restricted host, or missing strict bubblewrap for a sandbox test).
- Restricted-host Remotion tests do not silently relax policy: they assert
  capability diagnostics, fail closed when strict isolation is unavailable, and
  cover the network-only backend with an honest `host-visible` filesystem
  policy.
- The three sandbox assertions in `tests/test_remotion_coverage.py` use a
  capability probe: when strict bubblewrap is unavailable they skip with the
  reported blocker and point to `tests/test_remotion_isolation.py` for
  restricted-host evidence. When bubblewrap is available they keep the strict
  assertions.
- CI runs pytest with `-rs` and publishes JUnit XML, so skipped tests and reasons
  are visible in artifacts for every environment. Skips are not counted as
  passes in the clean-install report: every `verify_install.py` check has an
  explicit boolean `ok` and the script exits non-zero on any `false`.

## Local reproduction

```bash
python -m pip install -e ".[dev]"
ruff check src tests examples
python -m pytest -q -rs
python -m pytest -q -rs -m "slow or external"
# Quick core subset (push CI adds selected media, worker, component and packaging tests):
python -m pytest -q -rs tests/test_model.py tests/test_store.py tests/test_edit.py \
  tests/test_cli.py tests/test_branches.py tests/test_compat.py tests/test_cache.py \
  tests/test_captions.py
```

Targeted R0 queue and isolation checks:

```bash
python -m pytest -q \
  tests/test_motion_native.py::test_deploy_chunk_join_equals_continuous_and_retries_directory_queue \
  tests/test_motion_native.py::test_http_cloud_queue_adapter_and_bundle \
  tests/test_remotion_coverage.py \
  tests/test_queue_publication.py \
  tests/test_remotion_isolation.py
```

Clean-install verification (builds a wheel, installs into a fresh venv, prints a
deterministic JSON report, exits non-zero on failure):

```bash
python examples/verify_install.py \
  --work-dir /tmp/openscissors-verify \
  --output /tmp/openscissors-verify.json

# Or verify an already-built wheel:
python examples/verify_install.py \
  --wheel /path/to/openscissors-0.1.0.dev0-py3-none-any.whl \
  --work-dir /tmp/openscissors-verify-supplied
```

`--work-dir` must be empty or absent and outside the source tree; it is kept
after the run. Without `--work-dir`, the script uses a temporary directory and
removes it unless `--keep` is given. Installation prefers `uv venv` and
`uv pip install` when `uv` is on `PATH`, and falls back to `python -m venv` plus
`pip`; if neither tool can create/install into a fresh venv the `venv_install`
check fails with the captured tool output.

## R0 evidence (local Linux host and GitHub Actions CI)

Local measurements were taken on 2026-12-20 on Linux WSL2
(`6.18.58.1-microsoft-standard-WSL2`, x86_64), Python 3.12.3,
FFmpeg/ffprobe `6.1.1-3ubuntu5`, bubblewrap `0.9.0`, Node.js `v24.18.1`,
`uv 0.13.12`.

GitHub Actions run
[50607239375](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50607239375)
on commit [57bdb35](https://github.com/JinShuo-Li/OpenScissors/commit/57bdb3561e29185a3921afeb7d01bbd07703b6fa5738ce55d508cee74a96e934)
passed all four jobs:

- `lint` — Ruff clean on Ubuntu Python 3.12.
- `smoke` on Ubuntu Python 3.11 and 3.12 — `49 passed` each, clean wheel
  install `16/16`.
- `smoke` on Windows Server 2025 (`AMD64`, Python 3.12.10, Chocolatey FFmpeg
  9.1) — `48 passed, 1 skipped` (`test_custom_font_file`: no system font),
  clean wheel install `16/16`.

Windows CI exposed and verified platform fixes: spawn-based scene chunk
workers, FFmpeg 9 filter-script handling and 24-bit WAV support on Python 3.11,
bilingual caption font fallback without fontconfig, Windows active-job
detection, POSIX-only launcher mode checks, native runtime preloading before
the MCP stdio reader starts, POSIX project-relative paths in MCP responses,
loopback proxy bypass, and FFmpeg-version AAC frame padding tolerance.

### Baseline and unexplained failures

At the start of this session the full suite baseline was `581 passed, 75
warnings in 141.78s` on current `main`. The original four unexplained demo
failures referenced by the earlier triage note cannot be reproduced on current
`main`; their names and logs were not recorded, so no details are invented here.
This workstream ran only targeted tests (plus the clean-install script) rather
than repeating the full suite during development.

### Directory queue publication

`tests/test_queue_publication.py` passes (`5 passed in 9.35s`), covering:

- 100 submitted jobs with concurrent JSON readers scanning every public
  queue/done/failed/cancelled/index/claim file, four concurrent drainers, and
  per-job exactly-once execution assertions.
- Atomic fsync + replace publication with no partial JSON parses, no leftover
  temporary files, no duplicate terminal records, and no done artifact/metadata
  pairs out of sync.
- Exclusive claims, heartbeat/lease metadata, interrupted-producer recovery
  (`KeyboardInterrupt` leaves a claim reclaimed after the lease), dead-PID claim
  reclaim on POSIX, retries after failure, and cancellation racing a running
  worker without publishing an output.
- Idempotency-key dedupe and completed-result reuse, explicit-key payload
  conflict rejection, and new attempts after failed or cancelled terminal
  states.
- Orphan cleanup for done artifacts without metadata, metadata without output,
  and abandoned work directories via `recover()`.

Existing deploy checks also pass:
`test_deploy_chunk_join_equals_continuous_and_retries_directory_queue` and
`test_http_cloud_queue_adapter_and_bundle` (`2 passed in 2.78s`).

### Remotion sandbox isolation

`tests/test_remotion_isolation.py` passes (`4 passed in 0.31s`) and
`tests/test_remotion_coverage.py` passes (`9 passed in 3.97s`) on this host with
bubblewrap available. Evidence includes:

- `sandbox_diagnostics(required="strict"|"network")` capability detection is
  separated from worker execution and never executes project code; project
  fingerprint is unchanged and no marker file is created by detection.
- Restricted-host simulation via monkeypatched probes (`isolation_backends() ==
  ["unshare-net"]`) fails closed with structured `RemotionIsolationError`
  diagnostics for strict mode, while trust errors still take precedence.
- Network-only `unshare-net` mode runs a Node probe under `unshare -rn`, blocks a
  listening TCP connection, reports an honest `host-visible` filesystem policy,
  and keeps scrubbed environment keys and work-directory path mapping
  protocol-compatible.
- With no backend available, both strict and network modes fail closed with
  structured blockers and never launch the worker.

The explicit network-only mode is available through
`run_worker_request(..., isolation="network")`; high-level CLI/MCP discovery and
render entry points continue to default to strict isolation.

### Clean install

`examples/verify_install.py` was run twice from a freshly built wheel (same
work directory recreated both times), whose JSON reports were byte-identical,
and again with `--wheel` supplied:

| Run | Result | Measured wall time |
| --- | --- | --- |
| Build wheel + fresh venv, run 1 (`/tmp/osc-verify-work`) | `16/16 passed`, exit 0 | 6.86s |
| Build wheel + fresh venv, run 2 (`/tmp/osc-verify-work`) | `16/16 passed`, exit 0; report byte-identical to run 1 | 6.78s |
| Supplied wheel + fresh venv (`/tmp/osc-verify-work-wheel`) | `16/16 passed`, exit 0 | 6.46s |

The deterministic wheel was
`openscissors-0.1.0.dev0-py3-none-any.whl` (`1,178,861` bytes, 528 members) with
SHA-256
`83815b3b1d77a7345177e3b9ef07abc3917a8330308c134b24c1bd9806f22234`.
GitHub Actions clean-install verification (run
[50601364338](https://github.com/JinShuo-Li/OpenScissors/actions/runs/50601364338))
also passed `16/16` checks with `"ok": true` on both targets:
Ubuntu (`x86_64`, Python `3.12.16`) and Windows Server 2025 (`AMD64`, Python
`3.12.10`), each building the stdlib wheel and verifying it in a fresh venv
outside the source tree. Subsequent pushes fold that same
`examples/verify_install.py` check into the lightweight `smoke` matrix.

Checks passed: wheel build/integrity (`verify_release`), fresh venv install via
`uv`, installed package provenance inside the venv (not the source tree),
packaged assets (4 brands, 14 skills, 48 component packages with presets and
examples, 3 starter templates, scene SDK, HTML viewers), console script, CLI
help/schema/skills/brands/components discovery, FFmpeg/ffprobe diagnostics,
font discovery plus Pillow load (`SimHei`), synthetic 64×48/24fps source import
+ apply + render (`24` frames, revision `2`) + reopening the saved project in a
fresh CLI process, ffprobe stream/frame validation, and an MCP stdio JSON-RPC
session listing exactly the six tools (`discover`, `query`, `edit`, `inspect`,
`render`, `jobs`; protocol `2025-11-25`).
