# Editorial Skills and brand packs

OpenScissors bundles plain-Markdown editorial Skills and declarative brand
style packs with the editing engine. Loading a Skill never imports package code
or executes TSX, and a workflow does not add a review gate to ordinary edits.

## Skill catalog

`openscissors.skills` reads files under `src/openscissors/skills/` (front
matter plus Markdown body). List metadata with `openscissors skills list` or
filter with `--kind base|workflow|craft|task`. Show a single document with
`openscissors skills show NAME`. The MCP `discover` tool includes the metadata
under `skills` and returns `discover(skill="interview")` with the body on
demand; component discovery still returns package `SKILL.md` text through
`include=["skill"]`.

| Kind | Names | Purpose |
| --- | --- | --- |
| base | `base` | Selection, revision safety, ownership, optional inspection, output and safety rules shared by every workflow. |
| workflow | `interview`, `promo`, `music`, `lecture`, `research` | End-to-end editorial order, component combinations, fallback handling and repair checks for the five briefs. |
| craft | `craft-color`, `craft-typography`, `craft-motion`, `craft-sound` | Focused guidance loaded only for the craft in progress. |
| task | `porting-composition`, `spotting-cue`, `orchestrating-phrase`, `revising-locked-cut` | Focused revision and recovery paths for motion, scoring and locked-cut work. |

Component Skills stay beside each package and explain use cases,
contraindications, fallbacks, repair and useful optional inspections without
repeating the parameter schema. Workflow Skills name the component sequence and
the conditions that should cause a human or agent to change approach.

## Brand packs

A brand pack is a declarative JSON document with `format:
"openscissors.brand/1"`, `id`, `version`, `name`, `description` and `tokens`.
Tokens must include `brand`, `color`, `type`, `safe`, `layout` and `audio`
sections covering palette, typography, safe areas, title/lower-third/chapter/
credits layouts and audio branding. Bundled packs live in
`src/openscissors/brands/`:

| Pack | Character |
| --- | --- |
| `editorial` | Warm documentary palette, quiet ivory captions, generous safe areas and a restrained music bed. |
| `broadcast` | High-contrast newsroom palette, bold sans type and a louder delivery target. |
| `cinematic` | Deep ink and amber, wide tracking, letterbox-friendly title placement and restrained dynamics. |
| `academic` | Clear blue and slate palette with strong secondary-language contrast for lectures and research. |

List packs with `openscissors brands list` and inspect resolved flat tokens
with `openscissors brands show NAME`. A project can add local packs under
`.osc/brands/<id>.json`; the file name must match the pack `id`, and local packs
shadow bundled packs with the same ID. MCP `discover` exposes pack metadata and
returns one pack via `discover(brand="editorial")`.

## STUDIO.md and precedence

Select a brand pack in the project's `STUDIO.md`, then override only the tokens
that differ:

```markdown
---
brand:
  pack: editorial
  primary: "#ABCDEF"
caption:
  size: 44
---
```

Tokens resolve from lowest to highest precedence:

1. package `component.toml` token defaults;
2. selected preset `tokens`;
3. brand pack tokens selected by `STUDIO.md` (`brand.pack`);
4. explicit `STUDIO.md` tokens (front matter, JSON, TOML or Markdown key/value);
5. instance token overrides stored on apply and updated by later edits.

Later layers win even when an earlier layer defines a canonical alias; the
selected pack and explicit STUDIO values are separate layers, so an explicit
`brand.primary` in `STUDIO.md` wins over a pack's `color.caption` alias. Package
defaults and preset forms remain unchanged when no `brand.pack` is selected.
Canonical caption aliases are documented in [COMPONENTS.md](COMPONENTS.md).
Change a brand token or `STUDIO.md` value and reapply the component instead of
rewriting generated records; manual field edits remain overridden until reset.

## Safety and evidence

- Skills are data. Opening a project, listing Skills or reading a manifest
  never executes builders, TSX or downloaded code. Only explicit local actions
  load a package builder or run the motion bridge.
- Tests in `tests/test_skills_brands.py` cover catalog discovery, workflow
  content requirements, brand validation/local overrides, token precedence,
  CLI output and MCP discovery with exactly the six existing tools.
- Synthetic examples and tests establish mechanics only. Real-footage
  evaluation remains separate and labelled as such.
