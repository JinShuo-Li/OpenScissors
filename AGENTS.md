# Development instructions for agents

This file is the durable contract for every session that works on OpenScissors.
It applies to coding agents and human maintainers alike. Read it, then read
[ROADMAP.md](docs/ROADMAP.md) before changing code.

## Mission

Implement the entire [ROADMAP.md](docs/ROADMAP.md), slice A through G, including:

- the native motion engine and full Remotion capability coverage;
- the composition workstation and instrument ecosystem;
- the editing component catalog, calibration (tuning) tools and Skills;
- MCP integration and the agent-facing CLI surfaces.

Read `docs/ROADMAP.md`, `docs/M4.md`, `docs/IMPROVEMENTS.md`, `docs/MOTION.md`, `docs/WORKSTATION.md`,
and the existing codebase thoroughly before implementing. The roadmap, field
notes, M4 catalog and workstation guide describe the target behavior; existing
code and tests define the baseline that must keep working.

## Working rules

- Work continuously until the entire roadmap is implemented. Do not stop at
  intermediate milestones or request routine confirmation.
- Research mature open-source implementations and relevant tutorials
  proactively. Learn from their architectures, algorithms and workflows while
  respecting licenses. Pin the revision actually inspected in decision records
  and keep third-party code and media out of the repository until
  redistribution is cleared.
- Target production-grade quality comparable to mainstream professional tools.
  No placeholders, mock implementations, superficial wrappers or unfinished
  features.
- Preserve the existing architecture, backward compatibility, agent-friendly
  interfaces, and the lightweight advisory inspection philosophy. Inspection
  stays optional; editing never requires a review gate.
- Use English for all code, documentation, comments and commit messages.
- Make frequent, logically atomic commits with descriptive Conventional Commit
  messages (`feat:`, `fix:`, `docs:`, `test:`, `perf:`, `refactor:`, `chore:`).
- NEVER include `Co-authored-by` trailers or any AI attribution in commits.
- Push every completed commit to GitHub. Integrate all completed work into
  `main`; never leave finished commits only on a local branch.
- Maintain `docs/ROADMAP.md` as a living progress tracker. Mark items with their
  status and evidence links when they are complete. Do not claim an item done
  without meaningful tests, benchmarks or real-world examples that exercise it.
- Verify each completed item through meaningful tests (`python -m pytest -q`),
  benchmarks and reproducible examples. Prefer deterministic synthetic fixtures
  for automated tests; label real-media results separately.
- Resolve blockers independently wherever possible. Continue with other work
  if an external dependency (missing model, network, stranger runtime)
  temporarily blocks progress. Record the blocker and the fallback path.
- Persist progress and remaining tasks in the repository so subsequent
  sessions can resume seamlessly: `docs/ROADMAP.md` holds the authoritative status
  tables, and `docs/PROGRESS.md` holds a short session log with the next actions.

## Architecture invariants

- One edit engine. The Python SDK, JSON CLI and stdio MCP server share the same
  project format (`project.osc.json`), typed pydantic records and operations.
  A saved edit opens without rerunning a script or model.
- Timeline spans are half-open integer frames; source offsets are rational
  seconds; audio boundaries round on the absolute sample clock. Keep exact
  rational time at boundaries and convert to frames/samples only at output.
- Components expand into ordinary editable timeline records. Apply all edits
  from one component in a single `Store.commit`; a failed job leaves the active
  timeline untouched. Long analysis or bakes pin their input revision and
  retain reusable results.
- Media stays external and content-addressed when baked. Never execute
  downloaded code or builders as a side effect of opening a project or reading
  a manifest. Keep generated media out of undo history duplication.
- Rendering path: planner resolves source reads; FFmpeg/libav handles decoding,
  native filters, continuous audio and encoding; software compositing is
  frame-by-frame through PyAV/OpenCV/Pillow; libass burns captions. New
  features must compile to this pipeline rather than bypassing it.
- Preserve the six MCP tools (`discover`, `query`, `edit`, `inspect`, `render`,
  `jobs`). Extend their behavior; do not add a new MCP tool per effect.
- Keep project documents deterministic and JSON round-trippable. Reject
  non-finite values and invalid states at validation boundaries.

## Resumption protocol

1. `git pull` and read `AGENTS.md`, `docs/ROADMAP.md` and `docs/PROGRESS.md`.
2. Run `python -m pytest -q` (or the active virtualenv equivalent) to confirm
   the baseline.
3. Pick the next incomplete roadmap item in dependency order, implement it with
   tests and documentation, update `docs/ROADMAP.md` and `docs/PROGRESS.md`, commit
   atomically and push.
4. If a task cannot finish, leave the repository in a passing state, record the
   remaining details in `docs/PROGRESS.md`, and move to the next unblocked item.
