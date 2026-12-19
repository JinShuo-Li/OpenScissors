"""Self-contained embeddable HTML/JS preview player packaging.

A generated package contains `player.html` (also copied as `index.html`),
`player.js`, `player.css`, `data.json`, the rendered preview video, optional
thumbnails and a SHA-256 manifest. Nothing references a CDN or network host.
`player.js` exposes `OpenScissorsPlayer.create(container, options)` plus a
DOM-less `OpenScissorsPlayer.createStateMachine(data)` that is exercised from
Node during tests. All generated JSON is canonical and HTML/script escaping is
performed before embedding.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from .model import Marker, Project

PLAYER_FORMAT = "openscissors.player/1"
PLAYER_VERSION = "1.0.0"
MANIFEST_FORMAT = "openscissors.player-manifest/1"
_CONTROL_TYPES = {"range", "number", "checkbox", "select", "text", "button"}
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{3,8}$")
_SAFE_FONT_RE = re.compile(r"^[A-Za-z0-9 _.,-]+$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def _json_safe(value: Any, label: str = "value") -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite {label}")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, f"{label}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} keys must be strings")
            result[key] = _json_safe(item, f"{label}.{key}")
        return result
    raise ValueError(f"Unsupported {label} value: {type(value).__name__}")


def _fraction(value: Any, label: str = "value") -> Fraction:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid {label}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite {label}")
        return Fraction(str(value))
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"Invalid {label}") from exc


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _normalize_markers(
    items: Any, fps: Fraction, duration_frames: int
) -> list[dict]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("markers must be a list")
    used: set[str] = set()
    result = []
    for index, item in enumerate(items):
        if isinstance(item, Marker):
            marker_id = item.id
            at = item.at
            kind = item.kind
            text = item.text
        elif isinstance(item, dict):
            marker_id = str(item.get("id") or f"marker_{index + 1}")
            if item.get("at") is not None:
                at = item["at"]
            elif item.get("frame") is not None:
                at = item["frame"]
            elif item.get("time") is not None:
                at = int(round(_fraction(item["time"], "marker time") * fps))
            else:
                raise ValueError("Marker requires at, frame or time")
            kind = str(item.get("kind") or "event")
            text = str(item.get("text") or "")
        else:
            raise ValueError("Markers must be Marker records or objects")
        if isinstance(at, bool) or not isinstance(at, int):
            raise ValueError("Marker frame must be an integer")
        frame = _clamp(at, 0, duration_frames)
        base = re.sub(r"[^A-Za-z0-9_.-]+", "_", marker_id).strip("._-") or f"marker_{index + 1}"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        result.append(
            {
                "id": candidate,
                "at": frame,
                "frame": frame,
                "time": float(Fraction(frame, 1) / fps),
                "kind": kind[:64],
                "text": text,
            }
        )
    result.sort(key=lambda item: (item["at"], item["id"]))
    return result


def _normalize_style_payload(styles: Any) -> dict:
    if styles is None:
        return {}
    if not isinstance(styles, dict):
        raise ValueError("styles must be an object")
    result = {}
    for name, style in styles.items():
        if not isinstance(name, str) or not name:
            raise ValueError("Style names must be non-empty strings")
        if hasattr(style, "model_dump"):
            data = style.model_dump(mode="json")
        elif isinstance(style, dict):
            data = style
        else:
            raise ValueError("Styles must be Style records or objects")
        entry: dict[str, Any] = {}
        color = data.get("color")
        if color is not None:
            if not isinstance(color, str) or not _COLOR_RE.fullmatch(color):
                raise ValueError("Caption style color must be a hex colour")
            entry["color"] = color
        font = data.get("font")
        if font is not None:
            if not isinstance(font, str) or not _SAFE_FONT_RE.fullmatch(font):
                raise ValueError("Caption style font contains unsupported characters")
            entry["fontFamily"] = font
        size = data.get("size")
        if size is not None:
            number = _fraction(size, "caption font size")
            if number <= 0 or number > 512:
                raise ValueError("Caption font size must be between 0 and 512")
            entry["fontSize"] = f"{float(number)}px"
        outline = data.get("outline_color")
        if isinstance(outline, str) and _COLOR_RE.fullmatch(outline):
            entry["textShadow"] = f"0 0 3px {outline}"
        result[name] = entry
    return result


def _normalize_captions(
    items: Any, fps: Fraction, duration_frames: int
) -> list[dict]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("captions must be a list")
    result = []
    used: set[str] = set()
    for index, item in enumerate(items):
        if hasattr(item, "span") and hasattr(item, "text") and hasattr(item, "style"):
            cue_id = item.id
            start_frame = item.span.start
            end_frame = item.span.end
            text = item.text
            style = item.style
            speaker = getattr(item, "speaker", "")
        elif isinstance(item, dict):
            cue_id = item.get("id")
            text = item.get("text")
            style = str(item.get("style") or "Default")
            speaker = str(item.get("speaker") or "")
            if item.get("startFrame") is not None:
                start_frame = item["startFrame"]
            elif item.get("start") is not None:
                start_frame = int(round(_fraction(item["start"], "caption start") * fps))
            else:
                raise ValueError("Caption requires startFrame or start")
            if item.get("endFrame") is not None:
                end_frame = item["endFrame"]
            elif item.get("end") is not None:
                end_frame = int(round(_fraction(item["end"], "caption end") * fps))
            else:
                raise ValueError("Caption requires endFrame or end")
        else:
            raise ValueError("Captions must be Cue records or objects")
        if not isinstance(text, str) or not text:
            raise ValueError("Caption text must be a non-empty string")
        if isinstance(start_frame, bool) or not isinstance(start_frame, int):
            raise ValueError("Caption startFrame must be an integer")
        if isinstance(end_frame, bool) or not isinstance(end_frame, int):
            raise ValueError("Caption endFrame must be an integer")
        start_frame = _clamp(start_frame, 0, duration_frames - 1)
        end_frame = _clamp(end_frame, 1, duration_frames)
        if end_frame <= start_frame:
            raise ValueError("Caption endFrame must be greater than startFrame")
        raw_id = str(cue_id) if cue_id is not None else f"cue_{index + 1}"
        base = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_id).strip("._-") or f"cue_{index + 1}"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        result.append(
            {
                "id": candidate,
                "startFrame": start_frame,
                "endFrame": end_frame,
                "start": float(Fraction(start_frame, 1) / fps),
                "end": float(Fraction(end_frame, 1) / fps),
                "text": text,
                "style": style,
                "speaker": speaker,
            }
        )
    result.sort(key=lambda item: (item["startFrame"], item["endFrame"], item["id"]))
    return result


def _normalize_props(props: Any) -> dict:
    if props is None:
        return {}
    if not isinstance(props, dict):
        raise ValueError("props must be an object")
    return _json_safe(props, "props")


def _normalize_controls(controls: Any) -> list[dict]:
    if controls is None:
        return []
    if not isinstance(controls, (list, tuple)):
        raise ValueError("controls must be a list")
    used: set[str] = set()
    result = []
    for index, item in enumerate(controls):
        if not isinstance(item, dict):
            raise ValueError("Each control must be an object")
        raw_id = str(item.get("id") or f"control_{index + 1}")
        base = raw_id if _SAFE_ID_RE.fullmatch(raw_id) else re.sub(
            r"[^A-Za-z0-9_.-]+", "_", raw_id
        ).strip("._-") or f"control_{index + 1}"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        kind = str(item.get("type") or "range")
        if kind not in _CONTROL_TYPES:
            raise ValueError(f"Unsupported control type: {kind}")
        control: dict[str, Any] = {
            "id": candidate,
            "type": kind,
            "label": str(item.get("label") or candidate),
            "prop": str(item["prop"]) if item.get("prop") is not None else None,
            "value": _json_safe(item.get("value"), "control value"),
        }
        if item.get("min") is not None:
            control["min"] = _json_safe(item["min"], "control min")
        if item.get("max") is not None:
            control["max"] = _json_safe(item["max"], "control max")
        if item.get("step") is not None:
            control["step"] = _json_safe(item["step"], "control step")
        if item.get("options") is not None:
            options = []
            for option in item["options"]:
                if isinstance(option, dict):
                    options.append(
                        {
                            "label": str(option.get("label", option.get("value", ""))),
                            "value": _json_safe(option.get("value"), "option value"),
                        }
                    )
                else:
                    options.append({"label": str(option), "value": _json_safe(option)})
            control["options"] = options
        result.append(control)
    return result


def _preview_info(path: Path) -> dict:
    try:
        import av
    except ImportError as exc:  # pragma: no cover - PyAV is a project dependency
        raise RuntimeError("PyAV is required to inspect the preview video") from exc
    count = 0
    width = None
    height = None
    fps = None
    with av.open(str(path)) as container:
        stream = next(
            (item for item in container.streams if item.type == "video"), None
        )
        if stream is None:
            raise ValueError("Preview file has no video stream")
        width = int(stream.width or 0)
        height = int(stream.height or 0)
        if stream.average_rate:
            fps = Fraction(stream.average_rate)
        for _frame in container.decode(stream):
            count += 1
    return {
        "frames": count,
        "width": width,
        "height": height,
        "fps": fps,
    }


def _evenly_spaced(count: int, total: int) -> list[int]:
    if total <= 0:
        return []
    count = min(max(1, count), total)
    if count == 1:
        return [0]
    return sorted({round(index * (total - 1) / (count - 1)) for index in range(count)})


def _generate_thumbnails(
    preview: Path,
    directory: Path,
    count: int,
    fps: Fraction,
    duration_frames: int,
) -> list[dict]:
    if count <= 0:
        return []
    try:
        import av
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - project dependencies
        raise RuntimeError("PyAV and Pillow are required to generate thumbnails") from exc
    total = 0
    with av.open(str(preview)) as container:
        stream = next(
            (item for item in container.streams if item.type == "video"), None
        )
        if stream is None:
            raise ValueError("Preview file has no video stream")
        for _frame in container.decode(stream):
            total += 1
    if total == 0:
        raise ValueError("Preview video has no frames")
    indices = _evenly_spaced(count, total)
    wanted = set(indices)
    directory.mkdir(parents=True, exist_ok=True)
    saved: dict[int, str] = {}
    frame_index = 0
    with av.open(str(preview)) as container:
        stream = next(
            (item for item in container.streams if item.type == "video"), None
        )
        if stream is None:
            raise ValueError("Preview file has no video stream")
        for frame in container.decode(stream):
            if frame_index in wanted:
                array = frame.to_ndarray(format="rgb24")
                image = Image.fromarray(array, mode="RGB")
                if image.width > 320:
                    height = max(1, round(image.height * 320 / image.width))
                    image = image.resize((320, height), Image.Resampling.LANCZOS)
                name = f"thumb-{len(saved):03d}.png"
                destination = directory / name
                image.save(destination, format="PNG", optimize=False)
                saved[frame_index] = f"thumbs/{name}"
            frame_index += 1
    thumbnails = []
    for index in indices:
        if index not in saved:
            continue
        thumbnails.append(
            {
                "frame": index,
                "time": float(Fraction(index, 1) / fps),
                "src": saved[index],
            }
        )
    return thumbnails


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _html_safe_json(data: Any) -> str:
    text = json.dumps(
        data,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _html_document(title: str, data_json: str) -> str:
    escaped_title = html.escape(title, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{escaped_title}</title>\n"
        '  <link rel="stylesheet" href="player.css">\n'
        "</head>\n"
        '<body class="osc-page">\n'
        '  <main class="osc-shell">\n'
        '    <div id="osc-player" class="osc-player-host" data-osc-player></div>\n'
        "    <noscript>This player requires JavaScript.</noscript>\n"
        "  </main>\n"
        '  <script id="osc-player-data" type="application/json">'
        + data_json
        + "</script>\n"
        '  <script src="player.js"></script>\n'
        "  <script>\n"
        "  (function () {\n"
        '    "use strict";\n'
        '    var host = document.getElementById("osc-player");\n'
        '    var dataElement = document.getElementById("osc-player-data");\n'
        '    if (!host || !dataElement || !window.OpenScissorsPlayer) { return; }\n'
        "    var data;\n"
        "    try {\n"
        "      data = JSON.parse(dataElement.textContent || \"{}\");\n"
        "    } catch (error) {\n"
        '      host.textContent = "Player data could not be parsed.";\n'
        "      return;\n"
        "    }\n"
        "    try {\n"
        "      window.__oscPlayer = window.OpenScissorsPlayer.create(host, { data: data });\n"
        "    } catch (error) {\n"
        '      host.textContent = "Player failed to start: " + (error && error.message ? error.message : String(error));\n'
        "    }\n"
        "  })();\n"
        "  </script>\n"
        "</body>\n"
        "</html>\n"
    )


PLAYER_CSS = """html, body { margin: 0; padding: 0; background: #111; color: #f5f5f5; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
.osc-page { min-height: 100vh; display: flex; justify-content: center; align-items: flex-start; padding: 12px; box-sizing: border-box; }
.osc-shell { width: 100%; max-width: 1120px; }
.osc-player { width: 100%; background: #181818; border: 1px solid #333; border-radius: 10px; overflow: hidden; box-sizing: border-box; }
.osc-stage { position: relative; width: 100%; background: #000; line-height: 0; }
.osc-video { display: block; width: 100%; height: auto; max-height: 78vh; background: #000; }
.osc-captions { position: absolute; left: 5%; right: 5%; bottom: 6%; text-align: center; pointer-events: none; white-space: pre-line; font-size: clamp(16px, 3vw, 34px); font-weight: 600; text-shadow: 0 2px 5px #000; color: #fff; line-height: 1.25; }
.osc-captions[hidden] { display: none; }
.osc-overlay { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; background: rgba(0, 0, 0, 0.78); padding: 18px; text-align: center; line-height: 1.4; }
.osc-overlay[hidden] { display: none; }
.osc-overlay-message { max-width: 42rem; overflow-wrap: anywhere; }
.osc-button { appearance: none; border: 1px solid #555; background: #262626; color: #fff; border-radius: 6px; padding: 6px 12px; font: inherit; cursor: pointer; }
.osc-button:hover { background: #343434; }
.osc-button:focus-visible, .osc-slider:focus-visible, .osc-control-input:focus-visible { outline: 2px solid #7ab7ff; outline-offset: 2px; }
.osc-timeline-wrap { padding: 10px 12px 4px; }
.osc-timeline { position: relative; height: 24px; margin-bottom: 4px; background: #242424; border-radius: 4px; overflow: hidden; cursor: pointer; }
.osc-timeline-range { position: absolute; top: 0; bottom: 0; background: rgba(122, 183, 255, 0.22); pointer-events: none; }
.osc-marker { position: absolute; top: 0; bottom: 0; width: 2px; background: #ffd166; cursor: pointer; }
.osc-marker:hover { width: 4px; }
.osc-slider { width: 100%; margin: 0; accent-color: #7ab7ff; }
.osc-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px 10px; }
.osc-readout { font-variant-numeric: tabular-nums; font-size: 0.9rem; color: #d0d0d0; margin-left: auto; }
.osc-toggle { display: inline-flex; align-items: center; gap: 4px; font-size: 0.9rem; }
.osc-controls { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; padding: 0 12px 12px; }
.osc-controls:empty { display: none; }
.osc-control { display: flex; flex-direction: column; gap: 4px; font-size: 0.85rem; }
.osc-control-row { display: flex; align-items: center; gap: 6px; }
.osc-control-input { width: 100%; box-sizing: border-box; }
.osc-thumbnails { display: flex; gap: 8px; overflow-x: auto; padding: 0 12px 12px; }
.osc-thumb { padding: 0; border: 2px solid transparent; background: transparent; border-radius: 4px; cursor: pointer; flex: 0 0 auto; }
.osc-thumb.active { border-color: #7ab7ff; }
.osc-thumb img { display: block; width: 96px; height: auto; border-radius: 2px; }
@media (max-width: 600px) { .osc-readout { margin-left: 0; width: 100%; } .osc-video { max-height: 58vh; } }
"""

PLAYER_JS = r'''/* OpenScissors embeddable player. No external dependencies. */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (typeof root !== "undefined" && root) {
    root.OpenScissorsPlayer = api;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this), function () {
  "use strict";

  var VERSION = "1.0.0";
  var FORMAT = "openscissors.player/1";

  function parseRate(value, fallback) {
    if (typeof value === "number" && isFinite(value) && value > 0) { return value; }
    if (typeof value === "string") {
      var text = value.trim();
      var slash = text.indexOf("/");
      if (slash > 0) {
        var n = Number(text.slice(0, slash));
        var d = Number(text.slice(slash + 1));
        if (isFinite(n) && isFinite(d) && n > 0 && d > 0) { return n / d; }
      }
      var parsed = Number(text);
      if (isFinite(parsed) && parsed > 0) { return parsed; }
    }
    return fallback > 0 ? fallback : 30;
  }

  function finiteNumber(value, fallback) {
    var n = typeof value === "number" ? value : Number(value);
    return isFinite(n) ? n : fallback;
  }

  function clampInt(value, low, high) {
    var n = Math.round(finiteNumber(value, low));
    if (n < low) { return low; }
    if (n > high) { return high; }
    return n;
  }

  function cloneJson(value) {
    if (value === undefined) { return null; }
    return JSON.parse(JSON.stringify(value));
  }

  function normalizeData(input) {
    if (!input || typeof input !== "object" || Array.isArray(input)) {
      throw new Error("OpenScissors player data must be an object");
    }
    var data = cloneJson(input);
    var fpsRate = parseRate(data.fps, parseRate(data.fpsValue, 30));
    var durationFrames;
    if (data.durationFrames !== undefined) {
      durationFrames = Math.max(1, Math.round(finiteNumber(data.durationFrames, 1)));
    } else if (data.duration !== undefined) {
      durationFrames = Math.max(1, Math.round(finiteNumber(data.duration, 0) * fpsRate));
    } else {
      durationFrames = 1;
    }
    var markers = [];
    if (Array.isArray(data.markers)) {
      data.markers.forEach(function (item, index) {
        if (!item || typeof item !== "object") { return; }
        var at = item.at !== undefined ? item.at : (item.frame !== undefined ? item.frame : finiteNumber(item.time, 0) * fpsRate);
        markers.push({
          id: String(item.id !== undefined ? item.id : "marker-" + (index + 1)),
          at: clampInt(at, 0, durationFrames),
          frame: clampInt(at, 0, durationFrames),
          kind: String(item.kind || "event"),
          text: String(item.text || "")
        });
      });
      markers.sort(function (a, b) {
        if (a.at !== b.at) { return a.at - b.at; }
        return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
      });
    }
    var captions = [];
    if (Array.isArray(data.captions)) {
      data.captions.forEach(function (item, index) {
        if (!item || typeof item !== "object") { return; }
        var start = item.startFrame !== undefined ? item.startFrame : finiteNumber(item.start, 0) * fpsRate;
        var end = item.endFrame !== undefined ? item.endFrame : finiteNumber(item.end, 0) * fpsRate;
        start = clampInt(start, 0, durationFrames - 1);
        end = clampInt(end, 1, durationFrames);
        if (end <= start) { return; }
        captions.push({
          id: String(item.id !== undefined ? item.id : "cue-" + (index + 1)),
          startFrame: start,
          endFrame: end,
          text: String(item.text !== undefined ? item.text : ""),
          style: String(item.style || "Default"),
          speaker: String(item.speaker || "")
        });
      });
    }
    captions.sort(function (a, b) { return a.startFrame - b.startFrame || a.endFrame - b.endFrame; });
    var styles = {};
    if (data.styles && typeof data.styles === "object" && !Array.isArray(data.styles)) {
      Object.keys(data.styles).forEach(function (name) {
        var entry = data.styles[name];
        if (entry && typeof entry === "object") {
          var clean = {};
          if (typeof entry.color === "string" && /^#[0-9A-Fa-f]{3,8}$/.test(entry.color)) { clean.color = entry.color; }
          if (typeof entry.fontFamily === "string") { clean.fontFamily = entry.fontFamily; }
          if (typeof entry.fontSize === "string") { clean.fontSize = entry.fontSize; }
          if (typeof entry.textShadow === "string") { clean.textShadow = entry.textShadow; }
          styles[String(name)] = clean;
        }
      });
    }
    var controls = [];
    if (Array.isArray(data.controls)) {
      data.controls.forEach(function (item, index) {
        if (!item || typeof item !== "object") { return; }
        var control = {
          id: String(item.id !== undefined ? item.id : "control-" + (index + 1)),
          type: String(item.type || "range"),
          label: String(item.label || item.id || "Control"),
          prop: item.prop !== undefined && item.prop !== null ? String(item.prop) : null,
          value: item.value !== undefined ? cloneJson(item.value) : null
        };
        if (item.min !== undefined) { control.min = finiteNumber(item.min, 0); }
        if (item.max !== undefined) { control.max = finiteNumber(item.max, 100); }
        if (item.step !== undefined) { control.step = finiteNumber(item.step, 1); }
        if (Array.isArray(item.options)) {
          control.options = item.options.map(function (option) {
            if (option && typeof option === "object") {
              return { label: String(option.label !== undefined ? option.label : option.value), value: cloneJson(option.value) };
            }
            return { label: String(option), value: option };
          });
        }
        controls.push(control);
      });
    }
    var props = data.props && typeof data.props === "object" && !Array.isArray(data.props) ? cloneJson(data.props) : {};
    controls.forEach(function (control) {
      if (control.prop && Object.prototype.hasOwnProperty.call(props, control.prop)) {
        control.value = props[control.prop];
      } else if (control.prop && control.value !== null) {
        props[control.prop] = control.value;
      }
    });
    var thumbnails = Array.isArray(data.thumbnails) ? data.thumbnails.filter(function (item) {
      return item && typeof item === "object" && typeof item.src === "string";
    }).map(function (item) {
      return {
        frame: clampInt(item.frame !== undefined ? item.frame : finiteNumber(item.time, 0) * fpsRate, 0, durationFrames - 1),
        time: finiteNumber(item.time, 0),
        src: String(item.src)
      };
    }) : [];
    return {
      raw: data,
      format: String(data.format || FORMAT),
      title: String(data.title || data.sequence || "OpenScissors Player"),
      sequence: String(data.sequence || "main"),
      fps: data.fps !== undefined ? String(data.fps) : String(fpsRate),
      fpsRate: fpsRate,
      durationFrames: durationFrames,
      duration: durationFrames / fpsRate,
      width: Math.max(1, Math.round(finiteNumber(data.width, 16))),
      height: Math.max(1, Math.round(finiteNumber(data.height, 9))),
      preview: typeof data.preview === "string" && data.preview ? data.preview : "preview.mp4",
      poster: typeof data.poster === "string" && data.poster ? data.poster : null,
      markers: markers,
      captions: captions,
      styles: styles,
      props: props,
      controls: controls,
      thumbnails: thumbnails
    };
  }

  function Emitter() {
    this._listeners = {};
  }
  Emitter.prototype.on = function (event, callback) {
    if (typeof callback !== "function") { throw new TypeError("Listener must be a function"); }
    var name = String(event);
    if (!this._listeners[name]) { this._listeners[name] = []; }
    this._listeners[name].push(callback);
    var self = this;
    return function () { self.off(name, callback); };
  };
  Emitter.prototype.off = function (event, callback) {
    var name = String(event);
    var list = this._listeners[name];
    if (!list) { return; }
    this._listeners[name] = list.filter(function (item) { return item !== callback; });
  };
  Emitter.prototype.emit = function (event, payload) {
    var list = (this._listeners[String(event)] || []).slice();
    for (var i = 0; i < list.length; i += 1) {
      try { list[i](payload); } catch (error) {
        if (typeof console !== "undefined" && console.error) { console.error(error); }
      }
    }
  };
  Emitter.prototype.clear = function () { this._listeners = {}; };

  function createStateMachine(input) {
    var data = normalizeData(input);
    var state = {
      frame: 0,
      playing: false,
      loop: false,
      loopRange: null,
      props: cloneJson(data.props),
      controls: cloneJson(data.controls),
      captionsVisible: true,
      error: null,
      ended: false,
      source: data.preview,
      poster: data.poster,
      volume: 1,
      muted: false,
      playbackRate: 1,
      destroyed: false
    };
    var position = 0;
    var emitter = new Emitter();

    function emit(event, payload) { emitter.emit(event, payload); }
    function timeForFrame(frame) {
      return clampInt(frame, 0, data.durationFrames - 1) / data.fpsRate;
    }
    function frameForTime(seconds) {
      return clampInt(finiteNumber(seconds, 0) * data.fpsRate, 0, data.durationFrames - 1);
    }
    function duration() { return data.durationFrames / data.fpsRate; }
    function currentTime() { return timeForFrame(state.frame); }
    function activeCaptions(frame) {
      var at = frame === undefined ? state.frame : clampInt(frame, 0, data.durationFrames - 1);
      return data.captions.filter(function (cue) { return cue.startFrame <= at && at < cue.endFrame; });
    }
    function markerAt(frame) {
      var at = frame === undefined ? state.frame : clampInt(frame, 0, data.durationFrames - 1);
      for (var i = 0; i < data.markers.length; i += 1) {
        if (data.markers[i].at === at) { return data.markers[i]; }
      }
      return null;
    }
    function markersAt(frame) {
      var at = frame === undefined ? state.frame : clampInt(frame, 0, data.durationFrames - 1);
      return data.markers.filter(function (item) { return item.at === at; });
    }
    function announceMarkers(oldFrame, newFrame) {
      if (oldFrame === newFrame) { return; }
      var previous = markersAt(oldFrame).map(function (item) { return item.id; });
      markersAt(newFrame).forEach(function (item) {
        if (previous.indexOf(item.id) < 0) { emit("marker", { marker: cloneJson(item), frame: newFrame }); }
      });
    }
    function frameUpdate(oldFrame, includeSeek) {
      if (oldFrame === state.frame) { return; }
      var payload = { frame: state.frame, previous: oldFrame, time: currentTime(), duration: duration() };
      emit("frame", payload);
      emit("timeupdate", payload);
    }
    function loopBounds() {
      if (state.loopRange) { return { start: state.loopRange.start, end: state.loopRange.end }; }
      return { start: 0, end: data.durationFrames };
    }
    function safeFrame(frame) { return clampInt(frame, 0, data.durationFrames - 1); }
    function seekFrame(frame) {
      var next = safeFrame(frame);
      var old = state.frame;
      state.frame = next;
      position = next;
      state.ended = false;
      emit("seek", { frame: next, previous: old, time: currentTime() });
      frameUpdate(old, true);
      announceMarkers(old, next);
      return state.frame;
    }
    function seekTime(seconds) { return seekFrame(frameForTime(seconds)); }
    function step(delta) { return seekFrame(state.frame + Math.round(finiteNumber(delta, 0))); }
    function syncFrame(frame) {
      var next = safeFrame(frame);
      var old = state.frame;
      if (next === old) { return next; }
      state.frame = next;
      position = next;
      announceMarkers(old, next);
      frameUpdate(old, false);
      return state.frame;
    }
    function play() {
      if (state.destroyed) { return; }
      if (state.error) { throw new Error("Player is in an error state; call recover() first"); }
      if (state.playing) { return; }
      if (state.ended || state.frame >= data.durationFrames - 1) {
        var bounds = loopBounds();
        if (state.loop && state.frame >= bounds.end - 1) { seekFrame(bounds.start); }
        else if (state.ended || state.frame >= data.durationFrames - 1) { seekFrame(0); }
      }
      state.playing = true;
      state.ended = false;
      position = state.frame;
      emit("play", { frame: state.frame, time: currentTime() });
    }
    function pause() {
      if (!state.playing) { return; }
      state.playing = false;
      emit("pause", { frame: state.frame, time: currentTime(), ended: state.ended });
    }
    function toggle() {
      if (state.playing) { pause(); return false; }
      play();
      return true;
    }
    function normalizeRange(range) {
      var start;
      var end;
      if (Array.isArray(range)) { start = range[0]; end = range[1]; }
      else if (range && typeof range === "object") { start = range.start; end = range.end; }
      else { return null; }
      start = clampInt(start, 0, data.durationFrames - 1);
      end = clampInt(end, 1, data.durationFrames);
      if (end <= start) { throw new RangeError("Loop range end must be greater than start"); }
      return { start: start, end: end };
    }
    function setLoop(enabled, range) {
      var shouldEnable;
      var suppliedRange = range;
      if (enabled && typeof enabled === "object") {
        shouldEnable = true;
        suppliedRange = enabled;
      } else {
        shouldEnable = Boolean(enabled);
      }
      if (suppliedRange !== undefined && suppliedRange !== null) {
        state.loopRange = normalizeRange(suppliedRange);
      }
      state.loop = shouldEnable;
      emit("loop", { loop: state.loop, range: state.loopRange ? cloneJson(state.loopRange) : null });
      return { loop: state.loop, range: state.loopRange ? cloneJson(state.loopRange) : null };
    }
    function setRange(start, end) {
      state.loopRange = normalizeRange([start, end]);
      emit("loop", { loop: state.loop, range: cloneJson(state.loopRange) });
      return cloneJson(state.loopRange);
    }
    function clearRange() {
      state.loopRange = null;
      emit("loop", { loop: state.loop, range: null });
    }
    function tick(deltaSeconds) {
      if (!state.playing || state.destroyed) { return state.frame; }
      var delta = finiteNumber(deltaSeconds, 0);
      if (delta <= 0) { return state.frame; }
      position += delta * data.fpsRate * state.playbackRate;
      var bounds = loopBounds();
      if (position >= bounds.end) {
        if (state.loop) {
          var span = bounds.end - bounds.start;
          var fromFrame = state.frame;
          position = bounds.start + ((position - bounds.start) % span);
          var wrapped = Math.floor(position + 1e-9);
          if (wrapped >= bounds.end) { wrapped = bounds.end - 1; }
          var oldWrap = state.frame;
          state.frame = safeFrame(wrapped);
          emit("loop", { from: fromFrame, to: state.frame, range: cloneJson(bounds) });
          announceMarkers(oldWrap, state.frame);
          frameUpdate(oldWrap, false);
          return state.frame;
        }
        var old = state.frame;
        state.frame = safeFrame(data.durationFrames - 1);
        position = state.frame;
        state.playing = false;
        state.ended = true;
        frameUpdate(old, false);
        emit("ended", { frame: state.frame, time: currentTime() });
        emit("pause", { frame: state.frame, time: currentTime(), ended: true });
        return state.frame;
      }
      var next = Math.floor(position + 1e-9);
      if (next < 0) { next = 0; }
      if (next >= data.durationFrames) { next = data.durationFrames - 1; }
      var oldFrame = state.frame;
      if (next !== oldFrame) {
        state.frame = next;
        announceMarkers(oldFrame, next);
        frameUpdate(oldFrame, false);
      }
      return state.frame;
    }
    function controlById(id) {
      for (var i = 0; i < state.controls.length; i += 1) {
        if (state.controls[i].id === String(id)) { return state.controls[i]; }
      }
      return null;
    }
    function coerceControlValue(control, value) {
      if (control.type === "checkbox") { return Boolean(value); }
      if (control.type === "range" || control.type === "number") {
        var numeric = finiteNumber(value, 0);
        if (control.min !== undefined && numeric < control.min) { numeric = control.min; }
        if (control.max !== undefined && numeric > control.max) { numeric = control.max; }
        return numeric;
      }
      if (control.type === "select" && Array.isArray(control.options)) {
        var matched = control.options.some(function (option) { return JSON.stringify(option.value) === JSON.stringify(value); });
        if (!matched && control.options.length) { return control.options[0].value; }
        return value;
      }
      if (control.type === "text") { return String(value === undefined || value === null ? "" : value); }
      return value;
    }
    function syncControlProp(control) {
      if (!control.prop) { return; }
      state.props[control.prop] = cloneJson(control.value);
    }
    function setProp(name, value) {
      var key = String(name);
      var safeValue = cloneJson(value);
      var old = state.props[key];
      state.props[key] = safeValue;
      state.controls.forEach(function (control) {
        if (control.prop === key) {
          control.value = cloneJson(safeValue);
          emit("control", { id: control.id, value: control.value, prop: key, control: cloneJson(control) });
        }
      });
      emit("prop", { name: key, value: safeValue, previous: old });
      emit("props", { props: cloneJson(state.props), changed: [key] });
      return safeValue;
    }
    function updateProps(values) {
      if (!values || typeof values !== "object" || Array.isArray(values)) {
        throw new TypeError("updateProps expects an object");
      }
      var changed = [];
      Object.keys(values).forEach(function (key) {
        var safeValue = cloneJson(values[key]);
        var old = state.props[key];
        if (JSON.stringify(old) !== JSON.stringify(safeValue)) {
          changed.push(key);
          state.props[key] = safeValue;
          state.controls.forEach(function (control) {
            if (control.prop === key) {
              control.value = cloneJson(safeValue);
              emit("control", { id: control.id, value: control.value, prop: key, control: cloneJson(control) });
            }
          });
          emit("prop", { name: key, value: safeValue, previous: old });
        }
      });
      emit("props", { props: cloneJson(state.props), changed: changed });
      emit("controls", { controls: cloneJson(state.controls) });
      return cloneJson(state.props);
    }
    function setControl(id, value) {
      var control = controlById(id);
      if (!control) { throw new RangeError("Unknown control: " + id); }
      var nextValue = coerceControlValue(control, value);
      var old = control.value;
      control.value = nextValue;
      syncControlProp(control);
      emit("control", { id: control.id, value: cloneJson(nextValue), previous: cloneJson(old), prop: control.prop, control: cloneJson(control) });
      emit("controls", { controls: cloneJson(state.controls) });
      if (control.prop) {
        emit("prop", { name: control.prop, value: cloneJson(nextValue), previous: old });
        emit("props", { props: cloneJson(state.props), changed: [control.prop] });
      }
      return nextValue;
    }
    function normalizeControlList(items) {
      if (!Array.isArray(items)) { throw new TypeError("updateControls expects an array"); }
      return items.map(function (item, index) {
        if (!item || typeof item !== "object") { throw new TypeError("Control must be an object"); }
        var control = {
          id: String(item.id !== undefined ? item.id : "control-" + (index + 1)),
          type: String(item.type || "range"),
          label: String(item.label || item.id || "Control"),
          prop: item.prop !== undefined && item.prop !== null ? String(item.prop) : null,
          value: item.value !== undefined ? cloneJson(item.value) : null
        };
        if (item.min !== undefined) { control.min = finiteNumber(item.min, 0); }
        if (item.max !== undefined) { control.max = finiteNumber(item.max, 100); }
        if (item.step !== undefined) { control.step = finiteNumber(item.step, 1); }
        if (Array.isArray(item.options)) {
          control.options = item.options.map(function (option) {
            if (option && typeof option === "object") {
              return { label: String(option.label !== undefined ? option.label : option.value), value: cloneJson(option.value) };
            }
            return { label: String(option), value: option };
          });
        }
        if (control.prop && Object.prototype.hasOwnProperty.call(state.props, control.prop)) {
          control.value = cloneJson(state.props[control.prop]);
        }
        return control;
      });
    }
    function updateControls(items) {
      state.controls = normalizeControlList(items);
      state.controls.forEach(syncControlProp);
      emit("controls", { controls: cloneJson(state.controls) });
      return cloneJson(state.controls);
    }
    function setCaptionsVisible(visible) {
      state.captionsVisible = Boolean(visible);
      emit("captions", { visible: state.captionsVisible });
      return state.captionsVisible;
    }
    function setVolume(value) {
      state.volume = Math.max(0, Math.min(1, finiteNumber(value, state.volume)));
      emit("volume", { volume: state.volume });
      return state.volume;
    }
    function setMuted(value) {
      state.muted = Boolean(value);
      emit("muted", { muted: state.muted });
      return state.muted;
    }
    function setPlaybackRate(value) {
      var rate = finiteNumber(value, state.playbackRate);
      if (rate <= 0) { throw new RangeError("Playback rate must be positive"); }
      state.playbackRate = rate;
      emit("rate", { rate: state.playbackRate });
      return state.playbackRate;
    }
    function fail(error) {
      var payload;
      if (typeof error === "string") { payload = { code: "player_error", message: error }; }
      else if (error && typeof error === "object") { payload = { code: String(error.code || "player_error"), message: String(error.message || "Playback error") }; }
      else { payload = { code: "player_error", message: String(error) }; }
      state.error = payload;
      state.playing = false;
      emit("error", payload);
      return cloneJson(payload);
    }
    function recover() {
      state.error = null;
      state.ended = false;
      emit("recover", { source: state.source });
      return true;
    }
    function setSource(source, options) {
      state.source = String(source);
      if (options && typeof options === "object" && options.poster !== undefined) {
        state.poster = options.poster ? String(options.poster) : null;
      }
      state.error = null;
      state.ended = false;
      emit("source", { source: state.source, poster: state.poster });
      return state.source;
    }
    function reset() {
      state.playing = false;
      state.ended = false;
      state.error = null;
      state.frame = 0;
      position = 0;
      emit("reset", { frame: 0 });
      return 0;
    }
    function getState() {
      return {
        format: data.format,
        title: data.title,
        sequence: data.sequence,
        fps: data.fps,
        fpsRate: data.fpsRate,
        durationFrames: data.durationFrames,
        duration: duration(),
        frame: state.frame,
        time: currentTime(),
        playing: state.playing,
        loop: state.loop,
        loopRange: state.loopRange ? cloneJson(state.loopRange) : null,
        props: cloneJson(state.props),
        controls: cloneJson(state.controls),
        captionsVisible: state.captionsVisible,
        captions: cloneJson(activeCaptions(state.frame)),
        marker: markerAt(state.frame) ? cloneJson(markerAt(state.frame)) : null,
        markers: cloneJson(data.markers),
        error: state.error ? cloneJson(state.error) : null,
        ended: state.ended,
        source: state.source,
        poster: state.poster,
        volume: state.volume,
        muted: state.muted,
        playbackRate: state.playbackRate,
        destroyed: state.destroyed
      };
    }
    function destroy() {
      if (!state.destroyed) {
        state.playing = false;
        state.destroyed = true;
        emit("destroy", {});
        emitter.clear();
      }
    }
    var machine = {
      data: data,
      on: function (event, callback) { return emitter.on(event, callback); },
      off: function (event, callback) { emitter.off(event, callback); },
      emit: emit,
      play: play,
      pause: pause,
      toggle: toggle,
      seekFrame: seekFrame,
      seek: seekFrame,
      seekTime: seekTime,
      step: step,
      frameStep: step,
      syncFrame: syncFrame,
      setLoop: setLoop,
      setRange: setRange,
      clearRange: clearRange,
      tick: tick,
      setProp: setProp,
      updateProps: updateProps,
      setControl: setControl,
      updateControls: updateControls,
      controlById: controlById,
      setCaptionsVisible: setCaptionsVisible,
      setVolume: setVolume,
      setMuted: setMuted,
      setPlaybackRate: setPlaybackRate,
      fail: fail,
      recover: recover,
      setSource: setSource,
      reset: reset,
      getState: getState,
      snapshot: getState,
      destroy: destroy,
      timeForFrame: timeForFrame,
      frameForTime: frameForTime,
      duration: duration,
      currentTime: currentTime,
      activeCaptions: activeCaptions,
      captionsAt: activeCaptions,
      markerAt: markerAt,
      markersAt: markersAt
    };
    return machine;
  }

  function makeElement(doc, tag, className, text) {
    var node = doc.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function create(container, options) {
    if (!container || typeof container.appendChild !== "function") {
      throw new TypeError("OpenScissorsPlayer.create requires a DOM container");
    }
    options = options || {};
    var input = options.data;
    if (!input && options.dataElement) {
      input = JSON.parse((options.dataElement.textContent || "{}"));
    }
    if (!input) {
      throw new Error("OpenScissorsPlayer.create requires options.data");
    }
    if (options.autoplay) {
      // Autoplay is explicit and best-effort; the browser may reject it.
    }
    var sm = createStateMachine(input);
    var data = sm.data;
    var doc = container.ownerDocument || (typeof document !== "undefined" ? document : null);
    if (!doc) { throw new Error("No document available for player creation"); }
    var events = new Emitter();
    var destroyed = false;
    var ticker = null;
    var rebuildingControls = false;
    var controlsSignature = "";

    var root = makeElement(doc, "div", "osc-player");
    root.setAttribute("data-osc-player-instance", "true");
    var stage = makeElement(doc, "div", "osc-stage");
    var video = makeElement(doc, "video", "osc-video");
    video.setAttribute("playsinline", "");
    video.setAttribute("preload", "metadata");
    video.setAttribute("controls", "false");
    video.src = data.preview;
    if (data.poster) { video.setAttribute("poster", data.poster); }
    var captionsLayer = makeElement(doc, "div", "osc-captions");
    captionsLayer.setAttribute("aria-live", "polite");
    captionsLayer.hidden = true;
    var overlay = makeElement(doc, "div", "osc-overlay");
    overlay.hidden = true;
    var overlayMessage = makeElement(doc, "div", "osc-overlay-message", "");
    var retryButton = makeElement(doc, "button", "osc-button", "Retry");
    retryButton.type = "button";
    overlay.appendChild(overlayMessage);
    overlay.appendChild(retryButton);
    stage.appendChild(video);
    stage.appendChild(captionsLayer);
    stage.appendChild(overlay);

    var timelineWrap = makeElement(doc, "div", "osc-timeline-wrap");
    var timeline = makeElement(doc, "div", "osc-timeline");
    timeline.style.touchAction = "manipulation";
    var rangeHighlight = makeElement(doc, "div", "osc-timeline-range");
    rangeHighlight.hidden = true;
    timeline.appendChild(rangeHighlight);
    var markerNodes = [];
    data.markers.forEach(function (marker) {
      var node = makeElement(doc, "button", "osc-marker");
      node.type = "button";
      node.style.left = (data.durationFrames > 0 ? Math.max(0, Math.min(100, (marker.at / data.durationFrames) * 100)) : 0) + "%";
      node.title = marker.kind + ": " + marker.text;
      node.setAttribute("aria-label", "Seek to " + marker.kind + " marker " + marker.text);
      node.addEventListener("click", function (event) {
        if (event && event.stopPropagation) { event.stopPropagation(); }
        instance.seek(marker.at);
      });
      timeline.appendChild(node);
      markerNodes.push({ marker: marker, node: node });
    });
    var slider = makeElement(doc, "input", "osc-slider");
    slider.type = "range";
    slider.min = "0";
    slider.max = String(Math.max(0, data.durationFrames - 1));
    slider.step = "1";
    slider.value = "0";
    slider.setAttribute("aria-label", "Timeline position");
    timelineWrap.appendChild(timeline);
    timelineWrap.appendChild(slider);

    var toolbar = makeElement(doc, "div", "osc-toolbar");
    var playButton = makeElement(doc, "button", "osc-button", "Play");
    playButton.type = "button";
    var prevButton = makeElement(doc, "button", "osc-button", "Prev frame");
    prevButton.type = "button";
    var nextButton = makeElement(doc, "button", "osc-button", "Next frame");
    nextButton.type = "button";
    var loopLabel = makeElement(doc, "label", "osc-toggle");
    var loopCheckbox = makeElement(doc, "input", "");
    loopCheckbox.type = "checkbox";
    loopCheckbox.checked = false;
    loopLabel.appendChild(loopCheckbox);
    loopLabel.appendChild(doc.createTextNode(" Loop"));
    var captionsLabel = makeElement(doc, "label", "osc-toggle");
    var captionsCheckbox = makeElement(doc, "input", "");
    captionsCheckbox.type = "checkbox";
    captionsCheckbox.checked = true;
    captionsLabel.appendChild(captionsCheckbox);
    captionsLabel.appendChild(doc.createTextNode(" Captions"));
    if (!data.captions.length) { captionsLabel.hidden = true; }
    var readout = makeElement(doc, "span", "osc-readout", "00:00.000 / 00:00.000");
    toolbar.appendChild(playButton);
    toolbar.appendChild(prevButton);
    toolbar.appendChild(nextButton);
    toolbar.appendChild(loopLabel);
    toolbar.appendChild(captionsLabel);
    toolbar.appendChild(readout);

    var controlsWrap = makeElement(doc, "div", "osc-controls");
    var thumbnailsWrap = makeElement(doc, "div", "osc-thumbnails");
    if (!data.thumbnails.length) { thumbnailsWrap.hidden = true; }
    var thumbnailButtons = [];
    data.thumbnails.forEach(function (thumb, index) {
      var button = makeElement(doc, "button", "osc-thumb");
      button.type = "button";
      var image = makeElement(doc, "img", "");
      image.src = thumb.src;
      image.alt = "Thumbnail at frame " + thumb.frame;
      image.loading = "lazy";
      button.appendChild(image);
      button.addEventListener("click", function () { instance.seek(thumb.frame); });
      thumbnailsWrap.appendChild(button);
      thumbnailButtons.push({ frame: thumb.frame, button: button });
    });

    root.appendChild(stage);
    root.appendChild(timelineWrap);
    root.appendChild(toolbar);
    root.appendChild(controlsWrap);
    root.appendChild(thumbnailsWrap);
    container.appendChild(root);
    var instance = {
      version: VERSION,
      format: FORMAT,
      element: root,
      video: video,
      stateMachine: sm
    };

    function emit(event, payload) { events.emit(event, payload); }
    function formatTime(seconds) {
      var total = Math.max(0, finiteNumber(seconds, 0));
      var minutes = Math.floor(total / 60);
      var secs = total - minutes * 60;
      var whole = Math.floor(secs);
      var millis = Math.round((secs - whole) * 1000);
      if (millis === 1000) { millis = 0; whole += 1; }
      return String(minutes).padStart(2, "0") + ":" + String(whole).padStart(2, "0") + "." + String(millis).padStart(3, "0");
    }
    function applyCaptionStyle(node, cue) {
      node.style.color = "";
      node.style.fontSize = "";
      node.style.fontFamily = "";
      node.style.textShadow = "";
      var style = data.styles[cue.style];
      if (style) {
        if (style.color) { node.style.color = style.color; }
        if (style.fontSize) { node.style.fontSize = style.fontSize; }
        if (style.fontFamily) { node.style.fontFamily = style.fontFamily; }
        if (style.textShadow) { node.style.textShadow = style.textShadow; }
      }
    }
    function renderFrame(frame) {
      slider.value = String(frame);
      readout.textContent = formatTime(sm.currentTime()) + " / " + formatTime(sm.duration());
      var active = sm.activeCaptions(frame);
      if (stateSnapshot().captionsVisible && active.length) {
        var cue = active[0];
        captionsLayer.textContent = active.map(function (item) { return item.text; }).join("\n");
        applyCaptionStyle(captionsLayer, cue);
        captionsLayer.hidden = false;
      } else {
        captionsLayer.textContent = "";
        captionsLayer.hidden = true;
      }
      thumbnailButtons.forEach(function (item) {
        if (item.frame === frame) { item.button.classList.add("active"); }
        else { item.button.classList.remove("active"); }
      });
    }
    function stateSnapshot() { return sm.getState(); }
    function syncControlValues() {
      if (rebuildingControls) { return; }
      var controls = sm.getState().controls;
      controls.forEach(function (control) {
        var input = controlsWrap.querySelector('[data-control-id="' + control.id + '"]');
        if (!input) { return; }
        if (control.type === "checkbox") { input.checked = Boolean(control.value); }
        else if (control.type === "button") { input.textContent = control.label; }
        else { input.value = control.value === null || control.value === undefined ? "" : String(control.value); }
      });
    }
    function buildControls() {
      rebuildingControls = true;
      while (controlsWrap.firstChild) { controlsWrap.removeChild(controlsWrap.firstChild); }
      var controls = sm.getState().controls;
      controlsSignature = JSON.stringify(controls.map(function (item) { return [item.id, item.type, item.label, item.options || null]; }));
      controls.forEach(function (control) {
        var wrapper = makeElement(doc, "div", "osc-control");
        wrapper.setAttribute("data-control-wrapper", control.id);
        var label = makeElement(doc, "label", "", control.label);
        label.setAttribute("for", "osc-control-" + control.id);
        if (control.type === "button") {
          var button = makeElement(doc, "button", "osc-button osc-control-input", control.label);
          button.type = "button";
          button.setAttribute("data-control-id", control.id);
          button.addEventListener("click", function () { instance.setControl(control.id, 1); });
          wrapper.appendChild(button);
          controlsWrap.appendChild(wrapper);
          return;
        }
        var input = makeElement(doc, "input", "osc-control-input");
        input.setAttribute("data-control-id", control.id);
        input.id = "osc-control-" + control.id;
        if (control.type === "select") {
          input = makeElement(doc, "select", "osc-control-input");
          input.setAttribute("data-control-id", control.id);
          input.id = "osc-control-" + control.id;
          (control.options || []).forEach(function (option) {
            var optionNode = makeElement(doc, "option", "", option.label);
            optionNode.value = String(option.value);
            input.appendChild(optionNode);
          });
        } else {
          input.type = control.type;
        }
        if (control.type === "checkbox") {
          input.checked = Boolean(control.value);
          input.addEventListener("change", function () { instance.setControl(control.id, input.checked); });
        } else if (control.type === "select") {
          input.addEventListener("change", function () {
            var chosen = control.value;
            (control.options || []).forEach(function (option) {
              if (String(option.value) === input.value) { chosen = option.value; }
            });
            instance.setControl(control.id, chosen);
          });
        } else {
          input.addEventListener("input", function () {
            instance.setControl(control.id, control.type === "text" ? input.value : Number(input.value));
          });
        }
        if (control.min !== undefined) { input.min = String(control.min); }
        if (control.max !== undefined) { input.max = String(control.max); }
        if (control.step !== undefined) { input.step = String(control.step); }
        if (control.value !== null && control.value !== undefined) { input.value = String(control.value); }
        wrapper.appendChild(label);
        wrapper.appendChild(input);
        controlsWrap.appendChild(wrapper);
      });
      rebuildingControls = false;
      syncControlValues();
    }

    var stateEvents = ["play", "pause", "seek", "frame", "timeupdate", "loop", "prop", "props", "control", "controls", "marker", "error", "recover", "source", "ended", "destroy", "captions", "volume", "muted", "rate", "reset"];
    var unsubscribeState = stateEvents.map(function (name) {
      return sm.on(name, function (payload) {
        if (name === "frame" || name === "timeupdate" || name === "seek" || name === "reset") {
          renderFrame(sm.getState().frame);
        }
        if (name === "play") { playButton.textContent = "Pause"; startTicker(); }
        if (name === "pause") { playButton.textContent = "Play"; stopTicker(); renderFrame(sm.getState().frame); }
        if (name === "loop") {
          loopCheckbox.checked = Boolean(sm.getState().loop);
          updateRangeHighlight();
        }
        if (name === "controls") {
          var current = sm.getState().controls;
          var signature = JSON.stringify(current.map(function (item) { return [item.id, item.type, item.label, item.options || null]; }));
          if (signature !== controlsSignature) { buildControls(); } else { syncControlValues(); }
        }
        if (name === "error") {
          overlay.hidden = false;
          overlayMessage.textContent = "Playback error: " + ((payload && payload.message) || "unknown error");
        }
        if (name === "recover") {
          overlay.hidden = true;
          overlayMessage.textContent = "";
        }
        emit(name, payload);
      });
    });
    function updateRangeHighlight() {
      var state = sm.getState();
      if (!state.loopRange || data.durationFrames <= 0) {
        rangeHighlight.hidden = true;
        return;
      }
      rangeHighlight.hidden = false;
      rangeHighlight.style.left = (state.loopRange.start / data.durationFrames) * 100 + "%";
      rangeHighlight.style.width = ((state.loopRange.end - state.loopRange.start) / data.durationFrames) * 100 + "%";
    }
    function cueAt(fpsRate, seconds) { return sm.frameForTime(seconds); }
    function playbackFrame() {
      var fpsRate = data.fpsRate;
      var current = finiteNumber(video.currentTime, 0);
      var state = sm.getState();
      if (state.loop) {
        var bounds = state.loopRange || { start: 0, end: data.durationFrames };
        var endTime = bounds.end / fpsRate;
        if (current >= endTime - 1e-6) {
          video.currentTime = bounds.start / fpsRate;
          sm.seekFrame(bounds.start);
          return;
        }
      }
      if (video.ended) {
        if (state.loop) {
          var start = state.loopRange ? state.loopRange.start : 0;
          video.currentTime = start / fpsRate;
          sm.seekFrame(start);
          if (state.playing) { video.play().catch(function () {}); }
        } else {
          sm.syncFrame(data.durationFrames - 1);
          sm.pause();
          emit("ended", { frame: data.durationFrames - 1, time: sm.currentTime() });
        }
        return;
      }
      sm.syncFrame(sm.frameForTime(current));
    }
    function startTicker() {
      stopTicker();
      if (destroyed) { return; }
      var raf = typeof window !== "undefined" && typeof window.requestAnimationFrame === "function";
      function loopTick() {
        if (destroyed || !sm.getState().playing) { return; }
        playbackFrame();
        ticker = raf ? window.requestAnimationFrame(loopTick) : setTimeout(loopTick, 33);
      }
      ticker = raf ? window.requestAnimationFrame(loopTick) : setTimeout(loopTick, 33);
    }
    function stopTicker() {
      if (ticker === null) { return; }
      if (typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(ticker);
      }
      if (typeof clearTimeout === "function") { clearTimeout(ticker); }
      ticker = null;
    }
    function videoError() {
      var error = video.error;
      var message = error && error.message ? error.message : "The preview video could not be loaded or decoded.";
      sm.fail({ code: "video_error", message: message });
    }
    video.addEventListener("error", videoError);
    video.addEventListener("ended", function () {
      var state = sm.getState();
      if (state.loop) {
        var bounds = state.loopRange || { start: 0, end: data.durationFrames };
        video.currentTime = bounds.start / data.fpsRate;
        sm.seekFrame(bounds.start);
        if (state.playing) { video.play().catch(function () {}); }
      } else {
        sm.syncFrame(data.durationFrames - 1);
        if (state.playing) { sm.pause(); }
        emit("ended", { frame: data.durationFrames - 1, time: sm.currentTime() });
      }
    });
    video.addEventListener("timeupdate", function () {
      if (destroyed) { return; }
      if (!sm.getState().playing) { sm.syncFrame(sm.frameForTime(video.currentTime)); }
    });
    var onTimelineClick = function (event) {
      if (!timeline || typeof timeline.getBoundingClientRect !== "function") { return; }
      var rect = timeline.getBoundingClientRect();
      if (!rect || rect.width <= 0) { return; }
      var ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      instance.seek(Math.round(ratio * Math.max(0, data.durationFrames - 1)));
    };
    timeline.addEventListener("click", onTimelineClick);
    slider.addEventListener("input", function () {
      if (rebuildingControls) { return; }
      instance.seek(Number(slider.value));
    });
    playButton.addEventListener("click", function () { instance.toggle(); });
    prevButton.addEventListener("click", function () { instance.step(-1); });
    nextButton.addEventListener("click", function () { instance.step(1); });
    loopCheckbox.addEventListener("change", function () { instance.setLoop(loopCheckbox.checked); });
    captionsCheckbox.addEventListener("change", function () { instance.setCaptionsVisible(captionsCheckbox.checked); });
    retryButton.addEventListener("click", function () { instance.recover(); });

    instance.on = function (event, callback) { return events.on(event, callback); };
    instance.off = function (event, callback) { events.off(event, callback); };
    instance.onState = function (event, callback) { return sm.on(event, callback); };
    instance.play = function () {
      if (destroyed) { return instance; }
      sm.play();
      var promise = video.play();
      if (promise && typeof promise.catch === "function") {
        promise.catch(function (error) {
          sm.pause();
          sm.fail({ code: "playback_error", message: (error && error.message) || "Playback was rejected" });
        });
      }
      return instance;
    };
    instance.pause = function () { video.pause(); sm.pause(); return instance; };
    instance.toggle = function () {
      if (sm.getState().playing) { instance.pause(); } else { instance.play(); }
      return instance;
    };
    instance.seek = function (frame) {
      var result = sm.seekFrame(frame);
      try { video.currentTime = sm.timeForFrame(result); } catch (error) { /* before metadata; frame state still updated */ }
      renderFrame(result);
      return result;
    };
    instance.seekTime = function (seconds) { return instance.seek(sm.frameForTime(seconds)); };
    instance.step = function (delta) { return instance.seek(sm.getState().frame + Math.round(finiteNumber(delta, 0))); };
    instance.frameStep = instance.step;
    instance.setLoop = function (enabled, range) { var result = sm.setLoop(enabled, range); updateRangeHighlight(); return result; };
    instance.setRange = function (start, end) { var result = sm.setRange(start, end); updateRangeHighlight(); return result; };
    instance.setLoopRange = instance.setRange;
    instance.setProp = function (name, value) { var result = sm.setProp(name, value); return result; };
    instance.updateProps = function (values) { var result = sm.updateProps(values); syncControlValues(); return result; };
    instance.setControl = function (id, value) { var result = sm.setControl(id, value); syncControlValues(); return result; };
    instance.updateControls = function (controls) { var result = sm.updateControls(controls); buildControls(); return result; };
    instance.setCaptionsVisible = function (visible) {
      var result = sm.setCaptionsVisible(visible);
      captionsCheckbox.checked = Boolean(result);
      return result;
    };
    instance.setVolume = function (value) {
      var result = sm.setVolume(value);
      video.volume = result;
      return result;
    };
    instance.setMuted = function (value) {
      var result = sm.setMuted(value);
      video.muted = result;
      return result;
    };
    instance.getState = function () {
      var state = sm.getState();
      state.destroyed = destroyed;
      try { state.readyState = video.readyState; } catch (error) { state.readyState = 0; }
      return state;
    };
    instance.getData = function () { return cloneJson(data.raw); };
    instance.getVideo = function () { return video; };
    instance.getContainer = function () { return root; };
    instance.recover = function () {
      sm.recover();
      overlay.hidden = true;
      overlayMessage.textContent = "";
      try {
        video.load();
      } catch (error) { /* no-op */ }
      renderFrame(sm.getState().frame);
      return instance;
    };
    instance.setSource = function (source, options) {
      var result = sm.setSource(source, options || {});
      video.src = result;
      if (options && typeof options === "object") {
        if (options.poster !== undefined) {
          if (options.poster) { video.setAttribute("poster", String(options.poster)); }
          else { video.removeAttribute("poster"); }
        }
      }
      try { video.load(); } catch (error) { /* no-op */ }
      overlay.hidden = true;
      renderFrame(sm.getState().frame);
      return instance;
    };
    instance.destroy = function () {
      if (destroyed) { return; }
      destroyed = true;
      stopTicker();
      unsubscribeState.forEach(function (unsubscribe) { if (typeof unsubscribe === "function") { unsubscribe(); } });
      video.removeEventListener("error", videoError);
      try { video.pause(); } catch (error) { /* no-op */ }
      try { video.removeAttribute("src"); video.load(); } catch (error) { /* no-op */ }
      if (root.parentNode === container) { container.removeChild(root); }
      sm.destroy();
      emit("destroy", {});
      events.clear();
    };

    buildControls();
    renderFrame(0);
    updateRangeHighlight();
    instance.setVolume(1);
    if (options.autoplay) { instance.play(); }
    return instance;
  }

  function mount(container, data, options) {
    var merged = {};
    if (options && typeof options === "object") {
      Object.keys(options).forEach(function (key) { merged[key] = options[key]; });
    }
    merged.data = data;
    return create(container, merged);
  }

  var api = {
    version: VERSION,
    format: FORMAT,
    create: create,
    mount: mount,
    createStateMachine: createStateMachine,
    normalizeData: normalizeData,
    parseRate: parseRate
  };

  if (typeof document !== "undefined") {
    var bootstrap = function () {
      if (typeof document.querySelectorAll !== "function") { return; }
      var nodes = document.querySelectorAll("[data-osc-player]");
      for (var i = 0; i < nodes.length; i += 1) {
        var host = nodes[i];
        if (host.getAttribute("data-osc-player-ready") === "true") { continue; }
        var dataElement = host.querySelector("script.osc-player-data");
        var data = null;
        if (dataElement) {
          try { data = JSON.parse(dataElement.textContent || "{}"); } catch (error) { data = null; }
        }
        if (data) {
          host.setAttribute("data-osc-player-ready", "true");
          create(host, { data: data });
        }
      }
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", bootstrap);
    } else {
      bootstrap();
    }
  }
  return api;
});
'''



def create_player(
    output: Path | str,
    *,
    project: Project | None = None,
    sequence: str = "main",
    preview: Path | str | None = None,
    root: Path | str = ".",
    fps: Fraction | str | int | float | None = None,
    duration_frames: int | None = None,
    width: int | None = None,
    height: int | None = None,
    title: str | None = None,
    markers: Any = None,
    captions: Any = None,
    styles: Any = None,
    props: Any = None,
    controls: Any = None,
    thumbnails: int | bool | None = 8,
    overwrite: bool = False,
    preview_renderer: Any = None,
) -> dict:
    """Build a self-contained player directory from a project or preview file."""
    output_path = Path(output)
    if project is not None and not isinstance(project, Project):
        raise ValueError("project must be a Project or None")
    if preview is None and project is None:
        raise ValueError("create_player requires a project or a preview video")
    if project is not None and preview is not None:
        seq = project.sequence(sequence)
    elif project is not None:
        seq = project.sequence(sequence)
    else:
        seq = None
    if seq is not None:
        resolved_fps = seq.fps if fps is None else _fraction(fps, "fps")
        if fps is not None and resolved_fps != seq.fps:
            raise ValueError("Explicit fps does not match the project sequence")
        seq_frames = seq.duration_frames
        seq_width = seq.width
        seq_height = seq.height
        seq_id = seq.id
        if duration_frames is not None and duration_frames != seq_frames:
            raise ValueError("Explicit duration_frames does not match the project sequence")
        if width is not None and width != seq_width:
            raise ValueError("Explicit width does not match the project sequence")
        if height is not None and height != seq_height:
            raise ValueError("Explicit height does not match the project sequence")
    else:
        resolved_fps = _fraction(fps, "fps") if fps is not None else None
        seq_frames = duration_frames
        seq_width = width
        seq_height = height
        seq_id = sequence
    if resolved_fps is not None and resolved_fps <= 0:
        raise ValueError("fps must be positive")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output_path}")
    if output_path.exists() and output_path.is_file():
        raise FileExistsError(f"Output is a file: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".osc-player-", dir=output_path.parent))
    try:
        preview_destination = temp_dir / "preview.mp4"
        if preview is not None:
            source = Path(preview)
            if not source.is_file():
                raise FileNotFoundError(f"Preview video not found: {source}")
            shutil.copyfile(source, preview_destination)
        else:
            render = preview_renderer
            if render is None:
                from .media import render as render
            render(
                project,
                sequence,
                preview_destination,
                root=Path(root),
                preview=True,
                overwrite=True,
            )
        if not preview_destination.is_file() or preview_destination.stat().st_size <= 0:
            raise RuntimeError("Preview rendering produced no output")
        info = _preview_info(preview_destination)
        if resolved_fps is None:
            resolved_fps = info["fps"] or Fraction(30)
        if seq_frames is None:
            seq_frames = info["frames"]
        if seq_width is None:
            seq_width = info["width"] or 16
        if seq_height is None:
            seq_height = info["height"] or 9
        if isinstance(seq_frames, bool) or not isinstance(seq_frames, int) or seq_frames <= 0:
            raise ValueError("duration_frames must be a positive integer")
        if isinstance(seq_width, bool) or not isinstance(seq_width, int) or seq_width <= 0:
            raise ValueError("width must be a positive integer")
        if isinstance(seq_height, bool) or not isinstance(seq_height, int) or seq_height <= 0:
            raise ValueError("height must be a positive integer")
        if seq is not None:
            if markers is None:
                markers = list(seq.markers)
            if captions is None:
                captions = list(seq.cues)
            if styles is None:
                styles = {style.name: style for style in seq.styles}
            if title is None:
                title = seq.id
        if title is None:
            title = Path(preview).stem if preview is not None else "OpenScissors Player"
        title_text = str(title)
        markers_data = _normalize_markers(markers, resolved_fps, seq_frames)
        captions_data = _normalize_captions(captions, resolved_fps, seq_frames)
        styles_data = _normalize_style_payload(styles)
        props_data = _normalize_props(props)
        controls_data = _normalize_controls(controls)
        # Keep props and bound controls consistent: existing props win, while
        # non-null control defaults seed missing props (mirrors the JS player).
        for control in controls_data:
            prop_name = control.get("prop")
            if not prop_name:
                continue
            if prop_name in props_data:
                control["value"] = _json_safe(props_data[prop_name], "control value")
            elif control.get("value") is not None:
                props_data[prop_name] = control["value"]
        props_data = _json_safe(props_data, "props")
        if thumbnails is True or thumbnails is None:
            thumb_count = 8
        elif thumbnails is False:
            thumb_count = 0
        elif isinstance(thumbnails, int) and not isinstance(thumbnails, bool):
            if thumbnails < 0 or thumbnails > 64:
                raise ValueError("thumbnails must be between 0 and 64")
            thumb_count = thumbnails
        else:
            raise ValueError("thumbnails must be an integer count, boolean or None")
        thumbnails_data = _generate_thumbnails(
            preview_destination,
            temp_dir / "thumbs",
            thumb_count,
            resolved_fps,
            seq_frames,
        )
        preview_digest = _sha256_file(preview_destination)
        data = {
            "format": PLAYER_FORMAT,
            "version": PLAYER_VERSION,
            "title": title_text,
            "sequence": seq_id,
            "fps": str(resolved_fps),
            "durationFrames": seq_frames,
            "duration": float(Fraction(seq_frames, 1) / resolved_fps),
            "width": seq_width,
            "height": seq_height,
            "preview": "preview.mp4",
            "previewSha256": preview_digest,
            "poster": thumbnails_data[0]["src"] if thumbnails_data else None,
            "markers": markers_data,
            "captions": captions_data,
            "styles": styles_data,
            "props": props_data,
            "controls": controls_data,
            "thumbnails": thumbnails_data,
        }
        safe_data = _json_safe(data, "player data")
        data_text = (
            json.dumps(safe_data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n"
        )
        data_element = _html_safe_json(safe_data)
        document = _html_document(title_text, data_element)
        (temp_dir / "data.json").write_text(data_text, encoding="utf8")
        (temp_dir / "player.js").write_text(PLAYER_JS, encoding="utf8")
        (temp_dir / "player.css").write_text(PLAYER_CSS, encoding="utf8")
        (temp_dir / "player.html").write_text(document, encoding="utf8")
        (temp_dir / "index.html").write_text(document, encoding="utf8")
        files = {}
        for path in sorted(temp_dir.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(temp_dir).as_posix()
            files[relative] = {
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
        manifest = {
            "format": MANIFEST_FORMAT,
            "version": PLAYER_VERSION,
            "files": files,
        }
        (temp_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n",
            encoding="utf8",
        )
        if output_path.exists():
            shutil.rmtree(output_path)
        os.replace(temp_dir, output_path)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return {
        "output": str(output_path),
        "format": PLAYER_FORMAT,
        "version": PLAYER_VERSION,
        "html": "player.html",
        "entry": str(output_path / "player.html"),
        "data": safe_data,
        "manifest": manifest,
        "files": sorted([*files.keys(), "manifest.json"]),
        "preview": {
            "path": str(output_path / "preview.mp4"),
            "bytes": (output_path / "preview.mp4").stat().st_size,
            "sha256": preview_digest,
        },
    }


def build_player(project: Project, output: Path | str, **kwargs) -> dict:
    """Convenience wrapper rendering a preview from a project sequence."""
    return create_player(output, project=project, **kwargs)


def validate_player(output: Path | str) -> dict:
    """Verify generated player files against `manifest.json` and inspect HTML."""
    root = Path(output).resolve()
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing player manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError("Unsupported player manifest format")
    files = manifest.get("files", {})
    mismatched = []
    missing = []
    for relative, expected in sorted(files.items()):
        if relative.startswith("/") or ".." in Path(relative).parts:
            raise ValueError(f"Unsafe path in player manifest: {relative}")
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Manifest path escapes player root: {relative}") from exc
        if not path.is_file():
            missing.append(relative)
            continue
        if _sha256_file(path) != expected.get("sha256") or path.stat().st_size != expected.get("bytes"):
            mismatched.append(relative)
    html_text = (root / "player.html").read_text(encoding="utf8")
    js_text = (root / "player.js").read_text(encoding="utf8")
    external_refs = re.findall(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", html_text + "\n" + js_text)
    actual_files = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
    }
    unlisted = sorted(actual_files - set(files) - {"manifest.json"})
    data_path = root / "data.json"
    data = json.loads(data_path.read_text(encoding="utf8")) if data_path.is_file() else None
    return {
        "ok": not missing and not mismatched and not unlisted and not external_refs,
        "root": str(root),
        "missing": missing,
        "mismatched": mismatched,
        "unlisted": unlisted,
        "external_references": external_refs,
        "files": len(files),
        "data": data,
    }


def add_commands(commands) -> None:
    parser = commands.add_parser("player", help="Build a self-contained HTML/JS preview player")
    sub = parser.add_subparsers(dest="player_action", required=True)
    build = sub.add_parser("build", help="Render a preview and build the player package")
    build.add_argument("output", type=Path)
    build.add_argument("--sequence", default="main")
    build.add_argument("--preview", type=Path)
    build.add_argument("--title")
    build.add_argument("--thumbnails", type=int, default=8)
    build.add_argument("--overwrite", action="store_true")
    validate = sub.add_parser("verify", help="Verify a generated player package")
    validate.add_argument("package", type=Path)


def execute(store, args) -> dict:
    action = getattr(args, "player_action", None) or getattr(args, "action", None)
    if action == "build":
        project = store.load()
        return create_player(
            args.output,
            project=project,
            sequence=args.sequence,
            preview=args.preview,
            root=store.path.parent,
            title=args.title,
            thumbnails=args.thumbnails,
            overwrite=args.overwrite,
        )
    if action == "verify":
        return validate_player(args.package)
    raise ValueError(f"Unknown player action: {action}")
