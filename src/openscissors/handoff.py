"""Portable handoff manifests, offline preflight, relink and handoff packages.

A handoff manifest describes everything a saved cut needs outside the engine:
media, source art, fonts, LUTs, compositions, components, sound banks, frozen
audio, external tools and exact engine versions. Every dependency receives an
explicit policy: ``include`` copies it into the package, ``reference`` records
only its portable identity and checksum, and ``freeze`` stores an immutable
content-addressed artifact (for sound banks that is a playable freeze, either
supplied as ``frozen_path`` or produced by ``freeze_provider``). Paths stored in
a manifest or package are portable relative/logical paths: absolute local paths
are refused so a handoff never discloses the sender's directory layout.

The package is a deterministic directory or zip/tar/tar.gz archive containing
``handoff.json``, a rewritten ``project.osc.json``, ``selection.json``,
dependency bytes under ``dependencies/``, an optional redistributable preview,
preserved ``NOTICE.txt`` license notices, one rebuild recipe (``rebuild.json`` +
``rebuild.sh``), ``files`` checksums and ``checksums.sha256``. Offline preflight
and checksum-aware relink work from the manifest alone or from a package.
"""

from ._handoff._audit import exchange_loss_audit
from ._handoff._bundle import create_handoff_package
from ._handoff._cli import add_commands, execute, main
from ._handoff._constants import (
    AUDIT_FORMAT,
    DEFAULT_TOOLS_REQUIRED,
    HANDOFF_FORMAT,
    NOTICE_FORMAT,
    POLICIES,
    PREFLIGHT_FORMAT,
    REBUILD_FORMAT,
    RELINK_FORMAT,
    TOOL_COMMANDS,
    VERIFY_FORMAT,
)
from ._handoff._licenses import notice_text
from ._handoff._manifest import (
    _manifest_disclosures,
    create_handoff_manifest,
    write_handoff_manifest,
)
from ._handoff._preflight import preflight_handoff
from ._handoff._relink import edit_handoff_project, relink_handoff, reseal_handoff
from ._handoff._strict import detect_tools, engine_info, loads_strict, validate_finite
from ._handoff._verify import verify_handoff

__all__ = [
    "AUDIT_FORMAT",
    "DEFAULT_TOOLS_REQUIRED",
    "HANDOFF_FORMAT",
    "NOTICE_FORMAT",
    "POLICIES",
    "PREFLIGHT_FORMAT",
    "REBUILD_FORMAT",
    "RELINK_FORMAT",
    "TOOL_COMMANDS",
    "VERIFY_FORMAT",
    "_manifest_disclosures",
    "add_commands",
    "create_handoff_manifest",
    "create_handoff_package",
    "detect_tools",
    "edit_handoff_project",
    "engine_info",
    "exchange_loss_audit",
    "execute",
    "loads_strict",
    "main",
    "notice_text",
    "preflight_handoff",
    "relink_handoff",
    "reseal_handoff",
    "validate_finite",
    "verify_handoff",
    "write_handoff_manifest",
]

if __name__ == "__main__":
    raise SystemExit(main())
