"""Remotion sandbox capability detection and fail-closed enforcement tests."""

from __future__ import annotations

import json
import shutil
import socket
import threading
from pathlib import Path

import pytest

from openscissors.scene import remotion as R

pytestmark = pytest.mark.external

NODE = shutil.which("node")


def _require_node() -> str:
    if not NODE:
        pytest.skip("Node.js is required for sandbox enforcement tests")
    return NODE


def _write_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "isolation_demo",
                "version": "1.0.0",
                "private": True,
                "dependencies": {
                    "remotion": R.REMOTION_VERSION,
                    "@remotion/cli": R.REMOTION_VERSION,
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf8",
    )
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "isolation_demo",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "isolation_demo"},
                    "node_modules/remotion": {"version": R.REMOTION_VERSION},
                    "node_modules/@remotion/cli": {"version": R.REMOTION_VERSION},
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf8",
    )
    (root / "index.tsx").write_text(
        "export const Demo = () => null;\n", encoding="utf8"
    )
    return root


def _write_runtime(root: Path) -> Path:
    remotion_dir = root / "node_modules" / "remotion"
    cli_dir = root / "node_modules" / "@remotion" / "cli"
    remotion_dir.mkdir(parents=True, exist_ok=True)
    cli_dir.mkdir(parents=True, exist_ok=True)
    (remotion_dir / "package.json").write_text(
        json.dumps({"name": "remotion", "version": R.REMOTION_VERSION}),
        encoding="utf8",
    )
    (cli_dir / "package.json").write_text(
        json.dumps({"name": "@remotion/cli", "version": R.REMOTION_VERSION}),
        encoding="utf8",
    )
    (cli_dir / "remotion-cli.js").write_text("// pinned stub CLI\n", encoding="utf8")
    return root


def _write_browser(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf8")
    path.chmod(0o755)
    return path


def _write_probe_stub(path: Path, marker: Path | None = None) -> Path:
    marker_code = (
        f"try {{ fs.writeFileSync({json.dumps(str(marker))}, 'launched'); }} catch (e) {{}}"
        if marker is not None
        else ""
    )
    path.write_text(
        f"""\
import fs from "node:fs";
import net from "node:net";
const req = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify({{type: "ready", protocol: req.protocol, remotion_version: req.expected_version}}));
{marker_code}
let network = {{ok: false, error: "disabled"}};
const port = process.argv[2];
if (port) {{
  network = await new Promise((resolve) => {{
    const socket = net.connect({{host: "127.0.0.1", port: Number(port)}});
    const timer = setTimeout(() => {{
      socket.destroy();
      resolve({{ok: false, error: "timeout"}});
    }}, 400);
    socket.once("connect", () => {{
      clearTimeout(timer);
      socket.end();
      resolve({{ok: true}});
    }});
    socket.once("error", (error) => {{
      clearTimeout(timer);
      resolve({{ok: false, error: error.code || String(error)}});
    }});
  }});
}}
console.log(JSON.stringify({{
  type: "result",
  ok: true,
  observations: {{
    policy: req.policy,
    project_dir: req.project_dir,
    runtime_dir: req.runtime_dir,
    work_dir: req.work_dir,
    output_dir: req.output_dir,
    env_keys: Object.keys(process.env).sort(),
    network,
  }},
}}));
""",
        encoding="utf8",
    )
    return path


def _restrict_to_unshare(monkeypatch: pytest.MonkeyPatch) -> None:
    real_which = shutil.which

    def fake_which(name, *args, **kwargs):
        if name == "bwrap":
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(R.shutil, "which", fake_which)
    monkeypatch.setattr(R, "_bwrap_works", lambda: False)
    monkeypatch.setattr(R, "_unshare_works", lambda: True)


def test_capability_detection_is_structured_and_never_executes_project(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "project-executed.txt"
    project = _write_project(tmp_path / "detect_project")
    source = (project / "index.tsx").read_text(encoding="utf8")
    (project / "index.tsx").write_text(
        "import fs from 'node:fs';\n"
        f"fs.writeFileSync({json.dumps(str(marker))}, 'bad');\n" + source,
        encoding="utf8",
    )
    fingerprint = R.project_fingerprint(project)

    strict = R.sandbox_diagnostics(required="strict")
    network = R.sandbox_diagnostics(required="network")
    assert strict["schema_version"] == 1 and network["schema_version"] == 1
    assert strict["required"] == "strict" and network["required"] == "network"
    assert strict["available"] == R.isolation_backends()
    assert [item["name"] for item in strict["backends"]] == [
        "bubblewrap",
        "unshare-net",
    ]
    by_name = {item["name"]: item for item in strict["backends"]}
    assert by_name["bubblewrap"]["strict"] is True
    assert by_name["bubblewrap"]["network"] == "deny"
    assert by_name["bubblewrap"]["filesystem"] == "read-only"
    assert by_name["unshare-net"]["strict"] is False
    assert by_name["unshare-net"]["network"] == "deny"
    assert by_name["unshare-net"]["filesystem"] == "host-visible"
    for item in strict["backends"]:
        assert item["reason"]
        assert item["description"]
    assert strict["strict_available"] == ("bubblewrap" in strict["available"])
    if strict["strict_available"]:
        assert strict["selected"] == "bubblewrap"
        assert strict["level"] == "strict"
        assert strict["blockers"] == []
    else:
        assert strict["selected"] is None
        assert strict["level"] is None
        assert strict["blockers"]
    if network["available"]:
        assert network["selected"] in ("bubblewrap", "unshare-net")
        assert network["blockers"] == []
    else:
        assert network["selected"] is None
        assert network["blockers"]
    expected_level = (
        "strict"
        if network["selected"] == "bubblewrap"
        else "network"
        if network["selected"]
        else None
    )
    assert network["level"] == expected_level
    with pytest.raises(ValueError, match="Unknown isolation mode"):
        R.sandbox_diagnostics(required="host")
    assert R.project_fingerprint(project) == fingerprint
    assert not marker.exists()


def test_restricted_host_fails_closed_with_diagnostics_and_preserves_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _require_node()
    marker = tmp_path / "worker-launched.txt"
    project = _write_project(tmp_path / "project")
    runtime = _write_runtime(tmp_path / "runtime")
    browser = _write_browser(tmp_path / "browser")
    probe = _write_probe_stub(tmp_path / "probe_strict.mjs", marker)
    _restrict_to_unshare(monkeypatch)

    assert R.isolation_backends() == ["unshare-net"]
    strict = R.sandbox_diagnostics(required="strict")
    assert strict["available"] == ["unshare-net"]
    assert strict["strict_available"] is False
    assert strict["selected"] is None and strict["level"] is None
    assert strict["blockers"] == [
        "Strict isolation requires bubblewrap; available backends are network-only: unshare-net"
    ]
    by_name = {item["name"]: item for item in strict["backends"]}
    assert by_name["bubblewrap"]["available"] is False
    assert by_name["bubblewrap"]["reason"] == "bwrap executable not found on PATH"
    assert by_name["unshare-net"]["available"] is True
    assert by_name["unshare-net"]["reason"] == "available"
    network = R.sandbox_diagnostics(required="network")
    assert network["selected"] == "unshare-net"
    assert network["level"] == "network"
    assert network["blockers"] == []

    options = dict(
        runtime_dir=runtime,
        node=node,
        browser=browser,
        worker_script=probe,
    )
    with pytest.raises(R.RemotionTrustError):
        R.run_worker_request(
            project, {"kind": "probe", "entry": "index.tsx"}, **options
        )
    R.trust_project(project)
    with pytest.raises(R.RemotionIsolationError) as excinfo:
        R.run_worker_request(
            project, {"kind": "probe", "entry": "index.tsx"}, **options
        )
    error = excinfo.value
    assert "Strict isolation requires bubblewrap" in str(error)
    assert error.diagnostics["required"] == "strict"
    assert error.diagnostics["available"] == ["unshare-net"]
    assert error.diagnostics["selected"] is None
    assert error.diagnostics["blockers"] == strict["blockers"]
    assert not marker.exists()


def test_restricted_host_network_mode_enforces_network_with_honest_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _require_node()
    if not R._unshare_works():
        pytest.skip("unshare -rn is unavailable on this host")
    project = _write_project(tmp_path / "network_project")
    runtime = _write_runtime(tmp_path / "network_runtime")
    browser = _write_browser(tmp_path / "network_browser")
    probe = _write_probe_stub(tmp_path / "probe_network.mjs")
    R.trust_project(project)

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
            except (TimeoutError, OSError):
                continue
            accepted.append((str(address[0]), int(address[1])))
            connection.close()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        _restrict_to_unshare(monkeypatch)
        report = R.run_worker_request(
            project,
            {"kind": "probe", "entry": "index.tsx"},
            runtime_dir=runtime,
            node=node,
            browser=browser,
            worker_script=probe,
            worker_args=(str(port),),
            isolation="network",
            timeout=30.0,
        )
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=2.0)

    assert accepted == []
    assert report["sandbox"] == "unshare-net"
    assert report["isolation"] == {
        "required": "network",
        "backend": "unshare-net",
        "level": "network",
        "strict": False,
        "network": "deny",
        "filesystem": "host-visible",
    }
    assert report["isolation_diagnostics"]["selected"] == "unshare-net"
    observations = report["result"]["observations"]
    assert observations["policy"] == {
        "network": "deny",
        "project_filesystem": "host-visible",
        "runtime_filesystem": "host-visible",
        "work_filesystem": "read-write",
        "secrets": "scrubbed",
        "sandbox": "unshare-net",
    }
    assert observations["project_dir"] == str(project.resolve())
    assert observations["runtime_dir"] == str(runtime.resolve())
    assert Path(observations["work_dir"]).name.startswith("osc-remotion-work-")
    assert observations["output_dir"] == str(
        Path(observations["work_dir"]) / "out"
    )
    assert set(observations["env_keys"]) <= {
        "HOME",
        "LANG",
        "LC_ALL",
        "PATH",
        "PWD",
        "TMPDIR",
        "TZ",
    }
    assert observations["network"]["ok"] is False
    assert observations["network"]["error"] != "timeout"


def test_no_sandbox_fails_closed_for_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _require_node()
    marker = tmp_path / "never-launched.txt"
    project = _write_project(tmp_path / "none_project")
    runtime = _write_runtime(tmp_path / "none_runtime")
    browser = _write_browser(tmp_path / "none_browser")
    probe = _write_probe_stub(tmp_path / "probe_none.mjs", marker)
    R.trust_project(project)

    real_which = shutil.which

    def fake_which(name, *args, **kwargs):
        if name in ("bwrap", "unshare"):
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(R.shutil, "which", fake_which)
    monkeypatch.setattr(R, "_bwrap_works", lambda: False)
    monkeypatch.setattr(R, "_unshare_works", lambda: False)

    for required in ("strict", "network"):
        diagnostics = R.sandbox_diagnostics(required=required)
        assert diagnostics["available"] == []
        assert diagnostics["selected"] is None
        assert diagnostics["level"] is None
        assert diagnostics["strict_available"] is False
        assert diagnostics["blockers"] == [
            "No supported network/file sandbox is available (need bubblewrap or unshare -rn)"
        ]
        by_name = {item["name"]: item for item in diagnostics["backends"]}
        assert by_name["bubblewrap"]["available"] is False
        assert by_name["bubblewrap"]["reason"] == "bwrap executable not found on PATH"
        assert by_name["unshare-net"]["available"] is False
        assert by_name["unshare-net"]["reason"] == "unshare executable not found on PATH"
        with pytest.raises(
            R.RemotionIsolationError, match="No supported network/file sandbox"
        ) as excinfo:
            R.run_worker_request(
                project,
                {"kind": "probe", "entry": "index.tsx"},
                runtime_dir=runtime,
                node=node,
                browser=browser,
                worker_script=probe,
                isolation=required,
            )
        assert excinfo.value.diagnostics["available"] == []
        assert excinfo.value.diagnostics["required"] == required
    assert not marker.exists()

    monkeypatch.setattr(R, "_bwrap_works", lambda: True)
    monkeypatch.setattr(R, "_unshare_works", lambda: True)
    monkeypatch.setattr(R, "isolation_backends", lambda: [])
    excluded = R.sandbox_diagnostics(required="strict")
    assert excluded["available"] == []
    assert excluded["selected"] is None
    assert excluded["blockers"] == [
        "No supported network/file sandbox is available (need bubblewrap or unshare -rn)"
    ]
