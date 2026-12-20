"""Remotion 4.0.549 compatibility inventory, runtime, worker and fallback tests."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import threading
import wave
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from openscissors import cli, motion
from openscissors.scene import builders as B
from openscissors.scene import remotion as R
from openscissors.scene.remotion import (
    REMOTION_VERSION,
    WORKER_PROTOCOL,
    RemotionError,
    RemotionIsolationError,
    RemotionProtocolError,
    RemotionRuntimeError,
    RemotionTimeoutError,
    RemotionTrustError,
    RemotionWorkerError,
)
from openscissors.scene.remotion_translate import (
    FrozenMetadata,
    TranslationError,
    create_frozen_fallback,
    extension_boundary,
    extension_report,
    frozen_playback_plan,
    frozen_status,
    list_frozen,
    load_frozen_artifact,
    rebake_frozen,
    translate_project,
    translate_tsx,
)
from openscissors.scene.schema import (
    canonical_scene_json,
    dump_scene,
    load_scene,
    validate_scene,
)
from openscissors.store import Store

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def _require_node() -> str:
    if not NODE:
        pytest.skip("Node.js is required for Remotion worker tests")
    return NODE


def _require_strict_sandbox() -> str:
    diagnostics = R.sandbox_diagnostics(required="strict")
    selected = diagnostics["selected"]
    if selected is None:
        pytest.skip(
            "Strict bubblewrap sandbox unavailable: "
            + "; ".join(diagnostics["blockers"])
            + " (restricted-host evidence lives in tests/test_remotion_isolation.py)"
        )
    return selected


NATIVE_TSX = """\
import React from 'react';
import {
  AbsoluteFill,
  Chart,
  Img,
  Sequence,
  Solid,
  interpolate,
  staticFile,
  useCurrentFrame,
} from 'remotion';

export const Demo = () => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill style={{backgroundColor: '#101820'}}>
      <Solid color="#00AAFF" />
      <Sequence from={5} durationInFrames={20}>
        <div
          style={{
            position: 'absolute',
            left: '10%',
            top: 20,
            width: '50%',
            height: '30%',
            backgroundColor: '#FFAA00',
            opacity: interpolate(frame, [0, 30], [0, 1]),
          }}
        >
          Static label
        </div>
      </Sequence>
      <Chart
        type="bar"
        data={[{label: 'A', value: 3}, {label: 'B', value: 5}]}
        style={{left: 20, top: 30, width: 200, height: 120}}
      />
      <Img src={staticFile('logo.png')} style={{width: 100, height: 100, objectFit: 'contain'}} />
    </AbsoluteFill>
  );
};
"""


def _write_runtime(
    root: Path,
    *,
    version: str = REMOTION_VERSION,
    cli_version: str | None = None,
    entry: bool = True,
) -> Path:
    cli_version = version if cli_version is None else cli_version
    remotion_dir = root / "node_modules" / "remotion"
    cli_dir = root / "node_modules" / "@remotion" / "cli"
    remotion_dir.mkdir(parents=True, exist_ok=True)
    cli_dir.mkdir(parents=True, exist_ok=True)
    (remotion_dir / "package.json").write_text(
        json.dumps({"name": "remotion", "version": version}), encoding="utf8"
    )
    (cli_dir / "package.json").write_text(
        json.dumps({"name": "@remotion/cli", "version": cli_version}),
        encoding="utf8",
    )
    if entry:
        (cli_dir / "remotion-cli.js").write_text("// pinned stub CLI\n", encoding="utf8")
    return root


def _write_project(
    root: Path,
    *,
    name: str = "demo",
    source: str = NATIVE_TSX,
    remotion: str = REMOTION_VERSION,
    cli_version: str = REMOTION_VERSION,
    lockfile: bool = True,
    input_props: dict | None = None,
    package_extra: dict | None = None,
    entry: str = "index.tsx",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    package = {
        "name": name,
        "version": "1.0.0",
        "private": True,
        "scripts": {
            "postinstall": "node scripts/should-not-run.cjs",
            "studio": "remotion studio",
        },
        "dependencies": {
            "remotion": remotion,
            "@remotion/cli": cli_version,
            "react": "18.3.1",
        },
    }
    if package_extra:
        package.update(package_extra)
    (root / "package.json").write_text(
        json.dumps(package, indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
    if lockfile:
        (root / "package-lock.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": name},
                        "node_modules/remotion": {"version": REMOTION_VERSION},
                        "node_modules/@remotion/cli": {"version": REMOTION_VERSION},
                    },
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf8",
        )
    (root / entry).write_text(source, encoding="utf8")
    public = root / "public"
    public.mkdir(exist_ok=True)
    (public / "logo.png").write_bytes(b"public-logo-bytes")
    if input_props is not None:
        (root / "input-props.json").write_text(
            json.dumps(input_props, sort_keys=True), encoding="utf8"
        )
    return root


def _write_browser(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf8")
    path.chmod(0o755)
    return path


def _write_stub(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.lstrip(), encoding="utf8")
    return path


DISCOVER_STUB = """
import fs from "node:fs";
const req = JSON.parse(fs.readFileSync(0, "utf8"));
const mode = process.argv[2] || "ok";
const skipReady = mode === "no-ready" || mode === "invalid-json" || mode === "early-event";
if (!skipReady) {
  const protocol = mode === "bad-protocol" ? "openscissors-remotion-worker/99" : req.protocol;
  const version = mode === "bad-version" ? "4.0.548" : req.expected_version;
  console.log(JSON.stringify({type: "ready", protocol, remotion_version: version}));
}
if (mode === "invalid-json") {
  console.log("this is not json");
  process.exit(0);
}
if (mode === "early-event") {
  console.log(JSON.stringify({type: "progress", phase: "discover", progress: 0.1}));
  console.log(JSON.stringify({type: "result", ok: true, compositions: []}));
} else if (mode === "worker-error") {
  console.error("stub-stderr-detail");
  console.log(JSON.stringify({type: "error", code: "stub_failed", message: "simulated failure", retryable: true}));
  process.exit(1);
} else if (mode === "hang") {
  setTimeout(() => console.log(JSON.stringify({type: "result", ok: true, compositions: []})), 10000);
} else if (mode === "no-result") {
  console.log(JSON.stringify({type: "log", message: "about to exit"}));
} else {
  console.log(JSON.stringify({type: "progress", phase: "discover", progress: 0.5}));
  console.log(JSON.stringify({type: "log", message: "discover stub"}));
  let compositions;
  if (mode === "duplicate") {
    compositions = [
      {id: "Demo", width: 640, height: 360, fps: 30, durationInFrames: 60},
      {id: "Demo", width: 320, height: 180, fps: 30, durationInFrames: 30},
    ];
  } else if (mode === "version") {
    compositions = [{id: "Demo", version: "4.0.548"}];
  } else {
    compositions = [
      {id: "Demo", width: 640, height: 360, fps: 30, durationInFrames: 60, props: {label: "A"}, folder: "main"},
    ];
  }
  console.log(JSON.stringify({type: "result", ok: true, compositions}));
}
"""

RENDER_STUB = """
import fs from "node:fs";
import path from "node:path";
const req = JSON.parse(fs.readFileSync(0, "utf8"));
const mode = process.argv[2] || "ok";
console.log(JSON.stringify({type: "ready", protocol: req.protocol, remotion_version: req.expected_version}));
if (mode === "worker-error") {
  console.log(JSON.stringify({type: "error", code: "render_failed", message: "simulated render failure", retryable: false}));
  process.exit(1);
} else if (mode === "crash") {
  process.exit(3);
} else if (mode === "hang") {
  setTimeout(() => console.log(JSON.stringify({type: "result", ok: true, output: req.output_name})), 10000);
} else {
  console.log(JSON.stringify({type: "progress", phase: "render", progress: 0.25}));
  if (mode === "ok") {
    const payload = {
      composition: req.composition,
      props: req.props,
      frame_range: req.frame_range,
      codec: req.codec,
      pixel_format: req.pixel_format,
      transparent: req.transparent,
      muted: req.muted,
      policy: req.policy,
      idempotency_key: req.idempotency_key,
      protocol: req.protocol,
      expected_version: req.expected_version,
      project_dir: req.project_dir,
      runtime_dir: req.runtime_dir,
      work_dir: req.work_dir,
      output_dir: req.output_dir,
      entry: req.entry,
    };
    const target = path.join(req.output_dir, req.output_name);
    fs.writeFileSync(target, JSON.stringify(payload));
    console.log(JSON.stringify({type: "result", ok: true, output: req.output_name, bytes: fs.statSync(target).size}));
  } else if (mode === "missing-output") {
    console.log(JSON.stringify({type: "result", ok: true, output: "missing-output.mkv"}));
  } else if (mode === "escape-output") {
    console.log(JSON.stringify({type: "result", ok: true, output: "../escape.mkv"}));
  } else {
    console.log(JSON.stringify({type: "result", ok: true, output: req.output_name}));
  }
}
"""


def _prepare_worker_project(tmp_path: Path, name: str = "remotion_project") -> tuple[Path, Path, Path]:
    _require_node()
    project = _write_project(tmp_path / name)
    runtime = _write_runtime(tmp_path / f"{name}_runtime")
    browser = _write_browser(tmp_path / f"{name}_browser")
    return project, runtime, browser


def test_runtime_diagnostics_pinned_no_execution_and_missing_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _require_node()
    project = _write_project(
        tmp_path / "diag_project",
        input_props={"label": "From file"},
    )
    marker = tmp_path / "scripts_executed.txt"
    scripts_dir = project / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "should-not-run.cjs").write_text(
        f"require('fs').writeFileSync({json.dumps(str(marker))}, 'ran');\n",
        encoding="utf8",
    )
    originals = {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }
    original_fingerprint = R.project_fingerprint(project)
    inspected = R.inspect_project(project)
    assert inspected["execution"] == "none"
    assert inspected["originals_modified"] is False
    assert inspected["editable_props"] == {"label": "From file"}
    assert inspected["source_fingerprint"] == original_fingerprint
    assert inspected["entry"] == "index.tsx"
    assert inspected["lockfiles"] == ["package-lock.json"]
    assert inspected["props_files"] == ["input-props.json"]
    assert inspected["pinned_version"] == REMOTION_VERSION
    assert any(item["path"] == "index.tsx" for item in inspected["files"])
    assert any(item["path"] == "public/logo.png" for item in inspected["files"])
    assert not marker.exists()
    assert not (project / ".osc").exists()

    runtime = _write_runtime(tmp_path / "diag_runtime")
    browser = _write_browser(tmp_path / "diag_browser")
    recorded: list[list[str]] = []
    real_run = subprocess.run

    def spying_run(command, *args, **kwargs):
        recorded.append(list(command) if isinstance(command, (list, tuple)) else [str(command)])
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(R.subprocess, "run", spying_run)
    diagnostics = R.runtime_diagnostics(
        project, runtime_dir=runtime, node=node, browser=browser
    )
    assert recorded == [[node, "--version"]]
    assert marker.exists() is False
    assert {path.relative_to(project).as_posix(): path.read_bytes() for path in project.rglob("*") if path.is_file()} == originals
    assert diagnostics["expected_version"] == REMOTION_VERSION
    assert diagnostics["pinned_version"] == REMOTION_VERSION
    assert diagnostics["project_ready"] is True
    assert diagnostics["declared_pin_ok"] is True
    assert diagnostics["declared_mismatched"] == []
    assert diagnostics["runtime"]["source"] == "explicit"
    assert diagnostics["runtime"]["pinned_ok"] is True
    assert diagnostics["runtime"]["remotion_version"] == REMOTION_VERSION
    assert diagnostics["runtime"]["cli_version"] == REMOTION_VERSION
    assert diagnostics["runtime"]["cli_entry_present"] is True
    assert diagnostics["lockfiles"][0]["pinned_detected"] is True
    assert diagnostics["node"]["ok"] is True
    assert diagnostics["node"]["version"].startswith("v")
    assert diagnostics["browser"]["exists"] is True
    assert diagnostics["ready"] is True
    assert diagnostics["blockers"] == []
    assert diagnostics["warnings"] == []
    assert diagnostics["policy"]["auto_install"] is False
    assert diagnostics["policy"]["trust"] == "explicit-fingerprint-required"
    assert diagnostics["source_fingerprint"] == original_fingerprint

    configured = R.use_runtime(project, runtime, browser=browser, node=node)
    assert configured["trusted"] is True if "trusted" in configured else True
    assert configured["runtime_dir"] == str(runtime.resolve())
    assert configured["pinned_version"] == REMOTION_VERSION
    assert configured["installed_by_openscissors"] is False
    assert R.project_fingerprint(project) == original_fingerprint
    config_path = project / ".osc" / "remotion-runtime.json"
    assert config_path.is_file()
    stored = R.load_runtime_config(project)
    assert stored is not None and stored["runtime_dir"] == str(runtime.resolve())
    configured_diag = R.runtime_diagnostics(project)
    assert configured_diag["ready"] is True
    assert configured_diag["runtime"]["source"] == "configured"
    assert R.clear_runtime_config(project)["removed"] is True
    assert R.clear_runtime_config(project)["removed"] is False
    assert not config_path.exists()
    config_only = R.runtime_diagnostics(project)
    assert config_only["runtime"]["source"] == "project"
    assert config_only["runtime"]["pinned_ok"] is False
    assert config_only["ready"] is False

    missing_runtime = tmp_path / "does_not_exist_runtime"
    missing = R.runtime_diagnostics(
        project, runtime_dir=missing_runtime, node=node, browser=browser
    )
    assert missing["ready"] is False
    assert any("runtime directory does not exist" in item for item in missing["blockers"])
    missing_project_runtime = R.runtime_diagnostics(project, node=node, browser=browser)
    assert missing_project_runtime["ready"] is False
    assert missing_project_runtime["runtime"]["pinned_ok"] is False
    assert missing_project_runtime["installed"]["remotion_version"] is None

    mismatch_runtime = _write_runtime(tmp_path / "old_runtime", version="4.0.548")
    mismatch = R.runtime_diagnostics(
        project, runtime_dir=mismatch_runtime, node=node, browser=browser
    )
    assert mismatch["runtime"]["pinned_ok"] is False
    assert any("found 4.0.548" in item for item in mismatch["blockers"])
    no_cli_entry = _write_runtime(tmp_path / "no_entry_runtime", entry=False)
    no_entry = R.runtime_diagnostics(
        project, runtime_dir=no_cli_entry, node=node, browser=browser
    )
    assert any("remotion-cli.js is missing" in item for item in no_entry["blockers"])

    no_browser = R.runtime_diagnostics(
        project,
        runtime_dir=runtime,
        node=node,
        browser=tmp_path / "no-such-browser",
    )
    assert no_browser["ready"] is False
    assert any("no browser executable" in item for item in no_browser["blockers"])
    no_node = R.runtime_diagnostics(
        project,
        runtime_dir=runtime,
        node=tmp_path / "no-such-node",
        browser=browser,
    )
    assert no_node["ready"] is False
    assert any("Node.js executable does not exist" in item for item in no_node["blockers"])

    imprecise = _write_project(
        tmp_path / "imprecise_project",
        remotion="^4.0.549",
    )
    imprecise_diag = R.runtime_diagnostics(
        imprecise, runtime_dir=runtime, node=node, browser=browser
    )
    assert imprecise_diag["declared_pin_ok"] is False
    assert imprecise_diag["declared_mismatched"] == ["remotion"]
    assert any("exact version 4.0.549" in item for item in imprecise_diag["blockers"])
    assert any("declared Remotion packages differ" in item for item in imprecise_diag["blockers"])

    no_entry_project = tmp_path / "missing_entry_project"
    _write_project(no_entry_project)
    (no_entry_project / "index.tsx").unlink()
    no_entry_diag = R.runtime_diagnostics(
        no_entry_project, runtime_dir=runtime, node=node, browser=browser
    )
    assert no_entry_diag["project_ready"] is False
    assert any("index.tsx" in item for item in no_entry_diag["blockers"])

    with pytest.raises(RemotionRuntimeError, match="not pinned"):
        R.use_runtime(project, mismatch_runtime, browser=browser, node=node)
    with pytest.raises(RemotionRuntimeError, match="Browser"):
        R.use_runtime(project, runtime, browser=tmp_path / "missing-browser", node=node)
    with pytest.raises(RemotionRuntimeError, match="Node"):
        R.use_runtime(project, runtime, browser=browser, node=tmp_path / "missing-node")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('{"schema_version": 99}', encoding="utf8")
    invalid_config = R.runtime_diagnostics(project, node=node, browser=browser)
    assert invalid_config["ready"] is False
    assert any("Unsupported runtime config schema" in item for item in invalid_config["blockers"])
    assert not marker.exists()


def test_install_plan_is_explicit_and_never_auto_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _write_project(tmp_path / "install_project")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    for name in ("npm", "pnpm", "yarn"):
        script = fake_bin / name
        script.write_text(f"#!/bin/sh\necho {name}-executed\nexit 0\n", encoding="utf8")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENSCISSORS_TEST_SECRET", "install-secret-value")

    plan = R.install_plan(project)
    assert plan["executes_automatically"] is False
    assert plan["executed"] is False
    assert plan["requires_network"] is True
    assert plan["uses_ignore_scripts"] is True
    assert plan["package_manager"] == "npm"
    assert plan["ok"] is True
    assert plan["command"][0] == str(fake_bin / "npm")
    assert plan["command"][1:] == ["install", "--ignore-scripts", "--no-audit", "--no-fund"]
    assert plan["browser"] is None
    assert "never triggered" in plan["note"]

    calls: list[dict] = []
    real_run = subprocess.run

    def fail_if_called(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        raise AssertionError("subprocess.run should not be called without execute+confirm")

    monkeypatch.setattr(R.subprocess, "run", fail_if_called)
    not_run = R.install_runtime(project, execute=False, confirm=True)
    assert not_run["executed"] is False and calls == []
    not_run = R.install_runtime(project, execute=True, confirm=False)
    assert not_run["executed"] is False and calls == []
    not_run = R.install_runtime(project)
    assert not_run["executed"] is False and calls == []

    completed = SimpleNamespace(returncode=0, stdout="installed fine\n", stderr="")
    monkeypatch.setattr(R.subprocess, "run", lambda *a, **k: calls.append({"args": a, "kwargs": k}) or completed)
    executed = R.install_runtime(project, execute=True, confirm=True)
    assert executed["executed"] is True
    assert executed["returncode"] == 0
    assert executed["stdout_tail"] == "installed fine\n"
    assert "diagnostics" in executed
    install_calls = [
        call for call in calls if call["args"][0][0] == str(fake_bin / "npm")
    ]
    assert len(install_calls) == 1
    command = install_calls[0]["args"][0]
    assert "--ignore-scripts" in command
    env = install_calls[0]["kwargs"]["env"]
    assert set(env) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TZ",
        "NPM_CONFIG_CACHE",
    }
    assert "OPENSCISSORS_TEST_SECRET" not in env
    assert env["HOME"] != os.environ.get("HOME")
    assert install_calls[0]["kwargs"]["cwd"] == str(project.resolve())
    assert install_calls[0]["kwargs"]["timeout"] == 600.0

    failed = SimpleNamespace(returncode=2, stdout="", stderr="network down")
    monkeypatch.setattr(R.subprocess, "run", lambda *a, **k: failed)
    with pytest.raises(RemotionRuntimeError, match="network down"):
        R.install_runtime(project, execute=True, confirm=True)

    blocked_project = _write_project(
        tmp_path / "blocked_project", remotion="4.0.548"
    )
    blocked = R.install_plan(blocked_project)
    assert blocked["ok"] is False
    assert any("must pin remotion and @remotion/cli to 4.0.549" in item for item in blocked["blockers"])
    with pytest.raises(RemotionRuntimeError, match="blocked"):
        R.install_runtime(blocked_project, execute=True, confirm=True)

    pnpm_project = _write_project(tmp_path / "pnpm_project", lockfile=False)
    (pnpm_project / "pnpm-lock.yaml").write_text(
        "lockfileVersion: 9\n", encoding="utf8"
    )
    pnpm_plan = R.install_plan(pnpm_project)
    assert pnpm_plan["package_manager"] == "pnpm"
    assert pnpm_plan["command"][1:] == ["install", "--ignore-scripts"]
    yarn_project = _write_project(tmp_path / "yarn_project", lockfile=False)
    (yarn_project / "yarn.lock").write_text("remotion@4.0.549:\n", encoding="utf8")
    yarn_plan = R.install_plan(yarn_project)
    assert yarn_plan["package_manager"] == "yarn"
    assert yarn_plan["command"][1:] == ["install", "--ignore-scripts", "--non-interactive"]
    with pytest.raises(RemotionError):
        R.install_plan(project, package_manager="bun")

    monkeypatch.setattr(R.subprocess, "run", real_run)


def test_worker_protocol_discover_render_with_stub_runtime_and_isolation(
    tmp_path: Path,
) -> None:
    sandbox = _require_strict_sandbox()
    project, runtime, browser = _prepare_worker_project(tmp_path)
    discover_stub = _write_stub(tmp_path / "stub_discover.mjs", DISCOVER_STUB)
    render_stub = _write_stub(tmp_path / "stub_render.mjs", RENDER_STUB)
    options = {
        "runtime_dir": runtime,
        "node": NODE,
        "browser": browser,
        "worker_script": discover_stub,
    }

    fingerprint = R.project_fingerprint(project)
    assert not R.is_trusted(project)
    with pytest.raises(RemotionTrustError) as untrusted:
        R.discover_compositions(project, **options)
    assert untrusted.value.fingerprint == fingerprint
    assert "explicit trust is required" in str(untrusted.value)
    with pytest.raises(RemotionTrustError):
        R.discover_compositions(project, trust_store=False, **options)
    with pytest.raises(RemotionTrustError):
        R.discover_compositions(
            project, trusted_fingerprint="0" * 64, **options
        )

    trusted = R.trust_project(project)
    assert trusted["trusted"] is True
    assert trusted["fingerprint"] == fingerprint
    assert trusted["entry"] == "index.tsx"
    assert trusted["version"] == REMOTION_VERSION
    assert R.is_trusted(project)
    assert (project / ".osc" / "remotion-trust.json").is_file()
    assert R.project_fingerprint(project) == fingerprint
    assert R.discover_compositions(
        project, trusted_fingerprint=fingerprint, **options
    )["source_fingerprint"] == fingerprint
    R.revoke_trust(project)
    assert not R.is_trusted(project)
    R.trust_project(project)

    original_source = (project / "index.tsx").read_text(encoding="utf8")
    (project / "index.tsx").write_text(original_source + "\n// changed\n", encoding="utf8")
    assert not R.is_trusted(project)
    with pytest.raises(RemotionTrustError):
        R.discover_compositions(project, **options)
    (project / "index.tsx").write_text(original_source, encoding="utf8")
    assert R.is_trusted(project)

    seen: list[dict] = []
    discovered = R.discover_compositions(
        project,
        on_event=seen.append,
        **options,
    )
    assert [event["type"] for event in seen] == ["ready", "progress", "log", "result"]
    assert discovered["count"] == 1
    assert discovered["protocol"] == WORKER_PROTOCOL
    assert discovered["pinned_version"] == REMOTION_VERSION
    assert discovered["runtime_version"] == REMOTION_VERSION
    assert discovered["source_fingerprint"] == fingerprint
    assert discovered["sandbox"] == sandbox
    assert discovered["sandbox"] in R.isolation_backends()
    assert discovered["diagnostics"]["ready"] is True
    assert discovered["events"] == seen
    composition = discovered["compositions"][0]
    assert composition["id"] == "Demo"
    assert composition["width"] == 640
    assert composition["height"] == 360
    assert composition["fps"] == 30
    assert composition["durationInFrames"] == 60
    assert composition["duration_in_frames"] == 60
    assert composition["props"] == {"label": "A"}
    assert composition["folder"] == "main"
    assert composition["version"] == REMOTION_VERSION

    def discover_mode(mode: str):
        stub = _write_stub(
            tmp_path / f"discover_mode_{mode}.mjs",
            DISCOVER_STUB.replace(
                'const mode = process.argv[2] || "ok";',
                f"const mode = {json.dumps(mode)};",
            ),
        )
        return R.discover_compositions(
            project,
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=stub,
        )

    with pytest.raises(RemotionProtocolError, match="duplicate composition ids"):
        discover_mode("duplicate")
    with pytest.raises(RemotionProtocolError, match="does not match pinned"):
        discover_mode("version")
    with pytest.raises(RemotionProtocolError, match="ready handshake"):
        discover_mode("no-ready")
    with pytest.raises(RemotionProtocolError, match="invalid JSON"):
        discover_mode("invalid-json")
    with pytest.raises(RemotionProtocolError, match="without a result event"):
        discover_mode("no-result")
    with pytest.raises(RemotionProtocolError, match="events before the ready handshake"):
        discover_mode("early-event")
    with pytest.raises(RemotionProtocolError, match="protocol mismatch"):
        discover_mode("bad-protocol")
    with pytest.raises(RemotionProtocolError, match="does not match"):
        discover_mode("bad-version")
    with pytest.raises(RemotionWorkerError) as worker_error:
        discover_mode("worker-error")
    assert worker_error.value.code == "stub_failed"
    assert worker_error.value.retryable is True
    assert "stub-stderr-detail" in (worker_error.value.stderr or "")
    assert [event["type"] for event in worker_error.value.events] == ["ready", "error"]
    with pytest.raises(RemotionTimeoutError) as timed_out:
        discover_mode_with_timeout = _write_stub(
            tmp_path / "discover_hang.mjs",
            DISCOVER_STUB.replace(
                'const mode = process.argv[2] || "ok";',
                'const mode = "hang";',
            ),
        )
        R.discover_compositions(
            project,
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=discover_mode_with_timeout,
            timeout=0.25,
        )
    assert timed_out.value.code == "timeout"

    cancel_flag = threading.Event()
    cancel_flag.set()
    with pytest.raises(InterruptedError, match="cancelled"):
        R.discover_compositions(project, cancelled=cancel_flag.is_set, **options)

    with pytest.raises(RemotionRuntimeError, match="not ready"):
        R.discover_compositions(
            project,
            entry="index.tsx",
            runtime_dir=tmp_path / "missing-runtime",
            node=NODE,
            browser=browser,
            worker_script=discover_stub,
        )
    original_backends = R.isolation_backends
    try:
        R.isolation_backends = lambda: []
        with pytest.raises(RemotionIsolationError, match="No supported network/file sandbox"):
            R.discover_compositions(project, **options)
    finally:
        R.isolation_backends = original_backends
    with pytest.raises(RemotionError, match="Worker script does not exist"):
        R.discover_compositions(
            project,
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=tmp_path / "missing-worker.mjs",
        )

    base = {"kind": "discover", "entry": "index.tsx"}
    R.validate_worker_request(base)
    R.validate_worker_request({**base, "kind": "probe", "probe": {"frame": 1}})
    with pytest.raises(RemotionProtocolError, match="JSON object"):
        R.validate_worker_request(["not", "an", "object"])  # type: ignore[arg-type]
    with pytest.raises(RemotionProtocolError, match="Unknown worker request fields"):
        R.validate_worker_request({**base, "shell": "rm -rf /"})
    with pytest.raises(RemotionProtocolError, match="Unknown worker request kind"):
        R.validate_worker_request({**base, "kind": "execute"})
    for entry in ("/etc/passwd", "../escape.tsx", ""):
        with pytest.raises(RemotionProtocolError, match="safe relative path|relative entry"):
            R.validate_worker_request({**base, "entry": entry})
    for props in (["bad"], "bad", 3):
        with pytest.raises(RemotionProtocolError, match="props must be an object"):
            R.validate_worker_request({**base, "props": props})
    render_base = {
        "kind": "render",
        "entry": "index.tsx",
        "composition": "Demo",
        "output_name": "render.mkv",
    }
    R.validate_worker_request(render_base)
    R.validate_worker_request({**render_base, "frame_range": [0, 10]})
    with pytest.raises(RemotionProtocolError, match="composition id"):
        R.validate_worker_request({**render_base, "composition": ""})
    for output_name in ("../escape.mkv", "/tmp/out.mkv", "a/b.mkv", ""):
        with pytest.raises(RemotionProtocolError, match="safe filename"):
            R.validate_worker_request({**render_base, "output_name": output_name})
    for frame_range in ([-1, 2], [5, 5], [7, 2], [0], [0, 2, 4], [True, 3], [0, 1.5]):
        with pytest.raises(RemotionProtocolError, match="frame_range"):
            R.validate_worker_request({**render_base, "frame_range": frame_range})
    with pytest.raises(RemotionProtocolError, match="not valid JSON|Non-finite"):
        R.validate_worker_request({**base, "props": {"x": math.nan}})
    with pytest.raises(RemotionProtocolError, match="not valid JSON|Unsupported JSON value"):
        R.validate_worker_request({**base, "props": {"x": object()}})
    with pytest.raises(RemotionProtocolError, match="Non-string key"):
        R.validate_worker_request({**base, "props": {1: "x"}})

    out_dir = tmp_path / "renders"
    out_dir.mkdir()
    output = out_dir / "composition.mkv"
    events: list[dict] = []
    rendered = R.render_composition(
        project,
        "Demo",
        output,
        props={"label": "A"},
        frame_range=(3, 5),
        codec="prores4444",
        pixel_format="yuva444p10le",
        transparent=True,
        muted=True,
        runtime_dir=runtime,
        node=NODE,
        browser=browser,
        worker_script=render_stub,
        on_event=events.append,
    )
    assert output.is_file()
    assert output.suffix == ".mkv"
    assert [path.name for path in out_dir.iterdir()] == ["composition.mkv"]
    assert rendered["output"] == str(output)
    assert rendered["bytes"] == output.stat().st_size
    assert rendered["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert rendered["composition"] == "Demo"
    assert rendered["runtime_version"] == REMOTION_VERSION
    assert rendered["pinned_version"] == REMOTION_VERSION
    assert rendered["protocol"] == WORKER_PROTOCOL
    assert rendered["sandbox"] == sandbox
    assert rendered["source_fingerprint"] == fingerprint
    assert [event["type"] for event in rendered["events"]] == [
        "ready",
        "progress",
        "result",
    ]
    assert [event["type"] for event in events] == ["ready", "progress", "result"]
    payload = json.loads(output.read_text(encoding="utf8"))
    assert payload["composition"] == "Demo"
    assert payload["props"] == {"label": "A"}
    assert payload["frame_range"] == [3, 5]
    assert payload["codec"] == "prores4444"
    assert payload["pixel_format"] == "yuva444p10le"
    assert payload["transparent"] is True
    assert payload["muted"] is True
    assert payload["protocol"] == WORKER_PROTOCOL
    assert payload["expected_version"] == REMOTION_VERSION
    assert payload["project_dir"] == "/project"
    assert payload["runtime_dir"] == "/runtime"
    assert payload["work_dir"] == "/work"
    assert payload["output_dir"] == "/work/out"
    assert payload["entry"] == "index.tsx"
    assert len(payload["idempotency_key"]) == 64
    assert payload["policy"] == {
        "network": "deny",
        "project_filesystem": "read-only",
        "runtime_filesystem": "read-only",
        "work_filesystem": "read-write",
        "secrets": "scrubbed",
        "sandbox": sandbox,
    }
    assert rendered["result"]["output"] == "render.mkv"
    assert rendered["result"]["bytes"] == output.stat().st_size

    second = out_dir / "second.mkv"
    repeat = R.render_composition(
        project,
        "Demo",
        second,
        props={"label": "A"},
        frame_range=(3, 5),
        codec="prores4444",
        pixel_format="yuva444p10le",
        transparent=True,
        muted=True,
        runtime_dir=runtime,
        node=NODE,
        browser=browser,
        worker_script=render_stub,
    )
    assert json.loads(second.read_text(encoding="utf8"))["idempotency_key"] == payload[
        "idempotency_key"
    ]
    assert repeat["sha256"] == hashlib.sha256(second.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        R.render_composition(
            project,
            "Demo",
            second,
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=render_stub,
            overwrite=False,
        )
    with pytest.raises(RemotionError, match="Output directory does not exist"):
        R.render_composition(
            project,
            "Demo",
            tmp_path / "missing-dir" / "out.mkv",
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=render_stub,
        )
    with pytest.raises(RemotionError, match="Composition id"):
        R.render_composition(
            project,
            "",
            out_dir / "empty.mkv",
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=render_stub,
        )

    def render_mode(mode: str, *, target: str = "mode.mkv", **kwargs):
        stub = _write_stub(
            tmp_path / f"render_mode_{mode}.mjs",
            RENDER_STUB.replace(
                'const mode = process.argv[2] || "ok";',
                f"const mode = {json.dumps(mode)};",
            ),
        )
        return R.render_composition(
            project,
            "Demo",
            out_dir / target,
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=stub,
            **kwargs,
        )

    with pytest.raises(RemotionWorkerError) as mode_error:
        render_mode("worker-error")
    assert mode_error.value.code == "render_failed"
    assert mode_error.value.retryable is False
    with pytest.raises(RemotionWorkerError) as crash_error:
        render_mode("crash")
    assert crash_error.value.code == "worker_exit"
    assert crash_error.value.retryable is True
    assert crash_error.value.events[-1]["type"] == "ready"
    with pytest.raises(RemotionProtocolError, match="did not write declared output"):
        render_mode("missing-output")
    with pytest.raises(RemotionProtocolError, match="escapes the sandboxed output"):
        render_mode("escape-output")
    with pytest.raises(RemotionTimeoutError):
        render_mode("hang", timeout=0.25)
    with pytest.raises(RemotionProtocolError, match="frame_range"):
        R.render_composition(
            project,
            "Demo",
            out_dir / "bad-range.mkv",
            frame_range=(5, 2),
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=render_stub,
        )
    assert not (out_dir / "mode.mkv").exists()
    assert not (tmp_path / "escape.mkv").exists()
    assert {path.name for path in out_dir.iterdir()} == {"composition.mkv", "second.mkv"}


SANDBOX_STUB = """
import fs from "node:fs";
import net from "node:net";
import path from "node:path";

const req = JSON.parse(fs.readFileSync(0, "utf8"));
const [portArg, hostPath, marker] = process.argv.slice(2);
console.log(JSON.stringify({type: "ready", protocol: req.protocol, remotion_version: req.expected_version}));

function attempt(name, fn) {
  try {
    const value = fn();
    return {name, ok: true, value};
  } catch (error) {
    return {name, ok: false, error: error.code || String(error)};
  }
}

const observations = {};
observations.cwd = process.cwd();
observations.probe = req.probe;
observations.env_keys = Object.keys(process.env).sort();
observations.secret_found = Object.values(process.env).some((value) =>
  String(value).includes(marker)
);
observations.home = process.env.HOME;
observations.tmpdir = process.env.TMPDIR;
observations.paths = {
  project_dir: req.project_dir,
  runtime_dir: req.runtime_dir,
  work_dir: req.work_dir,
  output_dir: req.output_dir,
};
const projectEntry = path.join(req.project_dir, "index.tsx");
const runtimePackage = path.join(req.runtime_dir, "node_modules", "remotion", "package.json");
observations.attempts = [
  attempt("read_project_entry", () => fs.readFileSync(projectEntry, "utf8").length),
  attempt("read_runtime_package", () => JSON.parse(fs.readFileSync(runtimePackage, "utf8")).version),
  attempt("write_project", () => fs.writeFileSync(path.join(req.project_dir, "tamper.txt"), "bad")),
  attempt("write_runtime", () => fs.writeFileSync(path.join(req.runtime_dir, "tamper.txt"), "bad")),
  attempt("write_work", () => fs.writeFileSync(path.join(req.work_dir, "probe.txt"), "work")),
  attempt("write_output", () => fs.writeFileSync(path.join(req.output_dir, "probe.bin"), "out")),
  attempt("read_host_tmp", () => fs.readFileSync(hostPath, "utf8")),
  attempt("read_etc_passwd", () => fs.readFileSync("/etc/passwd", "utf8")),
];
const network = await new Promise((resolve) => {
  const socket = net.connect({host: "127.0.0.1", port: Number(portArg)});
  const timer = setTimeout(() => {
    socket.destroy();
    resolve({ok: false, error: "timeout"});
  }, 700);
  socket.once("connect", () => {
    clearTimeout(timer);
    socket.end();
    resolve({ok: true});
  });
  socket.once("error", (error) => {
    clearTimeout(timer);
    resolve({ok: false, error: error.code || String(error)});
  });
});
observations.network = network;
console.log(JSON.stringify({type: "result", ok: true, observations}));
"""

LEAK_STUB = """
import fs from "node:fs";
const req = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify({type: "ready", protocol: req.protocol, remotion_version: req.expected_version}));
const value = process.env.OPENSCISSORS_SECRET || "NO_SECRET";
console.error("worker stderr=" + value);
console.log(JSON.stringify({type: "error", code: "leak_check", message: "worker message=" + value}));
process.exit(1);
"""


def test_worker_secret_scrubbing_network_and_file_restrictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _require_strict_sandbox()
    project, runtime, browser = _prepare_worker_project(tmp_path, "sandbox_project")
    sandbox_stub = _write_stub(tmp_path / "sandbox_stub.mjs", SANDBOX_STUB)
    leak_stub = _write_stub(tmp_path / "leak_stub.mjs", LEAK_STUB)
    R.trust_project(project)

    secret = "s3cr3t-marker-4f1b9c"
    monkeypatch.setenv("OPENSCISSORS_SECRET", secret)
    monkeypatch.setenv("CLOUD_API_TOKEN", secret + "-cloud")
    host_secret = tmp_path / "host-secret.txt"
    host_secret.write_text("host-only-secret", encoding="utf8")

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    accepted: list[tuple[str, int]] = []
    stop = threading.Event()

    def accept_loop() -> None:
        while not stop.is_set():
            try:
                connection, address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            accepted.append((str(address[0]), int(address[1])))
            connection.close()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        report = R.run_worker_request(
            project,
            {"kind": "probe", "entry": "index.tsx", "probe": {"check": "sandbox"}},
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=sandbox_stub,
            worker_args=(str(port), str(host_secret), secret),
        )
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=2.0)
    assert accepted == []

    observations = report["result"]["observations"]
    assert report["sandbox"] == sandbox
    assert observations["probe"] == {"check": "sandbox"}
    assert observations["secret_found"] is False
    assert set(observations["env_keys"]) <= {
        "HOME",
        "LANG",
        "LC_ALL",
        "PATH",
        "PWD",
        "TMPDIR",
        "TZ",
    }
    assert "OPENSCISSORS_SECRET" not in observations["env_keys"]
    assert "CLOUD_API_TOKEN" not in observations["env_keys"]
    assert observations["cwd"] == "/work"
    assert observations["home"] == "/work/home"
    assert observations["tmpdir"] == "/work/tmp"
    assert observations["paths"] == {
        "project_dir": "/project",
        "runtime_dir": "/runtime",
        "work_dir": "/work",
        "output_dir": "/work/out",
    }
    assert observations["network"] == {"ok": False, "error": "ENETUNREACH"} or (
        observations["network"]["ok"] is False
        and observations["network"]["error"] != "timeout"
    )
    attempts = {item["name"]: item for item in observations["attempts"]}
    assert attempts["read_project_entry"]["ok"] is True
    assert attempts["read_project_entry"]["value"] > 0
    assert attempts["read_runtime_package"] == {
        "name": "read_runtime_package",
        "ok": True,
        "value": REMOTION_VERSION,
    }
    assert attempts["write_project"]["ok"] is False
    assert attempts["write_runtime"]["ok"] is False
    assert attempts["write_work"]["ok"] is True
    assert attempts["write_output"]["ok"] is True
    assert attempts["read_host_tmp"]["ok"] is False
    assert attempts["read_etc_passwd"]["ok"] is False
    assert not (project / "tamper.txt").exists()
    assert not (runtime / "tamper.txt").exists()
    assert not (project / "probe.txt").exists()
    assert not (runtime / "probe.txt").exists()

    with pytest.raises(RemotionWorkerError) as leak_error:
        R.run_worker_request(
            project,
            {"kind": "probe", "entry": "index.tsx"},
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=leak_stub,
        )
    error = leak_error.value
    assert error.code == "leak_check"
    assert "NO_SECRET" in str(error)
    assert "worker message=NO_SECRET" in str(error)
    assert secret not in str(error)
    assert error.stderr is not None and "NO_SECRET" in error.stderr
    assert secret not in error.stderr
    rendered_events = json.dumps(error.events, sort_keys=True)
    assert "NO_SECRET" in rendered_events
    assert secret not in rendered_events

    with pytest.raises(RemotionError, match="positive and finite"):
        R.run_worker_request(
            project,
            {"kind": "probe", "entry": "index.tsx"},
            runtime_dir=runtime,
            node=NODE,
            browser=browser,
            worker_script=leak_stub,
            timeout=0,
        )


def _walk_scene_layers(layers: list[dict]) -> list[dict]:
    found: list[dict] = []
    for layer in layers:
        found.append(layer)
        children = layer.get("children")
        if isinstance(children, list):
            found.extend(_walk_scene_layers(children))
    return found


def test_translate_supported_tsx_and_conversion_report(tmp_path: Path) -> None:
    result = translate_tsx(
        NATIVE_TSX,
        composition="Demo",
        width=640,
        height=360,
        fps="30000/1001",
        duration_in_frames=90,
    )
    assert result["schema_version"] == 1
    assert result["composition"] == "Demo"
    assert result["width"] == 640
    assert result["height"] == 360
    assert result["fps"] == "30000/1001"
    assert result["duration_in_frames"] == 90
    assert result["status"] == "translated"
    assert result["execution_mode"] == "native"
    assert result["runtime_required"] is False
    assert result["whole_composition_runtime_required"] is False
    assert result["unsupported"] == []
    assert result["live_subtrees"] == []
    assert result["extensions"] == []
    assert result["warnings"] == [
        "root/Sequence[1]/div[0]: layout-only CSS keys are ignored"
    ]
    assert len(result["source_fingerprint"]) == 64
    assert len(result["translated"]) == 9
    tags = [entry["tag"] for entry in result["translated"]]
    assert tags == [
        "Solid",
        "div.backgroundColor",
        "div",
        "div",
        "Sequence",
        "Chart",
        "Img",
        "div.backgroundColor",
        "AbsoluteFill",
    ]
    kinds = {entry["kind"] for entry in result["translated"]}
    assert kinds == {"solid", "rect", "text", "group", "sequence", "chart", "image"}
    for entry in result["translated"]:
        assert entry["editable_fields"]
        assert entry["layer_id"]
        assert entry["path"]

    report = result["report"]
    assert report["summary"] == {
        "native": "translated",
        "translated_layers": 9,
        "unsupported_count": 0,
        "live_subtrees": 0,
        "runtime_required": False,
        "whole_composition_runtime_required": False,
    }
    assert report["translated"] == result["translated"]
    assert report["warnings"] == result["warnings"]
    assert "fill" in report["editable_fields"]
    assert "text" in report["editable_fields"]
    assert "chart" in report["editable_fields"]
    assert "from_frame" in report["editable_fields"]
    assert report["execution_boundary"] == {
        "native_layers": True,
        "live_subtrees": 0,
        "frozen_fallback_required": False,
        "extensions": [],
    }
    assert report["provenance"]["source_fingerprint"] == result["source_fingerprint"]
    assert report["provenance"]["remotion_version"] == REMOTION_VERSION
    assert report["provenance"]["translation"] == "static-jsx-subset"
    assert result["frozen_plan"]["required"] is False
    assert result["frozen_plan"]["reason"] is None
    assert result["frozen_plan"]["playback_only"] is True

    scene = validate_scene(result["native_scene"])
    assert scene.width == 640
    assert scene.height == 360
    assert str(scene.fps) == "30000/1001"
    assert scene.duration_in_frames == 90
    assert scene.id == "translated_Demo"
    assert validate_scene(json.loads(canonical_scene_json(scene))) == scene
    scene_path = tmp_path / "translated.scene.json"
    dump_scene(scene, scene_path)
    loaded = load_scene(scene_path)
    assert loaded == scene
    assert json.loads(canonical_scene_json(loaded)) == result["native_scene"]
    layers = _walk_scene_layers(result["native_scene"]["layers"])
    by_id = {layer["id"]: layer for layer in layers}
    assert len(by_id) == len(layers)
    sequence = next(layer for layer in layers if layer["kind"] == "sequence")
    assert sequence["from_frame"] == 5
    assert sequence["duration_in_frames"] == 20
    background = by_id["jsx_001_background"]
    assert background["kind"] == "rect"
    opacity = background["transform"]["opacity"]
    assert opacity["kind"] == "track"
    assert opacity["extrapolate"] == "clamp"
    assert [key["at"] for key in opacity["keys"]] == [0, 30]
    assert [key["value"] for key in opacity["keys"]] == [0, 1]
    chart = next(layer for layer in layers if layer["kind"] == "chart")
    assert chart["chart"] == "bar"
    assert [(point["label"], point["value"]) for point in chart["data"]] == [
        ("A", 3),
        ("B", 5),
    ]
    image = next(layer for layer in layers if layer["kind"] == "image")
    assert image["fit"] == "contain"
    assert [entry["path"] for entry in result["native_scene"]["assets"]] == ["logo.png"]
    assert result["native_scene"]["assets"][0]["kind"] == "image"
    assert result["native_scene"]["assets"][0]["id"] == image["asset"]

    props_source = """\
import React from 'react';
import { AbsoluteFill } from 'remotion';
export const Demo = () => {
  return (
    <AbsoluteFill style={{backgroundColor: '#000000'}}>
      <div style={{position: 'absolute', left: 10, top: 10, width: 200, height: 40}}>{props.label}</div>
    </AbsoluteFill>
  );
};
"""
    props_result = translate_tsx(
        props_source,
        composition="PropsDemo",
        props={"label": "Hello", "count": 3, "flag": True},
    )
    assert props_result["status"] == "translated"
    assert props_result["props"] == {"label": "Hello", "count": 3, "flag": True}
    props_scene = validate_scene(props_result["native_scene"])
    assert set(props_scene.props) == {"label"}
    spec = props_scene.props["label"]
    assert spec.type == "string"
    assert spec.default == "Hello"
    text_layer = next(
        layer
        for layer in _walk_scene_layers(props_result["native_scene"]["layers"])
        if layer["kind"] == "text"
    )
    assert text_layer["text"] == "{label}"
    assert "root/div[0]: layout-only CSS keys are ignored" in props_result["warnings"]

    live_source = """\
import React from 'react';
import { AbsoluteFill, Sequence, Lottie } from 'remotion';
export const Demo = () => {
  return (
    <AbsoluteFill style={{backgroundColor: '#000000'}}>
      <Sequence from={5} durationInFrames={10}>
        <div style={{position: 'absolute', left: 10, top: 10, width: 50, height: 50, backgroundColor: '#FF0000'}}>Hi</div>
      </Sequence>
      <Sequence from={20} durationInFrames={10}>
        <Lottie animationData={{v: '5', layers: []}} />
      </Sequence>
    </AbsoluteFill>
  );
};
"""
    partial = translate_tsx(
        live_source,
        composition="Live",
        width=640,
        height=360,
        duration_in_frames=60,
    )
    assert partial["status"] == "partial"
    assert partial["execution_mode"] == "native_with_live_subtrees"
    assert partial["runtime_required"] is True
    assert partial["whole_composition_runtime_required"] is False
    assert partial["native_scene"] is not None
    validate_scene(partial["native_scene"])
    assert len(partial["live_subtrees"]) == 1
    live = partial["live_subtrees"][0]
    assert live["tag"] == "Lottie"
    assert live["extension"] == "lottie"
    assert live["separable"] is True
    assert live["execution_mode"] == "managed"
    assert live["fallback"] == "frozen"
    assert live["editable_fields"] == ["placement", "transform", "box"]
    assert partial["unsupported"][0]["tag"] == "Lottie"
    assert partial["unsupported"][0]["separable"] is True
    assert [entry["id"] for entry in partial["extensions"]] == ["lottie"]
    assert partial["report"]["execution_boundary"]["native_layers"] is True
    assert partial["report"]["execution_boundary"]["live_subtrees"] == 1
    assert partial["report"]["execution_boundary"]["frozen_fallback_required"] is True
    assert partial["frozen_plan"]["required"] is True
    assert "separable runtime-dependent subtrees" in partial["frozen_plan"]["reason"]

    whole_source = """\
import React from 'react';
import { AbsoluteFill, Lottie } from 'remotion';
export const Demo = () => {
  return (
    <AbsoluteFill style={{backgroundColor: '#000000'}}>
      <Lottie animationData={{v: '5', layers: []}} />
    </AbsoluteFill>
  );
};
"""
    whole = translate_tsx(whole_source, composition="Whole")
    assert whole["status"] == "runtime_required"
    assert whole["execution_mode"] == "frozen_fallback"
    assert whole["runtime_required"] is True
    assert whole["whole_composition_runtime_required"] is True
    assert whole["native_scene"] is None
    assert [item["kind"] for item in whole["translated"]] == ["rect"]
    assert whole["report"]["summary"]["translated_layers"] == 1
    assert whole["report"]["summary"]["native"] == "runtime_required"
    assert whole["unsupported"][0]["extension"] == "lottie"
    assert whole["unsupported"][0]["separable"] is False
    assert [entry["id"] for entry in whole["extensions"]] == ["lottie"]
    assert whole["frozen_plan"]["required"] is True
    assert whole["frozen_plan"]["timing"] == {
        "width": 1280,
        "height": 720,
        "fps": "30",
        "duration_in_frames": 90,
    }
    assert whole["frozen_plan"]["alpha"] is True
    assert whole["frozen_plan"]["audio"] is False
    assert whole["frozen_plan"]["playback_only"] is True
    assert whole["report"]["execution_boundary"]["native_layers"] is False
    assert whole["report"]["execution_boundary"]["frozen_fallback_required"] is True

    hook_source = """\
import React, { useState } from 'react';
import { AbsoluteFill, Solid } from 'remotion';
export const Demo = () => {
  const [count] = useState(0);
  const now = Date.now();
  return <AbsoluteFill><Solid color="#FF0000" /></AbsoluteFill>;
};
"""
    hook = translate_tsx(hook_source, composition="Hook")
    assert hook["status"] == "runtime_required"
    assert hook["execution_mode"] == "frozen_fallback"
    assert hook["native_scene"] is None
    assert hook["whole_composition_runtime_required"] is True
    assert {item["reason"] for item in hook["unsupported"]} == {
        "React hook requires runtime",
        "non-deterministic runtime value",
    }
    assert all(item["path"] == "component_body" for item in hook["unsupported"])
    assert hook["report"]["execution_boundary"]["native_layers"] is False
    assert hook["frozen_plan"]["required"] is True
    assert hook["frozen_plan"]["reason"]

    dom_source = """\
import React from 'react';
import { AbsoluteFill, Solid } from 'remotion';
export const Demo = () => {
  const width = document.body.clientWidth;
  return <AbsoluteFill><Solid color="#FF0000" /></AbsoluteFill>;
};
"""
    dom = translate_tsx(dom_source, composition="Dom")
    assert dom["execution_mode"] == "frozen_fallback"
    assert dom["native_scene"] is None
    assert "browser DOM access" in {item["reason"] for item in dom["unsupported"]}

    unparsed = translate_tsx("const x = 1;", composition="Bad")
    assert unparsed["status"] == "unparsed"
    assert unparsed["execution_mode"] == "frozen_fallback"
    assert unparsed["runtime_required"] is True
    assert unparsed["whole_composition_runtime_required"] is True
    assert unparsed["native_scene"] is None
    assert unparsed["unsupported"] == []
    assert unparsed["report"]["summary"] == "source could not be statically parsed"
    assert unparsed["frozen_plan"]["required"] is True
    assert "No component declaration" in unparsed["report"]["reason"]

    with pytest.raises(TranslationError, match="positive"):
        translate_tsx(NATIVE_TSX, width=0)
    with pytest.raises(TranslationError, match="positive"):
        translate_tsx(NATIVE_TSX, height=0)
    with pytest.raises(TranslationError, match="positive"):
        translate_tsx(NATIVE_TSX, duration_in_frames=0)

    project = _write_project(
        tmp_path / "translate_project",
        source="require('fs').writeFileSync('executed-marker.txt', 'bad');\n" + NATIVE_TSX,
        input_props={"label": "From input props"},
    )
    originals = {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }
    fingerprint = R.project_fingerprint(project)
    translated = translate_project(
        project,
        composition="Demo",
        width=640,
        height=360,
        fps="30000/1001",
        duration_in_frames=90,
    )
    assert translated["status"] == "translated"
    assert translated["source_fingerprint"] == fingerprint
    assert translated["props"] == {"label": "From input props"}
    assert translated["project"] == str(project.resolve())
    assert translated["entry"] == "index.tsx"
    assert translated["originals_modified"] is False
    assert translated["originals"]["lockfiles"] == ["package-lock.json"]
    assert translated["originals"]["entry_sha256"] == hashlib.sha256(
        originals["index.tsx"]
    ).hexdigest()
    assert {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    } == originals
    assert not (project / "executed-marker.txt").exists()

    override = translate_project(project, props={"label": "Override"})
    assert override["props"] == {"label": "Override"}
    assert override["source_fingerprint"] == fingerprint
    with pytest.raises(RemotionError, match="Missing Remotion entry"):
        translate_project(project, entry="missing.tsx")


def test_extension_boundaries_lottie_canvas_webgl_maps_charts_third_party(
    tmp_path: Path,
) -> None:
    report = extension_report()
    assert [entry["id"] for entry in report] == [
        "charts",
        "shapes-paths",
        "lottie",
        "canvas",
        "webgl-three",
        "maps",
        "third-party",
    ]
    assert len(report) == 7
    by_id = {entry["id"]: entry for entry in report}
    assert by_id["charts"]["execution_mode"] == "native"
    assert by_id["charts"]["fallback"] is None
    assert by_id["shapes-paths"]["execution_mode"] == "native"
    assert by_id["shapes-paths"]["fallback"] is None
    for identifier in ("lottie", "canvas", "webgl-three", "maps", "third-party"):
        assert by_id[identifier]["execution_mode"] == "managed"
        assert by_id[identifier]["fallback"] == "frozen"
        assert by_id[identifier]["native_equivalent"] is None or identifier == "maps"
    assert by_id["maps"]["native_equivalent"] == "Static map image via ImageLayer when pre-rendered"
    assert all(by_id[identifier]["editable_fields"] for identifier in by_id)
    assert "charts" in by_id["charts"]["known_differences"].lower()

    aliases = {
        "chart": "charts",
        "charts-native": "charts",
        "charts": "charts",
        "shapes": "shapes-paths",
        "paths": "shapes-paths",
        "shapes-paths": "shapes-paths",
        "three": "webgl-three",
        "webgl": "webgl-three",
        "webgl-three": "webgl-three",
        "map": "maps",
        "maps": "maps",
        "third-party-package": "third-party",
        "third-party": "third-party",
        "LOTTIE": "lottie",
        "Canvas": "canvas",
    }
    for alias, expected in aliases.items():
        boundary = extension_boundary(alias)
        assert boundary["id"] == expected
        assert boundary == by_id[expected]
    boundary_copy = extension_boundary("lottie")
    boundary_copy["editable_fields"].append("tampered")
    assert "tampered" not in extension_boundary("lottie")["editable_fields"]
    with pytest.raises(RemotionError, match="Unknown extension boundary"):
        extension_boundary("unknown-extension")
    with pytest.raises(RemotionError, match="Unknown extension boundary"):
        extension_boundary("mapping")

    extension_tags = [
        ("Lottie", "lottie"),
        ("Canvas", "canvas"),
        ("ThreeCanvas", "webgl-three"),
        ("Map", "maps"),
        ("FancyWidget", "third-party"),
    ]
    for tag, extension in extension_tags:
        source = f"""\
import React from 'react';
import {{ AbsoluteFill, Sequence }} from 'remotion';
export const Demo = () => {{
  return (
    <AbsoluteFill style={{{{backgroundColor: '#000000'}}}}>
      <Sequence from={{0}} durationInFrames={{10}}>
        <div style={{{{position: 'absolute', left: 10, top: 10, width: 50, height: 50, backgroundColor: '#FF0000'}}}}>Hi</div>
      </Sequence>
      <Sequence from={{10}} durationInFrames={{10}}>
        <{tag} />
      </Sequence>
    </AbsoluteFill>
  );
}};
"""
        translated = translate_tsx(
            source,
            composition=f"Ext_{extension}",
            width=640,
            height=360,
            duration_in_frames=30,
        )
        assert translated["status"] == "partial"
        assert translated["execution_mode"] == "native_with_live_subtrees"
        assert translated["whole_composition_runtime_required"] is False
        assert translated["native_scene"] is not None
        live = translated["live_subtrees"]
        assert len(live) == 1
        assert live[0]["tag"] == tag
        assert live[0]["extension"] == extension
        assert live[0]["separable"] is True
        assert live[0]["execution_mode"] == "managed"
        assert live[0]["fallback"] == "frozen"
        assert live[0]["editable_fields"] == (
            by_id[extension]["editable_fields"]
        )
        assert [entry["id"] for entry in translated["extensions"]] == [extension]
        assert translated["frozen_plan"]["required"] is True

    native_source = """\
import React from 'react';
import { AbsoluteFill, Chart } from 'remotion';
export const Demo = () => {
  return (
    <AbsoluteFill style={{backgroundColor: '#000000'}}>
      <Chart chart="pie" data={[{label: 'A', value: 2}, {label: 'B', value: 6}]} style={{left: 20, top: 20, width: 200, height: 200}} />
    </AbsoluteFill>
  );
};
"""
    native = translate_tsx(native_source, composition="Pie", width=640, height=360)
    assert native["status"] == "translated"
    assert native["execution_mode"] == "native"
    assert native["extensions"] == []
    assert native["frozen_plan"]["required"] is False
    chart = next(
        layer
        for layer in _walk_scene_layers(native["native_scene"]["layers"])
        if layer["kind"] == "chart"
    )
    assert chart["chart"] == "pie"
    assert len(chart["data"]) == 2
    assert extension_boundary("charts")["execution_mode"] == "native"
    assert extension_boundary("shapes-paths")["native_equivalent"] == (
        "RectLayer, EllipseLayer, PathLayer, SvgLayer"
    )

    root = tmp_path / "frozen_extensions"
    root.mkdir()
    (root / "index.tsx").write_text("export const Demo = () => null;\n", encoding="utf8")
    fingerprint = R.project_fingerprint(root)
    image = tmp_path / "extension-frame.png"
    Image.new("RGBA", (32, 18), (12, 34, 56, 200)).save(image)
    artifacts = {}
    for extension in ("lottie", "canvas", "webgl-three", "maps", "third-party"):
        artifacts[extension] = create_frozen_fallback(
            root,
            composition=f"Ext_{extension}",
            source_fingerprint=fingerprint,
            media=image,
            fps="30",
            duration_in_frames=30,
            editable_fields=extension_boundary(extension)["editable_fields"],
        )
        assert artifacts[extension]["playback_only"] is True
        assert artifacts[extension]["alpha"] is True
        assert artifacts[extension]["media_kind"] == "image"
        assert artifacts[extension]["remotion_version"] == REMOTION_VERSION
    listed = list_frozen(root)
    assert len(listed) == 5
    assert {entry["composition"] for entry in listed} == {
        f"Ext_{extension}" for extension in artifacts
    }
    assert all(entry["stale"] is False for entry in listed)
    assert all(entry["playback_only"] is True for entry in listed)
    for extension, artifact in artifacts.items():
        plan = frozen_playback_plan(artifact["metadata_path"], root)
        assert plan["composition"] == f"Ext_{extension}"
        assert plan["media_kind"] == "image"
        assert plan["playback_only"] is True
        assert plan["can_rebake"] is True
        assert plan["editable_fields"] == extension_boundary(extension)["editable_fields"]
        assert "playback only" in plan["note"]


def test_frozen_stale_detection_and_rebake(tmp_path: Path) -> None:
    root = tmp_path / "frozen_project"
    root.mkdir()
    (root / "index.tsx").write_text("export const Demo = () => null;\n", encoding="utf8")
    fingerprint = R.project_fingerprint(root)

    alpha_image = tmp_path / "alpha.png"
    alpha = Image.new("RGBA", (16, 10), (255, 0, 0, 128))
    alpha.putpixel((0, 0), (0, 0, 0, 0))
    alpha.save(alpha_image)
    opaque_image = tmp_path / "opaque.png"
    Image.new("RGB", (20, 12), (0, 128, 255)).save(opaque_image)
    audio_path = tmp_path / "tone.wav"
    with wave.open(str(audio_path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(b"".join(int(1000 * math.sin(i / 4)).to_bytes(2, "little", signed=True) for i in range(800)))

    with pytest.raises(ValidationError):
        create_frozen_fallback(
            root,
            composition="Bad",
            source_fingerprint="not-a-fingerprint",
            media=alpha_image,
        )
    with pytest.raises(RemotionError, match="duration_in_frames"):
        create_frozen_fallback(
            root,
            composition="Bad",
            source_fingerprint=fingerprint,
            media=alpha_image,
            duration_in_frames=0,
        )
    with pytest.raises(RemotionError, match="fps must be positive"):
        create_frozen_fallback(
            root,
            composition="Bad",
            source_fingerprint=fingerprint,
            media=alpha_image,
            fps="0",
        )
    with pytest.raises(RemotionError, match="kind mismatch"):
        create_frozen_fallback(
            root,
            composition="Bad",
            source_fingerprint=fingerprint,
            media=alpha_image,
            media_kind="audio",
        )
    with pytest.raises((FileNotFoundError, RemotionError)):
        create_frozen_fallback(
            root,
            composition="Bad",
            source_fingerprint=fingerprint,
            media=tmp_path / "missing.png",
        )

    created = create_frozen_fallback(
        root,
        composition="FrozenComp",
        source_fingerprint=fingerprint,
        media=alpha_image,
        fps="30000/1001",
        duration_in_frames=45,
        editable_fields=("placement", "opacity"),
    )
    assert created["schema_version"] == 1
    assert created["source_fingerprint"] == fingerprint
    assert created["source_entry"] == "index.tsx"
    assert created["media_kind"] == "image"
    assert created["alpha"] is True
    assert created["has_audio"] is False
    assert created["width"] == 16
    assert created["height"] == 10
    assert created["fps"] == "30000/1001"
    assert created["duration_in_frames"] == 45
    assert created["playback_only"] is True
    assert created["editable_fields"] == ["placement", "opacity"]
    assert created["rebakes"] == 0
    assert created["remotion_version"] == REMOTION_VERSION
    metadata_path = Path(created["metadata_path"])
    media_path = Path(created["media_path"])
    assert metadata_path.is_file()
    assert media_path.is_file()
    assert metadata_path.name.endswith(".frozen.json")
    assert metadata_path.parent.name == fingerprint[:16]
    assert metadata_path.parent.parent.name == "FrozenComp"
    assert metadata_path.parent.parent.parent.name == "frozen"
    assert metadata_path.parent.parent.parent.parent.name == "motion-media"
    relative = created["relative_media_path"]
    assert relative == f"motion-media/frozen/FrozenComp/{fingerprint[:16]}/{created['media_sha256'][:16]}.png"
    assert (root / relative).read_bytes() == alpha_image.read_bytes()
    saved = json.loads(metadata_path.read_text(encoding="utf8"))
    assert saved["media_path"] == relative
    assert saved["media_kind"] == "image"
    assert saved["alpha"] is True
    assert saved["has_audio"] is False
    assert saved["fps"] == "30000/1001"
    assert saved["duration_in_frames"] == 45
    assert saved["editable_fields"] == ["placement", "opacity"]
    assert saved["source_fingerprint"] == fingerprint
    assert "directory" not in saved

    duplicate = create_frozen_fallback(
        root,
        composition="FrozenComp",
        source_fingerprint=fingerprint,
        media=alpha_image,
        fps="30000/1001",
        duration_in_frames=45,
        editable_fields=("placement", "opacity"),
    )
    assert duplicate["metadata_path"] == created["metadata_path"]
    assert duplicate["media_path"] == created["media_path"]
    assert duplicate["media_sha256"] == created["media_sha256"]

    metadata, loaded_media, info = load_frozen_artifact(root, metadata_path)
    assert isinstance(metadata, FrozenMetadata)
    assert metadata.composition == "FrozenComp"
    assert metadata.media_path == relative
    assert loaded_media == media_path.resolve()
    assert info["media_exists"] is True
    assert info["media_integrity"] is True
    assert info["metadata"]["alpha"] is True
    assert info["metadata"]["has_audio"] is False

    fresh = frozen_status(root, metadata_path)
    assert fresh["stale"] is False
    assert fresh["source_changed"] is False
    assert fresh["reasons"] == []
    assert fresh["recorded_fingerprint"] == fingerprint
    assert fresh["current_fingerprint"] == fingerprint
    assert fresh["media_exists"] is True
    assert fresh["media_integrity"] is True
    assert fresh["playback_only"] is True
    assert fresh["editable_fields"] == ["placement", "opacity"]
    listed = list_frozen(root)
    assert len(listed) == 1
    assert listed[0]["composition"] == "FrozenComp"
    assert listed[0]["stale"] is False
    assert listed[0]["alpha"] is True
    assert listed[0]["has_audio"] is False
    assert listed[0]["width"] == 16
    assert listed[0]["height"] == 10
    plan = frozen_playback_plan(metadata_path, root)
    assert plan["composition"] == "FrozenComp"
    assert plan["media_path"] == str(media_path.resolve())
    assert plan["media_kind"] == "image"
    assert plan["playback_only"] is True
    assert plan["editable_fields"] == ["placement", "opacity"]
    assert plan["can_rebake"] is True

    audio = create_frozen_fallback(
        root,
        composition="AudioComp",
        source_fingerprint=fingerprint,
        media=audio_path,
        fps=30,
        duration_in_frames=12,
    )
    assert audio["media_kind"] == "audio"
    assert audio["alpha"] is False
    assert audio["has_audio"] is True
    assert audio["width"] == 1
    assert audio["height"] == 1
    audio_loaded = load_frozen_artifact(root, audio["metadata_path"])[0]
    assert audio_loaded.media_kind == "audio"
    assert audio_loaded.has_audio is True
    assert audio_loaded.alpha is False
    assert frozen_playback_plan(audio["metadata_path"], root)["media_kind"] == "audio"
    opaque = create_frozen_fallback(
        root,
        composition="OpaqueComp",
        source_fingerprint=fingerprint,
        media=opaque_image,
    )
    assert opaque["media_kind"] == "image"
    assert opaque["alpha"] is False
    assert opaque["has_audio"] is False
    assert opaque["width"] == 20
    assert opaque["height"] == 12
    assert frozen_status(root, opaque["metadata_path"])["stale"] is False

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    video_only = tmp_path / "frozen-video.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=32x18:r=10:d=0.4",
            "-an",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(video_only),
        ],
        check=True,
    )
    muxed_video = tmp_path / "frozen-muxed.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=green:s=32x18:r=10:d=0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=0.5",
            "-shortest",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(muxed_video),
        ],
        check=True,
    )
    video_artifact = create_frozen_fallback(
        root,
        composition="VideoComp",
        source_fingerprint=fingerprint,
        media=video_only,
        fps=10,
        duration_in_frames=4,
    )
    assert video_artifact["media_kind"] == "video"
    assert video_artifact["alpha"] is False
    assert video_artifact["has_audio"] is False
    assert video_artifact["width"] == 32
    assert video_artifact["height"] == 18
    assert frozen_playback_plan(video_artifact["metadata_path"], root)["media_kind"] == "video"
    muxed_artifact = create_frozen_fallback(
        root,
        composition="MuxedComp",
        source_fingerprint=fingerprint,
        media=muxed_video,
        fps=10,
        duration_in_frames=5,
    )
    assert muxed_artifact["media_kind"] == "muxed"
    assert muxed_artifact["alpha"] is False
    assert muxed_artifact["has_audio"] is True
    assert muxed_artifact["width"] == 32
    assert muxed_artifact["height"] == 18
    assert frozen_playback_plan(muxed_artifact["metadata_path"], root)["media_kind"] == "muxed"
    kind_list = {entry["composition"]: entry for entry in list_frozen(root)}
    assert kind_list["VideoComp"]["stale"] is False
    assert kind_list["MuxedComp"]["has_audio"] is True

    (root / "index.tsx").write_text(
        "export const Demo = () => 'changed';\n", encoding="utf8"
    )
    changed_fingerprint = R.project_fingerprint(root)
    assert changed_fingerprint != fingerprint
    stale = frozen_status(root, metadata_path)
    assert stale["stale"] is True
    assert stale["source_changed"] is True
    assert stale["recorded_fingerprint"] == fingerprint
    assert stale["current_fingerprint"] == changed_fingerprint
    assert stale["reasons"] == ["source fingerprint changed since the frozen render"]
    assert stale["media_exists"] is True
    assert stale["media_integrity"] is True
    stale_list = list_frozen(root)
    stale_by_comp = {entry["composition"]: entry for entry in stale_list}
    assert stale_by_comp["FrozenComp"]["stale"] is True
    assert stale_by_comp["AudioComp"]["stale"] is True
    assert stale_by_comp["OpaqueComp"]["stale"] is True

    replacement = tmp_path / "replacement.png"
    Image.new("RGB", (16, 10), (10, 20, 30)).save(replacement)
    rebaked = rebake_frozen(root, metadata_path, replacement)
    assert rebaked["rebakes"] == 1
    assert rebaked["previous_metadata_path"] == str(metadata_path.resolve())
    assert rebaked["previous_fingerprint"] == fingerprint
    assert rebaked["source_fingerprint"] == changed_fingerprint
    assert rebaked["media_kind"] == "image"
    assert rebaked["alpha"] is False
    assert rebaked["width"] == 16
    assert rebaked["height"] == 10
    assert rebaked["stale"] is False
    assert rebaked["status"]["stale"] is False
    new_metadata_path = Path(rebaked["metadata_path"])
    assert new_metadata_path != metadata_path
    assert new_metadata_path.parent.name == changed_fingerprint[:16]
    assert metadata_path.is_file()
    assert frozen_status(root, metadata_path)["stale"] is True
    after_rebake = {
        entry["composition"] + ":" + entry["metadata_path"]: entry
        for entry in list_frozen(root)
    }
    assert after_rebake[f"FrozenComp:{metadata_path}"]["stale"] is True
    assert after_rebake[f"FrozenComp:{new_metadata_path}"]["stale"] is False

    new_media = Path(rebaked["media_path"])
    tampered = bytearray(new_media.read_bytes())
    tampered[-1] ^= 0xFF
    new_media.write_bytes(bytes(tampered))
    digest_status = frozen_status(root, new_metadata_path)
    assert digest_status["stale"] is True
    assert digest_status["source_changed"] is False
    assert digest_status["media_exists"] is True
    assert digest_status["media_integrity"] is False
    assert digest_status["reasons"] == ["frozen media digest does not match metadata"]
    new_media.unlink()
    missing_status = frozen_status(root, new_metadata_path)
    assert missing_status["stale"] is True
    assert missing_status["media_exists"] is False
    assert missing_status["media_integrity"] is False
    assert missing_status["reasons"] == ["frozen media file is missing"]
    missing_entry = next(
        entry
        for entry in list_frozen(root)
        if entry["composition"] == "FrozenComp"
        and entry["metadata_path"] == str(new_metadata_path)
    )
    assert missing_entry["stale"] is True

    broken_metadata = new_metadata_path.parent / "broken.frozen.json"
    broken_metadata.write_text('{"schema_version": 2}', encoding="utf8")
    with pytest.raises(ValidationError):
        load_frozen_artifact(root, broken_metadata)
    assert any("error" in entry for entry in list_frozen(root))


def test_inventory_counts_surfaces_and_evidence_refs() -> None:
    inventory = R.load_inventory(refresh=True)
    assert inventory["schema_version"] == 1
    assert inventory["inventory_id"]
    assert inventory["pinned_release"]["version"] == REMOTION_VERSION
    assert inventory["pinned_release"]["version"] == "4.0.549"
    counts = R.inventory_counts(inventory)
    assert counts == {"native": 54, "managed": 9, "frozen": 5, "missing": 5, "total": 73}
    assert inventory["counts"] == counts
    R.validate_inventory(inventory)
    items = inventory["items"]
    assert len(items) == 73
    assert len({item["id"] for item in items}) == 73
    assert [family for family in inventory["families"]] == [
        "composition_timing",
        "design_movement",
        "media_data",
        "extensions",
        "studio_player",
        "rendering_deployment",
    ]
    assert inventory["surfaces"] == [
        "api",
        "player",
        "renderer",
        "cli",
        "studio",
        "package",
    ]
    assert sum(counts[key] for key in ("native", "managed", "frozen", "missing")) == 73
    assert all(item["version"] == REMOTION_VERSION for item in items)
    assert all(item["license"] for item in items)
    assert all(item["cost"] for item in items)
    assert all(item["known_differences"] for item in items)
    assert all(item["test_project"] for item in items if item["execution_mode"] == "native")
    assert all(item["editable_fields"] for item in items if item["execution_mode"] == "native")
    native_items = [item for item in items if item["execution_mode"] == "native"]
    managed_items = [item for item in items if item["execution_mode"] == "managed"]
    frozen_items = [item for item in items if item["execution_mode"] == "frozen"]
    missing_items = [item for item in items if item["execution_mode"] == "missing"]
    assert len(native_items) == 54
    assert len(managed_items) == 9
    assert len(frozen_items) == 5
    assert len(missing_items) == 5
    for item in native_items:
        assert item["evidence_status"] == "tested"
        assert item["coverage_claimed"] is True
        assert item["evidence"].startswith("tests/")
    for item in managed_items:
        assert item["evidence_status"] == "runtime-absent"
        assert item["coverage_claimed"] is False
        assert item["evidence"].startswith("not executed:")
    for item in frozen_items:
        assert item["evidence_status"] == "tested-fallback"
        assert item["coverage_claimed"] is False
        assert item["fallback_verified"] is True
        assert item["evidence"] == (
            "tests/test_remotion_coverage.py::"
            "test_extension_boundaries_lottie_canvas_webgl_maps_charts_third_party"
        )
    for item in missing_items:
        assert item["evidence_status"] == "not-implemented"
        assert item["coverage_claimed"] is False
        assert item["evidence_status"] in inventory["evidence_status_values"]
        assert item["evidence"].startswith("not executed:")

    tree = ast.parse(Path(__file__).read_text(encoding="utf8"))
    test_functions = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    }
    native_tree = ast.parse((ROOT / "tests" / "test_motion_native.py").read_text(encoding="utf8"))
    native_functions = {
        node.name
        for node in native_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    }
    for item in native_items + frozen_items:
        relative_path, function_name = item["evidence"].split("::", 1)
        available = (
            native_functions if relative_path == "tests/test_motion_native.py" else test_functions
        )
        assert (ROOT / relative_path).is_file(), item["evidence"]
        assert function_name in available, item["evidence"]
    expected_coverage_functions = {
        "test_runtime_diagnostics_pinned_no_execution_and_missing_runtime",
        "test_worker_protocol_discover_render_with_stub_runtime_and_isolation",
        "test_worker_secret_scrubbing_network_and_file_restrictions",
        "test_translate_supported_tsx_and_conversion_report",
        "test_extension_boundaries_lottie_canvas_webgl_maps_charts_third_party",
        "test_frozen_stale_detection_and_rebake",
    }
    referenced_coverage = {
        item["evidence"].split("::", 1)[1]
        for item in frozen_items
    }
    assert referenced_coverage == {
        "test_extension_boundaries_lottie_canvas_webgl_maps_charts_third_party"
    }
    assert expected_coverage_functions <= test_functions

    report = R.inventory_report()
    assert report["inventory_id"] == inventory["inventory_id"]
    assert report["pinned_release"]["version"] == REMOTION_VERSION
    assert report["counts"] == counts
    assert sum(report["by_surface"].values()) == 73
    assert report["by_surface"] == {
        "api": 25,
        "player": 3,
        "renderer": 17,
        "cli": 7,
        "studio": 8,
        "package": 13,
    }
    assert set(report["by_family"]) == set(inventory["families"])
    for family, modes in report["by_family"].items():
        assert sum(modes.values()) == sum(
            1 for item in items if item["family"] == family
        )
    assert len(report["claimed_native_items"]) == 54
    assert set(report["claimed_native_items"]) == {item["id"] for item in native_items}
    assert set(report["fallback_verified_items"]) == {item["id"] for item in frozen_items}
    assert report["managed_items_exercised_upstream"] == []
    assert report["exclusions"]
    assert any("AWS Lambda" in entry for entry in report["exclusions"])
    assert any("Live browser Studio GUI" in entry for entry in report["exclusions"])
    assert report["items"] == items

    assert len(R.inventory_query(family="extensions")) == 13
    assert all(
        item["family"] == "extensions"
        for item in R.inventory_query(family="extensions")
    )
    frozen_query = R.inventory_query(execution_mode="frozen")
    assert len(frozen_query) == 5
    assert {item["id"] for item in frozen_query} == {
        "lottie.lottie",
        "canvas.canvas",
        "three.webgl",
        "maps.map-subtree",
        "third-party.package-component",
    }
    assert len(R.inventory_query(evidence_status="tested-fallback")) == 5
    assert len(R.inventory_query(evidence_status="runtime-absent")) == 9
    assert len(R.inventory_query(evidence_status="not-implemented")) == 5
    assert len(R.inventory_query(coverage_claimed=True)) == 54
    assert len(R.inventory_query(coverage_claimed=False)) == 19
    assert len(R.inventory_query(surface="player")) == 3
    assert len(R.inventory_query(family="studio_player", surface="studio")) > 0
    assert [item["id"] for item in R.inventory_query(search="LOTTIE")] == ["lottie.lottie"]
    assert len(R.inventory_query(search="no-such-feature-xyz")) == 0
    assert R.inventory_query(family="unknown") == []

    native_sample = native_items[0]
    tamper_cases = []
    bad = copy.deepcopy(inventory)
    bad["schema_version"] = 2
    tamper_cases.append((bad, "Unsupported Remotion inventory schema"))
    bad = copy.deepcopy(inventory)
    bad["pinned_release"]["version"] = "4.0.548"
    tamper_cases.append((bad, "not pinned"))
    bad = copy.deepcopy(inventory)
    bad["items"].append(copy.deepcopy(native_sample))
    tamper_cases.append((bad, "Duplicate"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["family"] = "unknown"
    tamper_cases.append((bad, "Unknown family"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["surface"] = "unknown"
    tamper_cases.append((bad, "Unknown surface"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["version"] = "4.0.548"
    tamper_cases.append((bad, "not pinned"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["execution_mode"] = "magic"
    tamper_cases.append((bad, "Invalid execution mode"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["evidence_status"] = "unverified"
    tamper_cases.append((bad, "Invalid evidence status"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["evidence_status"] = "runtime-absent"
    tamper_cases.append((bad, "not evidence-tested"))
    bad = copy.deepcopy(inventory)
    managed = next(item for item in bad["items"] if item["execution_mode"] == "managed")
    managed["coverage_claimed"] = True
    tamper_cases.append((bad, "cannot claim coverage"))
    bad = copy.deepcopy(inventory)
    bad["items"][0]["test_project"] = ""
    tamper_cases.append((bad, "needs a test project"))
    bad = copy.deepcopy(inventory)
    frozen = next(item for item in bad["items"] if item["execution_mode"] == "frozen")
    frozen["coverage_claimed"] = True
    tamper_cases.append((bad, "cannot claim coverage"))
    bad = copy.deepcopy(inventory)
    bad["counts"]["native"] += 1
    tamper_cases.append((bad, "counts are stale"))
    bad = copy.deepcopy(inventory)
    del bad["items"][0]["license"]
    tamper_cases.append((bad, "missing"))
    bad = copy.deepcopy(inventory)
    bad["items"][0] = "not-an-object"
    tamper_cases.append((bad, "must be objects"))
    for tampered, message in tamper_cases:
        with pytest.raises(RemotionError, match=message):
            R.validate_inventory(tampered)


def test_motion_cli_existing_init_list_bake_unchanged_and_new_subcommands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _require_strict_sandbox()

    def invoke(*argv: str) -> tuple[int, str, str]:
        code = cli.main([str(item) for item in argv])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def run_json(*argv: str) -> dict:
        code, out, err = invoke(*argv)
        assert code == 0, err
        assert out.strip()
        return json.loads(out)

    def run_error(*argv: str) -> dict:
        code, out, err = invoke(*argv)
        assert code == 1
        assert out == ""
        payload = json.loads(err)
        assert payload["error"] == "command_failed"
        return payload

    # Existing legacy motion commands keep their original shapes and behavior.
    starter = tmp_path / "starter_project"
    initialized = run_json("motion", "init", str(starter))
    assert initialized == {
        "directory": str(starter.resolve()),
        "next": ["npm install", "npm run check", "npm run studio"],
    }
    assert (starter / "index.tsx").is_file()
    assert (starter / "package.json").is_file()
    assert (starter / "tsconfig.json").is_file()
    assert (starter / "public").is_dir()
    starter_files = {
        name: (starter / name).read_bytes()
        for name in ("index.tsx", "package.json", "tsconfig.json")
    }
    duplicate_init = run_error("motion", "init", str(starter))
    assert "exists" in duplicate_init["message"]

    list_calls: list[tuple] = []

    def fake_list_run(directory, entry, command, args, browser):
        list_calls.append((directory, entry, command, list(args), browser))
        return "Intro Main\n"

    monkeypatch.setattr(motion, "_run", fake_list_run)
    browser_path = tmp_path / "fake-browser"
    browser_path.write_text("#!/bin/sh\n", encoding="utf8")
    listed = run_json(
        "motion",
        "list",
        str(starter),
        "--entry",
        "custom-entry.tsx",
        "--browser",
        str(browser_path),
    )
    assert listed == {"compositions": ["Intro", "Main"]}
    assert list_calls == [
        (
            starter,
            "custom-entry.tsx",
            "compositions",
            ["--quiet"],
            browser_path,
        )
    ]

    project_path = tmp_path / "cli_project.osc.json"
    created_project = run_json(
        "-p", str(project_path), "init", "--fps", "25", "--width", "320", "--height", "180"
    )
    assert created_project == {"revision": 0}
    initial_store = Store(project_path).load()
    assert initial_store.sequence("main").fps == 25
    assert initial_store.sequence("main").width == 320
    assert initial_store.sequence("main").height == 180
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is required for the legacy motion bake CLI test")
    bake_fixture = tmp_path / "bake_fixture.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x64:r=25:d=1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(bake_fixture),
        ],
        check=True,
    )
    props_file = tmp_path / "bake-props.json"
    props_file.write_text(json.dumps({"title": "Hello", "count": 2}), encoding="utf8")
    bake_calls: list[dict] = []

    def fake_bake_run(directory, entry, command, args, browser):
        call = {
            "directory": directory,
            "entry": entry,
            "command": command,
            "args": list(args),
            "browser": browser,
        }
        assert command == "render"
        assert args[0] == "DemoComposition"
        output = Path(args[1])
        for index, item in enumerate(args):
            if item.startswith("--props="):
                call["props_path"] = item.split("=", 1)[1]
                call["props"] = json.loads(
                    Path(call["props_path"]).read_text(encoding="utf8")
                )
            if item.startswith("--codec="):
                call["codec"] = item
            if index == len(args) - 1:
                call["last"] = item
        shutil.copyfile(bake_fixture, output)
        bake_calls.append(call)
        return ""

    monkeypatch.setattr(motion, "_run", fake_bake_run)
    baked = run_json(
        "-p",
        str(project_path),
        "motion",
        "bake",
        str(starter),
        "DemoComposition",
        "clipAsset",
        "--entry",
        "custom.tsx",
        "--props",
        str(props_file),
        "--track",
        "V1",
        "--clip-id",
        "clip_1",
        "--at",
        "10",
        "--opaque",
        "--browser",
        str(browser_path),
    )
    assert baked["revision"] == 1
    asset = baked["asset"]
    assert asset["id"] == "clipAsset"
    assert asset["motion"] == {
        "directory": str(starter.resolve()),
        "entry": "custom.tsx",
        "composition": "DemoComposition",
        "props_json": '{"count": 2, "title": "Hello"}',
        "opaque": True,
    }
    assert asset["bin"] == "Motion"
    assert asset["path"].startswith("motion-media/")
    asset_file = project_path.parent / asset["path"]
    assert asset_file.is_file()
    assert Fraction(asset["duration"]) > 0
    assert len(bake_calls) == 1
    first_call = bake_calls[0]
    assert first_call["directory"] == starter
    assert first_call["entry"] == "custom.tsx"
    assert first_call["browser"] == browser_path
    assert first_call["props"] == {"title": "Hello", "count": 2}
    assert first_call["codec"] == "--codec=h264"
    assert first_call["last"] == "--log=error"
    assert "--codec=prores" not in first_call["args"]
    store = Store(project_path)
    project = store.load()
    assert project.revision == baked["revision"]
    track = next(track for track in project.sequence("main").tracks if track.id == "V1")
    assert track.kind == "video"
    placed = next(clip for clip in track.clips if clip.id == "clip_1")
    assert placed.asset == "clipAsset"
    assert placed.span.start == 10
    assert placed.span.end > 10

    duplicate_bake = run_error(
        "-p",
        str(project_path),
        "motion",
        "bake",
        str(starter),
        "DemoComposition",
        "clipAsset",
        "--opaque",
    )
    assert "Asset already exists" in duplicate_bake["message"]
    replaced = run_json(
        "-p",
        str(project_path),
        "motion",
        "bake",
        str(starter),
        "DemoComposition",
        "clipAsset",
        "--opaque",
        "--replace",
    )
    assert replaced["revision"] == 2
    assert replaced["asset"]["id"] == "clipAsset"
    assert len(bake_calls) == 2
    assert {
        path.relative_to(project_path.parent).as_posix()
        for path in (project_path.parent / "motion-media").glob("*.mp4")
    } == {asset["path"]}
    replaced_project = Store(project_path).load()
    assert replaced_project.revision == 2
    replaced_track = next(
        track for track in replaced_project.sequence("main").tracks if track.id == "V1"
    )
    assert [clip.id for clip in replaced_track.clips] == ["clip_1"]

    # Native scene CLI: validate/show/list/patch/migrate/preview/still/compile/bundle.
    scenes_dir = tmp_path / "scenes"
    scenes_dir.mkdir()
    output_dir = tmp_path / "scene_outputs"
    output_dir.mkdir()
    scene = B.scene(
        "cli_scene",
        title="CLI Scene",
        width=64,
        height=32,
        fps="10",
        duration_in_frames=4,
        layers=[
            B.rect(
                "bg",
                box={"x": 0, "y": 0, "width": 1, "height": 1},
                fill="#FF0000",
            )
        ],
    )
    scene_path = scenes_dir / "cli.scene.json"
    dump_scene(scene, scene_path)
    scene_digest = hashlib.sha256(canonical_scene_json(scene).encode("utf8")).hexdigest()
    validated = run_json("motion", "scene", "validate", str(scene_path))
    assert validated == {
        "valid": True,
        "schema_version": 1,
        "id": "cli_scene",
        "path": str(scene_path.resolve()),
        "digest": scene_digest,
        "width": 64,
        "height": 32,
        "fps": "10",
        "duration_in_frames": 4,
        "layers": 1,
        "props": [],
    }
    shown = run_json("motion", "scene", "show", str(scene_path))
    assert shown["id"] == "cli_scene"
    assert shown["title"] == "CLI Scene"
    assert shown["schema_version"] == 1
    assert shown["path"] == str(scene_path.resolve())
    assert shown["layers"][0]["id"] == "bg"
    assert shown["layers"][0]["fill"] == "#FF0000"
    assert shown["layer_paths"]
    listed_scenes = run_json("motion", "scene", "list", str(scenes_dir))
    assert listed_scenes["roots"] == [str(scenes_dir.resolve())]
    assert [entry["id"] for entry in listed_scenes["scenes"]] == ["cli_scene"]

    patched_path = output_dir / "patched.scene.json"
    patched = run_json(
        "motion",
        "scene",
        "patch",
        str(scene_path),
        "--set",
        'layers[0].fill="#00FF00"',
        "--output",
        str(patched_path),
    )
    assert patched == {
        "patched": True,
        "id": "cli_scene",
        "paths": ["layers[0].fill"],
        "output": str(patched_path.resolve()),
    }
    assert load_scene(patched_path).layers[0].fill == "#00FF00"
    assert load_scene(scene_path).layers[0].fill == "#FF0000"
    bad_patch = run_error(
        "motion",
        "scene",
        "patch",
        str(scene_path),
        "--set",
        "layers[9].fill=\"#00FF00\"",
        "--output",
        str(output_dir / "bad.scene.json"),
    )
    assert "out of range" in bad_patch["message"]

    legacy_data = json.loads(canonical_scene_json(scene))
    legacy_data.pop("schema_version")
    legacy_path = output_dir / "legacy.scene.json"
    legacy_path.write_text(json.dumps(legacy_data), encoding="utf8")
    migrated_path = output_dir / "migrated.scene.json"
    migrated = run_json(
        "motion",
        "scene",
        "migrate",
        str(legacy_path),
        "--output",
        str(migrated_path),
    )
    assert migrated == {
        "migrated": True,
        "schema_version": 1,
        "id": "cli_scene",
        "source": str(legacy_path.resolve()),
        "output": str(migrated_path.resolve()),
    }
    migrated_scene = load_scene(migrated_path)
    assert migrated_scene.id == "cli_scene"
    assert json.loads(migrated_path.read_text(encoding="utf8"))["schema_version"] == 1

    preview_path = output_dir / "preview.png"
    preview = run_json(
        "motion",
        "scene",
        "preview",
        str(scene_path),
        str(preview_path),
        "--frame",
        "6",
        "--loop",
        "--width",
        "32",
        "--height",
        "16",
    )
    assert preview["path"] == str(preview_path.resolve())
    assert preview["requested_frame"] == 6
    assert preview["frame"] == 2
    assert preview["loop"] is True
    assert preview["width"] == 32
    assert preview["height"] == 16
    assert preview["fps"] == "10"
    assert preview["duration_in_frames"] == 4
    assert preview["bytes"] == preview_path.stat().st_size
    with Image.open(preview_path) as preview_image:
        assert preview_image.size == (32, 16)
        assert preview_image.convert("RGBA").getpixel((4, 4)) == (255, 0, 0, 255)
    bad_preview = run_error(
        "motion",
        "scene",
        "preview",
        str(scene_path),
        str(output_dir / "bad-preview.png"),
        "--frame",
        "6",
    )
    assert "outside duration" in bad_preview["message"]
    duplicate_preview = run_error(
        "motion",
        "scene",
        "preview",
        str(scene_path),
        str(preview_path),
        "--frame",
        "2",
    )
    assert "already exists" in duplicate_preview["message"]

    still_path = output_dir / "still.png"
    still = run_json(
        "motion",
        "scene",
        "still",
        str(scene_path),
        str(still_path),
        "--frame",
        "1",
    )
    assert still["path"] == str(still_path.resolve())
    assert still["kind"] == "still"
    assert still["frames"] == 1
    assert still["width"] == 64
    assert still["height"] == 32
    assert still["fps"] == "10"
    assert still["alpha"] is False
    assert still["codec"] == "png"
    assert still["bytes"] == still_path.stat().st_size
    assert still_path.is_file()

    compile_path = output_dir / "compiled.json"
    compiled = run_json(
        "motion",
        "scene",
        "compile",
        str(scene_path),
        "--output",
        str(compile_path),
    )
    assert compiled["output"] == str(compile_path.resolve())
    assert compiled["report"]["sequence"] == "main"
    assert compiled["report"]["duration_frames"] == 4
    assert compiled["report"]["layers"][0]["layer_id"] == "bg"
    payload = json.loads(compile_path.read_text(encoding="utf8"))
    assert payload["schema_version"] == 1
    assert payload["scene_digest"] == scene_digest
    assert payload["report"] == compiled["report"]
    assert isinstance(payload["project"], dict)

    bundle_path = output_dir / "bundle.zip"
    bundled = run_json(
        "motion",
        "scene",
        "bundle",
        str(scene_path),
        str(bundle_path),
    )
    assert bundled["path"] == str(bundle_path.resolve())
    assert bundled["manifest"]["scene_id"] == "cli_scene"
    assert bundled["manifest"]["scene_digest"] == scene_digest
    assert bundled["bytes"] == bundle_path.stat().st_size
    assert bundle_path.read_bytes().startswith(b"PK")

    # Remotion CLI surfaces: inventory, boundaries, translation, runtime, trust, workers, frozen.
    counts = run_json("motion", "remotion", "inventory", "--counts")
    assert counts["counts"] == {
        "native": 54,
        "managed": 9,
        "frozen": 5,
        "missing": 5,
        "total": 73,
    }
    assert counts["pinned_release"]["version"] == REMOTION_VERSION
    frozen_inventory = run_json(
        "motion", "remotion", "inventory", "--family", "extensions", "--mode", "frozen"
    )
    assert frozen_inventory["count"] == 5
    assert len(frozen_inventory["counts"]) == 5
    assert {item["execution_mode"] for item in frozen_inventory["items"]} == {"frozen"}
    searched = run_json("motion", "remotion", "inventory", "--query", "lottie")
    assert searched["count"] >= 1
    assert any(item["id"] == "lottie.lottie" for item in searched["items"])

    extensions_all = run_json("motion", "remotion", "frozen", "extensions")
    assert len(extensions_all["extensions"]) == 7
    lottie_boundary = run_json(
        "motion", "remotion", "frozen", "extensions", "--extension", "lottie"
    )
    assert lottie_boundary["id"] == "lottie"
    assert lottie_boundary["execution_mode"] == "managed"
    assert lottie_boundary["fallback"] == "frozen"

    translate_project_dir = _write_project(
        tmp_path / "cli_translate_project",
        input_props={"label": "CLI"},
    )
    translate_report_output = output_dir / "translation.json"
    translate_scene_output = output_dir / "translated.scene.json"
    translated = run_json(
        "motion",
        "remotion",
        "translate",
        str(translate_project_dir),
        "--composition",
        "Demo",
        "--width",
        "640",
        "--height",
        "360",
        "--fps",
        "30000/1001",
        "--duration-in-frames",
        "90",
        "--scene-output",
        str(translate_scene_output),
        "--output",
        str(translate_report_output),
    )
    assert translated["status"] == "translated"
    assert translated["execution_mode"] == "native"
    assert translated["source_fingerprint"] == R.project_fingerprint(
        translate_project_dir
    )
    assert translated["scene_output"] == str(translate_scene_output.resolve())
    assert translated["report_output"] == str(translate_report_output.resolve())
    assert len(translated["scene_digest"]) == 64
    assert load_scene(translate_scene_output).id == "translated_Demo"
    report_on_disk = json.loads(translate_report_output.read_text(encoding="utf8"))
    assert report_on_disk["status"] == "translated"
    assert report_on_disk["scene_output"] == str(translate_scene_output.resolve())

    worker_project, worker_runtime, worker_browser = _prepare_worker_project(
        tmp_path, "cli_worker_project"
    )
    discover_stub = _write_stub(tmp_path / "cli_discover_stub.mjs", DISCOVER_STUB)
    render_stub = _write_stub(tmp_path / "cli_render_stub.mjs", RENDER_STUB)
    trusted = run_json("motion", "remotion", "trust", str(worker_project))
    assert trusted["trusted"] is True
    assert trusted["fingerprint"] == R.project_fingerprint(worker_project)
    untrusted = run_json("motion", "remotion", "untrust", str(worker_project))
    assert untrusted["removed"] == 1
    denied = run_error(
        "motion",
        "remotion",
        "discover",
        str(worker_project),
        "--runtime-dir",
        str(worker_runtime),
        "--node",
        NODE,
        "--browser",
        str(worker_browser),
        "--worker-script",
        str(discover_stub),
    )
    assert "Untrusted Remotion project" in denied["message"]
    run_json("motion", "remotion", "trust", str(worker_project))

    used = run_json(
        "motion",
        "remotion",
        "use-runtime",
        str(worker_project),
        str(worker_runtime),
        "--browser",
        str(worker_browser),
        "--node",
        NODE,
    )
    assert used["runtime_dir"] == str(worker_runtime.resolve())
    assert used["browser"] == str(worker_browser.resolve())
    assert used["node"] == str(Path(NODE).resolve())
    assert used["pinned_version"] == REMOTION_VERSION
    assert used["installed_by_openscissors"] is False
    diagnosed = run_json("motion", "remotion", "diagnose", str(worker_project))
    assert diagnosed["ready"] is True
    assert diagnosed["runtime"]["source"] == "configured"
    assert diagnosed["node"]["ok"] is True
    assert diagnosed["policy"]["auto_install"] is False
    assert diagnosed["blockers"] == []

    discovered = run_json(
        "motion",
        "remotion",
        "discover",
        str(worker_project),
        "--worker-script",
        str(discover_stub),
    )
    assert discovered["count"] == 1
    assert discovered["compositions"][0]["id"] == "Demo"
    assert discovered["sandbox"] == sandbox
    assert discovered["protocol"] == WORKER_PROTOCOL

    cli_render_path = output_dir / "cli_render.mkv"
    rendered = run_json(
        "motion",
        "remotion",
        "render",
        str(worker_project),
        "Demo",
        str(cli_render_path),
        "--worker-script",
        str(render_stub),
        "--prop",
        'label="CLI"',
        "--frame-range",
        "2",
        "6",
        "--opaque",
        "--muted",
    )
    assert rendered["output"] == str(cli_render_path.resolve())
    assert rendered["composition"] == "Demo"
    assert rendered["protocol"] == WORKER_PROTOCOL
    assert rendered["sandbox"] == sandbox
    assert rendered["bytes"] == cli_render_path.stat().st_size
    payload = json.loads(cli_render_path.read_text(encoding="utf8"))
    assert payload["props"] == {"label": "CLI"}
    assert payload["frame_range"] == [2, 6]
    assert payload["transparent"] is False
    assert payload["muted"] is True
    assert payload["policy"]["network"] == "deny"
    cleared = run_json("motion", "remotion", "clear-runtime", str(worker_project))
    assert cleared["removed"] is True
    after_clear = run_json("motion", "remotion", "diagnose", str(worker_project))
    assert after_clear["ready"] is False
    assert after_clear["runtime"]["source"] == "project"

    frozen_root = tmp_path / "cli_frozen_root"
    frozen_root.mkdir()
    (frozen_root / "index.tsx").write_text(
        "export const Demo = () => null;\n", encoding="utf8"
    )
    frozen_image = tmp_path / "cli_frozen.png"
    Image.new("RGBA", (24, 12), (20, 40, 60, 180)).save(frozen_image)
    replaced_image = tmp_path / "cli_frozen_rebake.png"
    Image.new("RGB", (24, 12), (90, 80, 70)).save(replaced_image)
    frozen_created = run_json(
        "motion",
        "remotion",
        "frozen",
        "create",
        str(frozen_root),
        "--composition",
        "CliFrozen",
        "--media",
        str(frozen_image),
        "--fps",
        "30000/1001",
        "--duration-in-frames",
        "30",
    )
    frozen_metadata_path = Path(frozen_created["metadata_path"])
    assert frozen_created["composition"] == "CliFrozen"
    assert frozen_created["media_kind"] == "image"
    assert frozen_created["alpha"] is True
    assert frozen_created["playback_only"] is True
    assert frozen_metadata_path.is_file()
    frozen_listed = run_json("motion", "remotion", "frozen", "list", str(frozen_root))
    assert frozen_listed["root"] == str(frozen_root.resolve())
    assert [item["composition"] for item in frozen_listed["artifacts"]] == ["CliFrozen"]
    frozen_checked = run_json(
        "motion",
        "remotion",
        "frozen",
        "status",
        str(frozen_root),
        str(frozen_metadata_path),
    )
    assert frozen_checked["stale"] is False
    frozen_played = run_json(
        "motion",
        "remotion",
        "frozen",
        "playback",
        str(frozen_root),
        str(frozen_metadata_path),
    )
    assert frozen_played["composition"] == "CliFrozen"
    assert frozen_played["playback_only"] is True
    assert frozen_played["can_rebake"] is True
    (frozen_root / "index.tsx").write_text(
        "export const Demo = () => 'updated';\n", encoding="utf8"
    )
    stale_checked = run_json(
        "motion",
        "remotion",
        "frozen",
        "status",
        str(frozen_root),
        str(frozen_metadata_path),
    )
    assert stale_checked["stale"] is True
    assert "source fingerprint changed" in stale_checked["reasons"][0]
    rebaked = run_json(
        "motion",
        "remotion",
        "frozen",
        "rebake",
        str(frozen_root),
        str(frozen_metadata_path),
        str(replaced_image),
    )
    assert rebaked["rebakes"] == 1
    assert rebaked["stale"] is False
    assert Path(rebaked["metadata_path"]) != frozen_metadata_path
    assert len(
        run_json("motion", "remotion", "frozen", "list", str(frozen_root))[
            "artifacts"
        ]
    ) == 2
    install_plan = run_json("motion", "remotion", "install", str(worker_project))
    assert install_plan["executed"] is False
    assert install_plan["executes_automatically"] is False
    assert "--ignore-scripts" in install_plan["command"]

    # Starter files remained untouched by every later command.
    assert {
        name: (starter / name).read_bytes()
        for name in ("index.tsx", "package.json", "tsconfig.json")
    } == starter_files
