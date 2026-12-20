"""Remotion runtime tests: deterministic stub protocol plus opt-in pinned runtime."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from openscissors.scene import builders as B
from openscissors.scene import remotion as R
from openscissors.scene.evaluate import SceneEvaluator
from openscissors.scene.remotion import (
    REMOTION_VERSION,
    RemotionWorkerError,
    discover_compositions,
    render_composition,
    trust_project,
)
from openscissors.scene.remotion_translate import (
    create_frozen_fallback,
    frozen_playback_plan,
    frozen_status,
    list_frozen,
    load_frozen_artifact,
    rebake_frozen,
)

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def _require_node() -> str:
    if not NODE:
        pytest.skip("Node.js is required for Remotion runtime tests")
    return NODE


def _require_strict_sandbox() -> str:
    diagnostics = R.sandbox_diagnostics(required="strict")
    selected = diagnostics["selected"]
    if selected is None:
        pytest.skip(
            "Strict bubblewrap sandbox unavailable: " + "; ".join(diagnostics["blockers"])
        )
    return selected


def _write_stub_runtime(root: Path, *, version: str = REMOTION_VERSION) -> Path:
    remotion = root / "node_modules" / "remotion"
    cli = root / "node_modules" / "@remotion" / "cli"
    remotion.mkdir(parents=True, exist_ok=True)
    cli.mkdir(parents=True, exist_ok=True)
    (remotion / "package.json").write_text(
        json.dumps({"name": "remotion", "version": version}), encoding="utf8"
    )
    (cli / "package.json").write_text(
        json.dumps({"name": "@remotion/cli", "version": version}), encoding="utf8"
    )
    (cli / "remotion-cli.js").write_text("// stub runtime CLI; never executed\n", encoding="utf8")
    return root


def _write_stub_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "stub-motion-project",
                "version": "1.0.0",
                "private": True,
                "scripts": {"postinstall": "node should-not-run.cjs"},
                "dependencies": {
                    "remotion": REMOTION_VERSION,
                    "@remotion/cli": REMOTION_VERSION,
                    "react": "18.3.1",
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
                "name": "stub-motion-project",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "stub-motion-project"},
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
    (root / "index.tsx").write_text(
        "export const Demo = () => null;\n", encoding="utf8"
    )
    return root


def _write_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf8")
    path.chmod(0o755)
    return path


def _write_worker(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source.lstrip(), encoding="utf8")
    return path


STUB_WORKER = """
import fs from "node:fs";
import path from "node:path";
const request = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify({
  type: "ready",
  protocol: request.protocol,
  remotion_version: request.expected_version,
}));
if (request.kind === "discover") {
  console.log(JSON.stringify({type: "log", message: "delayRender: fonts"}));
  console.log(JSON.stringify({type: "progress", phase: "discover", progress: 0.5}));
  console.log(JSON.stringify({type: "log", message: "continueRender: fonts"}));
  console.log(JSON.stringify({
    type: "result",
    ok: true,
    compositions: [
      {id: "Demo", width: 320, height: 180, fps: 30, durationInFrames: 12, props: {}},
    ],
  }));
} else if (request.kind === "render") {
  const mode = request.props && request.props.mode;
  if (mode === "fail-load") {
    console.log(JSON.stringify({
      type: "error",
      code: "render_failed",
      message: "badge load failed: media/missing.png",
      retryable: true,
    }));
    process.exit(1);
  }
  console.log(JSON.stringify({type: "progress", phase: "render", progress: 0.25}));
  if (mode === "slow") {
    setTimeout(() => {
      console.log(JSON.stringify({type: "result", ok: true, output: request.output_name}));
    }, 5000);
  } else {
    const target = path.join(request.output_dir, request.output_name);
    fs.writeFileSync(target, JSON.stringify({
      composition: request.composition,
      props: request.props,
      frame_range: request.frame_range,
      codec: request.codec,
      pixel_format: request.pixel_format,
    }));
    console.log(JSON.stringify({
      type: "result",
      ok: true,
      output: request.output_name,
      bytes: fs.statSync(target).size,
    }));
  }
}
"""

DISCOVER_LOAD_FAILURE_STUB = """
import fs from "node:fs";
const request = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify({
  type: "ready",
  protocol: request.protocol,
  remotion_version: request.expected_version,
}));
console.log(JSON.stringify({
  type: "error",
  code: "load_failed",
  message: "font asset load failed: fonts/NotoSansSC-Regular.otf",
  retryable: true,
}));
process.exit(1);
"""


def test_stub_worker_protocol_load_delay_failed_load_and_cancellation(
    tmp_path: Path,
) -> None:
    """Deterministic stub worker protocol test; no Remotion package or browser runs."""
    node = _require_node()
    sandbox = _require_strict_sandbox()
    project = _write_stub_project(tmp_path / "project")
    runtime = _write_stub_runtime(tmp_path / "runtime")
    browser = _write_executable(tmp_path / "browser" / "chrome-headless-shell")
    worker = _write_worker(tmp_path / "stub_worker.mjs", STUB_WORKER)
    failure_worker = _write_worker(
        tmp_path / "stub_discover_failure.mjs", DISCOVER_LOAD_FAILURE_STUB
    )
    fingerprint = trust_project(project)["fingerprint"]
    assert fingerprint == R.project_fingerprint(project)
    options = {
        "runtime_dir": runtime,
        "node": node,
        "browser": browser,
    }

    discover_events: list[dict] = []
    discovered = discover_compositions(
        project,
        worker_script=worker,
        on_event=discover_events.append,
        **options,
    )
    assert discovered["count"] == 1
    assert discovered["compositions"][0]["id"] == "Demo"
    assert discovered["compositions"][0]["duration_in_frames"] == 12
    assert discovered["runtime_version"] == REMOTION_VERSION
    assert discovered["pinned_version"] == REMOTION_VERSION
    assert discovered["sandbox"] == sandbox
    assert [event["type"] for event in discover_events] == [
        "ready",
        "log",
        "progress",
        "log",
        "result",
    ]
    assert discover_events[1]["message"] == "delayRender: fonts"
    assert discover_events[3]["message"] == "continueRender: fonts"

    failed_events: list[dict] = []
    with pytest.raises(RemotionWorkerError) as failed_discover:
        discover_compositions(
            project,
            worker_script=failure_worker,
            on_event=failed_events.append,
            **options,
        )
    assert failed_discover.value.code == "load_failed"
    assert failed_discover.value.retryable is True
    assert "font asset load failed" in str(failed_discover.value)
    assert [event["type"] for event in failed_events] == ["ready", "error"]

    output_dir = tmp_path / "renders"
    output_dir.mkdir()
    render_events: list[dict] = []
    output = output_dir / "demo.mkv"
    rendered = render_composition(
        project,
        "Demo",
        output,
        props={"mode": "ok", "label": "Waterline"},
        frame_range=(2, 5),
        codec="prores4444",
        pixel_format="yuva444p10le",
        transparent=True,
        muted=True,
        worker_script=worker,
        on_event=render_events.append,
        **options,
    )
    assert output.is_file()
    assert rendered["composition"] == "Demo"
    assert rendered["bytes"] == output.stat().st_size
    assert rendered["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert rendered["sandbox"] == sandbox
    assert [event["type"] for event in render_events] == ["ready", "progress", "result"]
    payload = json.loads(output.read_text(encoding="utf8"))
    assert payload["props"] == {"mode": "ok", "label": "Waterline"}
    assert payload["frame_range"] == [2, 5]
    assert payload["codec"] == "prores4444"
    assert payload["pixel_format"] == "yuva444p10le"

    failed_output = output_dir / "failed.mkv"
    failed_events = []
    with pytest.raises(RemotionWorkerError) as failed_render:
        render_composition(
            project,
            "Demo",
            failed_output,
            props={"mode": "fail-load"},
            worker_script=worker,
            on_event=failed_events.append,
            **options,
        )
    assert failed_render.value.code == "render_failed"
    assert failed_render.value.retryable is True
    assert "badge load failed" in str(failed_render.value)
    assert [event["type"] for event in failed_events] == ["ready", "error"]
    assert not failed_output.exists()

    cancelled = threading.Event()
    slow_output = output_dir / "cancelled.mkv"

    def on_slow_event(event: dict) -> None:
        if event["type"] == "progress":
            cancelled.set()

    started = time.monotonic()
    with pytest.raises(InterruptedError, match="cancelled"):
        render_composition(
            project,
            "Demo",
            slow_output,
            props={"mode": "slow"},
            worker_script=worker,
            cancelled=cancelled.is_set,
            on_event=on_slow_event,
            timeout=10,
            **options,
        )
    assert time.monotonic() - started < 3.0
    assert not slow_output.exists()
    with pytest.raises(R.RemotionWorkerError) as timed_out:
        render_composition(
            project,
            "Demo",
            output_dir / "timeout.mkv",
            props={"mode": "slow"},
            worker_script=worker,
            timeout=0.25,
            **options,
        )
    assert timed_out.value.code == "timeout"


def test_frozen_fallback_stale_detection_and_rebake_refresh(tmp_path: Path) -> None:
    root = tmp_path / "frozen_project"
    root.mkdir()
    (root / "index.tsx").write_text("export const Demo = () => null;\n", encoding="utf8")
    fingerprint = R.project_fingerprint(root)
    alpha_image = tmp_path / "alpha.png"
    image = Image.new("RGBA", (18, 10), (200, 40, 20, 160))
    image.putpixel((0, 0), (0, 0, 0, 0))
    image.save(alpha_image)
    created = create_frozen_fallback(
        root,
        composition="FrozenComp",
        source_fingerprint=fingerprint,
        media=alpha_image,
        fps=30,
        duration_in_frames=12,
        editable_fields=("placement", "opacity"),
    )
    assert created["playback_only"] is True
    assert created["alpha"] is True
    assert created["rebakes"] == 0
    assert created["media_sha256"] == hashlib.sha256(alpha_image.read_bytes()).hexdigest()
    metadata_path = Path(created["metadata_path"])
    status = frozen_status(root, metadata_path)
    assert status["stale"] is False and status["source_changed"] is False
    plan = frozen_playback_plan(metadata_path, root)
    assert plan["playback_only"] is True
    assert plan["can_rebake"] is True
    assert plan["editable_fields"] == ["placement", "opacity"]

    (root / "index.tsx").write_text(
        "export const Demo = () => 'revised';\n", encoding="utf8"
    )
    changed_fingerprint = R.project_fingerprint(root)
    assert changed_fingerprint != fingerprint
    stale = frozen_status(root, metadata_path)
    assert stale["stale"] is True
    assert stale["source_changed"] is True
    assert stale["reasons"] == ["source fingerprint changed since the frozen render"]
    assert stale["media_integrity"] is True

    replacement = tmp_path / "replacement.png"
    Image.new("RGB", (18, 10), (20, 30, 40)).save(replacement)
    rebaked = rebake_frozen(root, metadata_path, replacement)
    assert rebaked["rebakes"] == 1
    assert rebaked["previous_metadata_path"] == str(metadata_path.resolve())
    assert rebaked["previous_fingerprint"] == fingerprint
    assert rebaked["source_fingerprint"] == changed_fingerprint
    assert rebaked["stale"] is False
    assert Path(rebaked["metadata_path"]) != metadata_path
    assert metadata_path.is_file()
    assert frozen_status(root, metadata_path)["stale"] is True
    assert frozen_status(root, rebaked["metadata_path"])["stale"] is False
    listed = {entry["metadata_path"]: entry for entry in list_frozen(root)}
    assert listed[str(metadata_path.resolve())]["stale"] is True
    assert listed[str(Path(rebaked["metadata_path"]).resolve())]["stale"] is False
    metadata, media_file, info = load_frozen_artifact(root, rebaked["metadata_path"])
    assert metadata.composition == "FrozenComp"
    assert metadata.rebakes == 1
    assert info["media_integrity"] is True
    tampered = bytearray(media_file.read_bytes())
    tampered[-1] ^= 0xFF
    media_file.write_bytes(bytes(tampered))
    integrity = frozen_status(root, rebaked["metadata_path"])
    assert integrity["stale"] is True
    assert integrity["source_changed"] is False
    assert integrity["media_integrity"] is False


# ---------------------------------------------------------------------------
# Opt-in real pinned Remotion runtime validation (not part of the fast suite)


def _find_cjk_font() -> Path | None:
    override = os.environ.get("OPENSCISSORS_TEST_CJK_FONT")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.append(Path.home() / ".local/share/fonts/NotoSansSC-Regular.otf")
    if Path("/usr/share/fonts").exists():
        candidates.extend(Path("/usr/share/fonts").rglob("NotoSansSC-Regular.otf"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _find_runtime_browser(runtime: Path) -> Path | None:
    override = os.environ.get("OPENSCISSORS_REMOTION_BROWSER")
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
    root = runtime / "node_modules" / ".remotion"
    if not root.is_dir():
        return None
    for name in ("chrome-headless-shell", "chrome", "chromium"):
        matches = sorted(root.rglob(name))
        for match in matches:
            if match.is_file() and os.access(match, os.X_OK):
                return match
    return None


REAL_TSX = r"""
import React, {useEffect, useState} from 'react';
import {
  AbsoluteFill,
  Composition,
  Easing,
  Img,
  Sequence,
  cancelRender,
  continueRender,
  delayRender,
  interpolate,
  registerRoot,
  spring,
  staticFile,
  useCurrentFrame,
} from 'remotion';

const FONT_FAMILY = 'R5 CJK';
const FONT_URL = staticFile('fonts/NotoSansSC-Regular.otf');
const BADGE_URL = staticFile('media/badge.png');

const Amber = () => {
  const frame = useCurrentFrame();
  const value = spring({
    frame: frame + 1,
    fps: 30,
    config: {damping: 12, stiffness: 120, mass: 1},
  });
  return (
    <div
      style={{
        position: 'absolute',
        left: '55%',
        top: '25%',
        width: '25%',
        height: '25%',
        backgroundColor: '#F59E0B',
        transform: `translateX(${value * 16}px)`,
      }}
    />
  );
};

const R5Real = ({mode}) => {
  const frame = useCurrentFrame();
  const [handle] = useState(() => delayRender('fonts and assets'));
  useEffect(() => {
    let alive = true;
    const run = async () => {
      try {
        if (mode === 'fail-load') {
          await new Promise((resolve, reject) => {
            const image = new Image();
            image.onload = resolve;
            image.onerror = () => reject(new Error('badge load failed'));
            image.src = staticFile('media/missing.png');
          });
        }
        if (mode === 'network-denied') {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), 1500);
          try {
            await fetch('https://example.com/r5-real', {signal: controller.signal});
            throw new Error('network unexpectedly reachable');
          } catch (error) {
            throw new Error(
              'network blocked: ' + String(error && error.message ? error.message : error)
            );
          } finally {
            clearTimeout(timer);
          }
        }
        const face = new FontFace(FONT_FAMILY, `url(${FONT_URL})`);
        await face.load();
        document.fonts.add(face);
        await document.fonts.ready;
        await new Promise((resolve) => setTimeout(resolve, 60));
        if (alive) {
          continueRender(handle);
        }
      } catch (error) {
        cancelRender(error);
      }
    };
    run();
    return () => {
      alive = false;
    };
  }, [handle, mode]);
  const shift = interpolate(frame, [0, 10], [0, 40], {
    easing: Easing.out(Easing.cubic),
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const scale = interpolate(frame, [0, 10], [0.9, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const opacity = interpolate(frame, [0, 6], [0.4, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  return (
    <AbsoluteFill style={{backgroundColor: 'transparent'}}>
      <div
        style={{
          position: 'absolute',
          left: '10%',
          top: '20%',
          width: '40%',
          height: '30%',
          backgroundColor: '#112233',
          opacity,
          transform: `translateX(${shift}px) scale(${scale})`,
          transformOrigin: 'center center',
        }}
      />
      <Sequence from={3} durationInFrames={6} trimBefore={1}>
        <Amber />
      </Sequence>
      <Img
        src={BADGE_URL}
        style={{
          position: 'absolute',
          left: '10%',
          top: '62%',
          width: '20%',
          height: '20%',
          objectFit: 'contain',
          opacity: 0.8,
        }}
      />
      <div
        style={{
          position: 'absolute',
          left: '56%',
          top: '64%',
          width: '38%',
          height: '24%',
          color: '#F8FAFC',
          fontSize: '18px',
          fontFamily: FONT_FAMILY,
          fontWeight: 400,
          textAlign: 'left',
          whiteSpace: 'nowrap',
        }}
      >
        林薇
      </div>
    </AbsoluteFill>
  );
};

export const RemotionRoot = () => (
  <Composition
    id="R5Real"
    component={R5Real}
    width={160}
    height={90}
    fps={30}
    durationInFrames={12}
    defaultProps={{mode: 'ok'}}
  />
);

registerRoot(RemotionRoot);
"""


def _write_real_project(root: Path, font: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "r5-real-runtime-fixture",
                "version": "1.0.0",
                "private": True,
                "dependencies": {
                    "remotion": REMOTION_VERSION,
                    "@remotion/cli": REMOTION_VERSION,
                    "react": "18.3.1",
                    "react-dom": "18.3.1",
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
                "name": "r5-real-runtime-fixture",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "r5-real-runtime-fixture"},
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
    (root / "index.tsx").write_text(REAL_TSX.lstrip(), encoding="utf8")
    fonts = root / "public" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    shutil.copy(font, fonts / "NotoSansSC-Regular.otf")
    media = root / "public" / "media"
    media.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (24, 24), (40, 220, 90, 255)).save(media / "badge.png")
    return root


def _native_real_scene() -> B.Scene:
    return B.scene(
        "r5_real_native",
        width=160,
        height=90,
        fps=30,
        duration_in_frames=12,
        background="#00000000",
        assets=[B.asset("badge", "media/badge.png", kind="image")],
        layers=[
            B.rect(
                "card",
                box=B.box(0.1, 0.2, 0.4, 0.3),
                fill="#112233",
                transform=B.transform(
                    x=B.track([(0, 0.3, "out"), (10, 0.55, "linear")]),
                    y=0.35,
                    scale=B.track([(0, 0.9, "linear"), (10, 1.0, "linear")]),
                    opacity=B.track([(0, 0.4, "linear"), (6, 1.0, "linear")]),
                    anchor_x=0.3,
                    anchor_y=0.35,
                ),
            ),
            B.sequence(
                "amber_sequence",
                [
                    B.rect(
                        "amber",
                        box=B.box(0.55, 0.25, 0.25, 0.25),
                        fill="#F59E0B",
                        transform=B.transform(
                            x=B.track(
                                [
                                    (
                                        -1,
                                        0.675,
                                        B.spring(
                                            stiffness=120,
                                            damping=12,
                                            mass=1,
                                            seconds=0.5,
                                            clamp=False,
                                        ),
                                    ),
                                    (14, 0.775, "linear"),
                                ]
                            ),
                            y=0.375,
                            anchor_x=0.675,
                            anchor_y=0.375,
                        ),
                    )
                ],
                from_frame=3,
                duration_in_frames=6,
                trim_start=1,
            ),
            B.image(
                "badge",
                "badge",
                box=B.box(0.1, 0.62, 0.2, 0.2),
                fit="contain",
                transform=B.transform(opacity=0.8),
            ),
            B.text(
                "cjk",
                "林薇",
                box=B.box(0.56, 0.64, 0.38, 0.24),
                font_family="Noto Sans SC",
                font_file="fonts/NotoSansSC-Regular.otf",
                size=18 / 90,
                weight=400,
                color="#F8FAFC",
                align="left",
                valign="top",
            ),
        ],
    )


def _decode_mov_frames(path: Path) -> list[np.ndarray]:
    av = pytest.importorskip("av")
    frames: list[np.ndarray] = []
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            frames.append(np.asarray(frame.to_ndarray(format="rgba"), dtype=np.uint8))
    return frames


_PALETTE = {
    "card": np.array([17, 34, 51], dtype=np.float32),
    "amber": np.array([245, 158, 11], dtype=np.float32),
    "badge": np.array([40, 220, 90], dtype=np.float32),
    "text": np.array([248, 250, 252], dtype=np.float32),
}


def _classify_frame(frame: np.ndarray) -> dict[str, np.ndarray]:
    rgb = frame[:, :, :3].astype(np.float32)
    visible = frame[:, :, 3] > 24
    names = list(_PALETTE)
    distances = np.stack(
        [np.sum((rgb - _PALETTE[name]) ** 2, axis=2) for name in names], axis=0
    )
    nearest = np.argmin(distances, axis=0)
    masks = {"transparent": ~visible}
    for index, name in enumerate(names):
        masks[name] = visible & (nearest == index)
    return masks


def _iou(left: np.ndarray, right: np.ndarray) -> float:
    union = int(np.count_nonzero(left | right))
    if union == 0:
        return 1.0
    return float(np.count_nonzero(left & right)) / float(union)


def _centroid(mask: np.ndarray) -> tuple[float, float] | None:
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return None
    return float(xs.mean()), float(ys.mean())


def _compare_frames(
    runtime_frames: list[np.ndarray], native_frames: list[np.ndarray]
) -> dict[str, object]:
    assert len(runtime_frames) == len(native_frames) == 12
    class_names = ("card", "amber", "badge", "text")
    per_frame = []
    for frame_index, (left, right) in enumerate(
        zip(runtime_frames, native_frames, strict=True)
    ):
        left_masks = _classify_frame(left)
        right_masks = _classify_frame(right)
        left_alpha = left[:, :, 3].astype(np.float32)
        right_alpha = right[:, :, 3].astype(np.float32)
        non_text = ~(left_masks["text"] | right_masks["text"])
        shape_left = left_masks["card"] | left_masks["amber"] | left_masks["badge"]
        shape_right = right_masks["card"] | right_masks["amber"] | right_masks["badge"]
        entry = {
            "frame": frame_index,
            "alpha_mean_abs": float(np.mean(np.abs(left_alpha - right_alpha))),
            "alpha_max_abs": int(
                np.max(
                    np.abs(left[:, :, 3].astype(np.int16) - right[:, :, 3].astype(np.int16))
                )
            ),
            "non_text_alpha_mean_abs": float(
                np.mean(np.abs(left_alpha - right_alpha)[non_text])
            ),
            "non_text_alpha_max_abs": int(
                np.max(
                    np.abs(
                        left[:, :, 3].astype(np.int16) - right[:, :, 3].astype(np.int16)
                    )[non_text]
                )
            ),
            "coverage_iou": _iou(~left_masks["transparent"], ~right_masks["transparent"]),
            "shape_coverage_iou": _iou(shape_left, shape_right),
            "class_iou": {
                name: _iou(left_masks[name], right_masks[name]) for name in class_names
            },
            "class_pixels": {
                "runtime": {
                    name: int(np.count_nonzero(left_masks[name])) for name in class_names
                },
                "native": {
                    name: int(np.count_nonzero(right_masks[name])) for name in class_names
                },
            },
        }
        left_text = _centroid(left_masks["text"])
        right_text = _centroid(right_masks["text"])
        entry["text_centroid_delta"] = [
            left_text[0] - right_text[0],
            left_text[1] - right_text[1],
        ]
        for name in ("card", "amber"):
            left_centroid = _centroid(left_masks[name])
            right_centroid = _centroid(right_masks[name])
            if left_centroid is None or right_centroid is None:
                entry[f"{name}_centroid_delta"] = None
            else:
                entry[f"{name}_centroid_delta"] = [
                    abs(left_centroid[0] - right_centroid[0]),
                    abs(left_centroid[1] - right_centroid[1]),
                ]
        per_frame.append(entry)
    return {
        "frames": per_frame,
        "min_class_iou": {
            name: min(entry["class_iou"][name] for entry in per_frame)
            for name in class_names
        },
        "mean_class_iou": {
            name: float(np.mean([entry["class_iou"][name] for entry in per_frame]))
            for name in class_names
        },
        "min_coverage_iou": min(entry["coverage_iou"] for entry in per_frame),
        "min_shape_coverage_iou": min(
            entry["shape_coverage_iou"] for entry in per_frame
        ),
        "max_alpha_mean_abs": max(entry["alpha_mean_abs"] for entry in per_frame),
        "max_alpha_abs": max(entry["alpha_max_abs"] for entry in per_frame),
        "max_non_text_alpha_mean_abs": max(
            entry["non_text_alpha_mean_abs"] for entry in per_frame
        ),
        "max_non_text_alpha_abs": max(
            entry["non_text_alpha_max_abs"] for entry in per_frame
        ),
        "mean_text_centroid_delta": [
            float(np.mean([entry["text_centroid_delta"][axis] for entry in per_frame]))
            for axis in (0, 1)
        ],
        "max_card_centroid_delta": max(
            max(entry["card_centroid_delta"])
            for entry in per_frame
            if entry["card_centroid_delta"] is not None
        ),
        "max_amber_centroid_delta": max(
            max(entry["amber_centroid_delta"])
            for entry in per_frame
            if entry["amber_centroid_delta"] is not None
        ),
    }


def test_real_pinned_remotion_runtime_fixture_evidence(tmp_path: Path) -> None:
    """Opt-in real 4.0.549 browser worker validation; skipped unless enabled."""
    if os.environ.get("OPENSCISSORS_TEST_REMOTION_RUNTIME", "").lower() not in (
        "1",
        "true",
        "yes",
    ):
        pytest.skip(
            "Set OPENSCISSORS_TEST_REMOTION_RUNTIME=1 with OPENSCISSORS_REMOTION_RUNTIME_DIR to run"
        )
    runtime_value = os.environ.get("OPENSCISSORS_REMOTION_RUNTIME_DIR")
    if not runtime_value:
        pytest.skip("OPENSCISSORS_REMOTION_RUNTIME_DIR is not configured")
    runtime = Path(runtime_value)
    if not runtime.is_dir():
        pytest.skip(f"Pinned Remotion runtime directory is absent: {runtime}")
    node = os.environ.get("OPENSCISSORS_NODE") or NODE
    if not node:
        pytest.skip("Node.js is unavailable")
    _require_node()
    browser = _find_runtime_browser(runtime)
    if browser is None:
        pytest.skip("No Chrome Headless Shell executable was found in the pinned runtime")
    font = _find_cjk_font()
    if font is None:
        pytest.skip("NotoSansSC-Regular.otf is unavailable for the trusted font fixture")
    _require_strict_sandbox()

    project = tmp_path / "real_project"
    _write_real_project(project, font)
    fingerprint = trust_project(project)["fingerprint"]
    options = {
        "runtime_dir": runtime,
        "node": node,
        "browser": browser,
        "timeout": 180.0,
    }
    events: list[dict] = []
    started = time.monotonic()
    discovered = discover_compositions(
        project, on_event=events.append, **options
    )
    discover_seconds = time.monotonic() - started
    assert discovered["count"] == 1
    composition = discovered["compositions"][0]
    assert composition["id"] == "R5Real"
    assert composition["width"] == 160 and composition["height"] == 90
    assert composition["fps"] == 30 and composition["durationInFrames"] == 12
    assert discovered["source_fingerprint"] == fingerprint
    assert discovered["runtime_version"] == REMOTION_VERSION
    assert discovered["sandbox"] in ("bubblewrap", "unshare")
    assert [event["type"] for event in events][0] == "ready"
    assert events[-1]["type"] == "result"

    output_dir = tmp_path / "renders"
    output_dir.mkdir()
    output = output_dir / "r5-real.mov"
    render_events: list[dict] = []
    started = time.monotonic()
    rendered = render_composition(
        project,
        "R5Real",
        output,
        props={"mode": "ok"},
        worker_script=None,
        on_event=render_events.append,
        codec="prores4444",
        pixel_format="yuva444p10le",
        transparent=True,
        frame_range=None,
        **options,
    )
    render_seconds = time.monotonic() - started
    assert output.is_file() and rendered["bytes"] > 0
    assert rendered["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert rendered["runtime_version"] == REMOTION_VERSION
    assert [event["type"] for event in render_events][0] == "ready"
    assert render_events[-1]["type"] == "result"
    assert any(event["type"] == "progress" for event in render_events)

    runtime_frames = _decode_mov_frames(output)
    assert len(runtime_frames) == 12
    assert all(frame.shape == (90, 160, 4) for frame in runtime_frames)
    with SceneEvaluator(_native_real_scene(), root=project / "public") as evaluator:
        native_frames = [evaluator.frame(frame) for frame in range(12)]
    comparison = _compare_frames(runtime_frames, native_frames)
    assert comparison["min_shape_coverage_iou"] > 0.90
    assert comparison["min_class_iou"]["card"] > 0.90
    assert comparison["min_class_iou"]["amber"] > 0.85
    assert comparison["min_class_iou"]["badge"] > 0.90
    assert comparison["min_class_iou"]["text"] > 0.15
    assert comparison["max_card_centroid_delta"] < 2.0
    assert comparison["max_amber_centroid_delta"] < 2.0
    assert comparison["max_non_text_alpha_mean_abs"] < 4.0
    assert abs(comparison["mean_text_centroid_delta"][1]) < 10.0
    assert all(
        frame["class_pixels"]["runtime"]["text"] > 0
        and frame["class_pixels"]["native"]["text"] > 0
        for frame in comparison["frames"]
    )
    assert comparison["frames"][0]["class_pixels"]["runtime"]["amber"] == 0
    assert comparison["frames"][3]["class_pixels"]["runtime"]["amber"] > 0
    assert comparison["frames"][9]["class_pixels"]["runtime"]["amber"] == 0
    assert comparison["frames"][3]["card_centroid_delta"] is not None
    card_centroid_x = [
        _centroid(_classify_frame(frame)["card"])[0] for frame in runtime_frames
    ]
    assert card_centroid_x[-1] > card_centroid_x[0] + 20.0
    amber_centroid_x = [
        centroid[0]
        for frame in runtime_frames
        if (centroid := _centroid(_classify_frame(frame)["amber"])) is not None
    ]
    assert len(amber_centroid_x) == 6

    failed_output = output_dir / "failed-load.mov"
    started = time.monotonic()
    with pytest.raises(RemotionWorkerError) as failed_load:
        render_composition(
            project,
            "R5Real",
            failed_output,
            props={"mode": "fail-load"},
            **options,
        )
    failed_load_seconds = time.monotonic() - started
    assert failed_load.value.code == "render_failed"
    assert failed_load.value.retryable is True
    assert "badge load failed" in str(failed_load.value)
    assert not failed_output.exists()

    network_output = output_dir / "network-denied.mov"
    started = time.monotonic()
    with pytest.raises(RemotionWorkerError) as network_denied:
        render_composition(
            project,
            "R5Real",
            network_output,
            props={"mode": "network-denied"},
            **options,
        )
    network_seconds = time.monotonic() - started
    assert network_denied.value.code == "render_failed"
    assert "network blocked" in str(network_denied.value)
    assert "unexpectedly reachable" not in str(network_denied.value)
    assert not network_output.exists()

    frozen = create_frozen_fallback(
        project,
        composition="R5Real",
        source_fingerprint=discovered["source_fingerprint"],
        media=output,
        fps=30,
        duration_in_frames=12,
        editable_fields=("placement", "opacity"),
    )
    assert frozen["media_kind"] in ("video", "muxed")
    assert frozen["width"] == 160 and frozen["height"] == 90
    assert frozen["duration_in_frames"] == 12
    assert frozen["playback_only"] is True
    frozen_metadata = Path(frozen["metadata_path"])
    assert frozen_status(project, frozen_metadata)["stale"] is False

    revised = project / "index.tsx"
    revised_source = revised.read_text(encoding="utf8").replace("林薇", "林")
    revised.write_text(revised_source + "\n// R5 fixture revision\n", encoding="utf8")
    stale = frozen_status(project, frozen_metadata)
    assert stale["stale"] is True and stale["source_changed"] is True
    trust_project(project)
    revised_output = output_dir / "r5-real-revised.mov"
    started = time.monotonic()
    rendered_revision = render_composition(
        project,
        "R5Real",
        revised_output,
        props={"mode": "ok"},
        **options,
    )
    revised_seconds = time.monotonic() - started
    assert rendered_revision["bytes"] > 0
    assert rendered_revision["sha256"] != rendered["sha256"]
    rebaked = rebake_frozen(project, frozen_metadata, revised_output)
    assert rebaked["rebakes"] == 1
    assert rebaked["previous_fingerprint"] == discovered["source_fingerprint"]
    assert rebaked["source_fingerprint"] == R.project_fingerprint(project)
    assert rebaked["stale"] is False
    assert Path(rebaked["metadata_path"]) != frozen_metadata
    assert frozen_status(project, frozen_metadata)["stale"] is True
    assert frozen_status(project, rebaked["metadata_path"])["stale"] is False

    summary = {
        "remotion_version": REMOTION_VERSION,
        "runtime_dir": str(runtime),
        "browser": str(browser),
        "node": str(node),
        "sandbox": discovered["sandbox"],
        "source_fingerprint": discovered["source_fingerprint"],
        "timings_seconds": {
            "discover": round(discover_seconds, 3),
            "render": round(render_seconds, 3),
            "failed_load": round(failed_load_seconds, 3),
            "network_denied": round(network_seconds, 3),
            "render_revision": round(revised_seconds, 3),
        },
        "comparison": comparison,
        "failed_load_error": str(failed_load.value),
        "network_denied_error": str(network_denied.value),
        "frozen": {
            "original_media_kind": frozen["media_kind"],
            "original_alpha": frozen["alpha"],
            "rebakes": rebaked["rebakes"],
            "original_records": len(list_frozen(project)),
        },
        "render_events": [event["type"] for event in render_events],
    }
    print("R5_REAL_RUNTIME_EVIDENCE " + json.dumps(summary, sort_keys=True))
