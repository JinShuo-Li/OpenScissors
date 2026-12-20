"""Format identifiers, policy names, and validation constants for handoffs."""

from __future__ import annotations

import re

HANDOFF_FORMAT = "openscissors.handoff/1"




PREFLIGHT_FORMAT = "openscissors.handoff-preflight/1"




RELINK_FORMAT = "openscissors.handoff-relink/1"




VERIFY_FORMAT = "openscissors.handoff-verify/1"




REBUILD_FORMAT = "openscissors.rebuild-recipe/1"




NOTICE_FORMAT = "openscissors.license-notices/1"




AUDIT_FORMAT = "openscissors.exchange-audit/1"




POLICIES = ("include", "reference", "freeze")




DEFAULT_TOOLS_REQUIRED = ("ffmpeg", "ffprobe")




TOOL_COMMANDS = {
    "ffmpeg": ["-version"],
    "ffprobe": ["-version"],
    "node": ["--version"],
    "npm": ["--version"],
    "bwrap": ["--version"],
    "unshare": ["--version"],
    "fluidsynth": ["--version"],
    "sfizz": ["--version"],
}




_HEAVY_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".osc",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "__MACOSX",
}




_SAFE_SLUG = re.compile(r"[^A-Za-z0-9._-]+")




_KIND_RE = re.compile(r"^[a-z][a-z0-9_]*$")




_DRIVE_RE = re.compile(r"^[A-Za-z]:")




_BUILT_IN_EFFECTS = (
    "cards",
    "captions",
    "mix",
    "picture.grade",
    "picture.keys",
    "picture.lut",
    "picture.mask",
    "retime",
    "solids",
    "transitions",
)




_PATHLIKE_META = ("path", "file", "dir", "directory")




_KNOWN_KINDS = {
    "media",
    "source_art",
    "font",
    "lut",
    "proxy",
    "composition",
    "embedded_asset",
    "component",
    "sound_bank",
    "frozen_audio",
    "external",
    "tool",
}




_RESERVED_EXTRA_KEYS = {
    "id",
    "kind",
    "path",
    "label",
    "policy",
    "license",
    "redistributable",
    "required",
    "directory",
    "exclude",
    "frozen_path",
    "sha256",
    "expected_sha256",
    "requires_tools",
    "owners",
    "notes",
}
