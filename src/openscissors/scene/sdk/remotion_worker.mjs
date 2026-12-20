/*
 * OpenScissors pinned Remotion worker bridge.
 *
 * Reads one JSON request from stdin and emits line-delimited JSON events on
 * stdout. This file never installs packages and requires an explicitly present
 * pinned runtime (remotion and @remotion/cli 4.0.549) inside runtime_dir.
 */
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const PROTOCOL = "openscissors-remotion-worker/1";
const EXPECTED_VERSION = "4.0.549";

// stdout carries only protocol JSON lines; third-party logs go to stderr.
const protocolStdout = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, encoding, callback) =>
  process.stderr.write(chunk, encoding, callback);

function emit(event) {
  protocolStdout(JSON.stringify(event) + "\n");
}

function executable(pathname) {
  try {
    if (!fs.statSync(pathname).isFile()) {
      return null;
    }
    fs.accessSync(pathname, fs.constants.X_OK);
    return pathname;
  } catch {
    return null;
  }
}

function findBrowser(runtimeDir, projectDir) {
  const configured = process.env.REMOTION_BROWSER_EXECUTABLE;
  if (configured) {
    const found = executable(configured);
    if (found) {
      return found;
    }
  }
  const roots = [
    path.join(runtimeDir, "node_modules", ".remotion"),
    path.join(runtimeDir, ".remotion"),
    path.join(projectDir, "node_modules", ".remotion"),
    path.join(projectDir, ".remotion"),
  ];
  const names = new Set(["chrome-headless-shell", "chrome", "chromium"]);
  for (const root of roots) {
    if (!fs.existsSync(root)) {
      continue;
    }
    const queue = [[root, 0]];
    while (queue.length > 0) {
      const [current, depth] = queue.shift();
      let entries;
      try {
        entries = fs
          .readdirSync(current, { withFileTypes: true })
          .sort((left, right) => left.name.localeCompare(right.name));
      } catch {
        continue;
      }
      for (const entry of entries) {
        const full = path.join(current, entry.name);
        if (entry.isFile() && names.has(entry.name)) {
          const found = executable(full);
          if (found) {
            return found;
          }
        } else if (entry.isDirectory() && depth < 5) {
          queue.push([full, depth + 1]);
        }
      }
    }
  }
  return null;
}

function configureBrowserLibraries(runtimeDir) {
  for (const directory of [
    path.join(runtimeDir, "browser-libs"),
    path.join(runtimeDir, "node_modules", ".remotion", "browser-libs"),
  ]) {
    if (fs.existsSync(directory)) {
      const existing = process.env.LD_LIBRARY_PATH;
      process.env.LD_LIBRARY_PATH = existing
        ? `${directory}:${existing}`
        : directory;
      return directory;
    }
  }
  return null;
}

function childEnv(request) {
  const work = request.work_dir || "/work";
  return {
    PATH: process.env.PATH || "/node/bin:/usr/bin:/bin",
    HOME: path.join(work, "home"),
    TMPDIR: path.join(work, "tmp"),
    LANG: "C.UTF-8",
    LC_ALL: "C.UTF-8",
    TZ: "UTC",
  };
}

function inside(parent, child) {
  const relative = path.relative(path.resolve(parent), path.resolve(child));
  return relative !== "" && !relative.startsWith("..") && !path.isAbsolute(relative);
}

function fail(code, message, retryable = false) {
  emit({ type: "error", code, message, retryable });
  process.exitCode = 1;
}

async function main() {
  let request;
  try {
    const raw = fs.readFileSync(0, "utf8");
    request = JSON.parse(raw.trim().split("\n")[0]);
  } catch (error) {
    emit({ type: "error", code: "invalid_request", message: `Cannot parse request: ${error.message}` });
    process.exitCode = 1;
    return;
  }
  if (!request || typeof request !== "object") {
    emit({ type: "error", code: "invalid_request", message: "Request must be an object" });
    process.exitCode = 1;
    return;
  }
  if (request.protocol !== PROTOCOL || request.expected_version !== EXPECTED_VERSION) {
    emit({
      type: "error",
      code: "protocol_mismatch",
      message: `Expected protocol ${PROTOCOL} / ${EXPECTED_VERSION}`,
    });
    process.exitCode = 1;
    return;
  }
  if (!request.project_dir || !request.runtime_dir || !request.work_dir || !request.output_dir) {
    emit({ type: "error", code: "invalid_request", message: "Missing mapped sandbox directories" });
    process.exitCode = 1;
    return;
  }
  const projectDir = path.resolve(request.project_dir);
  const runtimeDir = path.resolve(request.runtime_dir);
  const entryPath = path.resolve(projectDir, String(request.entry || "index.tsx"));
  if (!inside(projectDir, entryPath) || !fs.existsSync(entryPath)) {
    emit({ type: "error", code: "invalid_entry", message: "Entry must exist inside the project" });
    process.exitCode = 1;
    return;
  }
  emit({
    type: "ready",
    protocol: PROTOCOL,
    remotion_version: EXPECTED_VERSION,
    node_version: process.version,
    kind: request.kind,
  });

  const cliEntry = path.join(runtimeDir, "node_modules", "@remotion", "cli", "remotion-cli.js");
  if (!fs.existsSync(cliEntry)) {
    fail("runtime_missing", "Pinned @remotion/cli entry is missing from the runtime directory");
    return;
  }
  const runtimeManifest = path.join(runtimeDir, "package.json");
  const requireFromRuntime = createRequire(
    fs.existsSync(runtimeManifest) ? runtimeManifest : path.join(runtimeDir, "node_modules", "remotion", "package.json")
  );
  let bundle;
  let getCompositions;
  let selectComposition;
  let renderMedia;
  try {
    ({ bundle } = requireFromRuntime("@remotion/bundler"));
    ({ getCompositions, selectComposition, renderMedia } = requireFromRuntime("@remotion/renderer"));
  } catch (error) {
    fail("runtime_incomplete", `Pinned runtime modules are unavailable: ${error.message}`);
    return;
  }

  if (request.kind === "probe") {
    emit({
      type: "result",
      ok: true,
      versions: { remotion: EXPECTED_VERSION, node: process.version },
      cwd: process.cwd(),
      env_keys: Object.keys(process.env).sort(),
      policy: request.policy,
    });
    return;
  }

  const browserExecutable = findBrowser(runtimeDir, projectDir);
  configureBrowserLibraries(runtimeDir);
  if (!browserExecutable) {
    fail(
      "browser_missing",
      "No Chrome Headless Shell executable found under the pinned runtime directory"
    );
    return;
  }

  const inputProps = request.props && typeof request.props === "object" ? request.props : {};
  let servingProjectDir = projectDir;
  const projectRemotion = path.join(projectDir, "node_modules", "remotion");
  const projectReact = path.join(projectDir, "node_modules", "react");
  if (!(fs.existsSync(projectRemotion) && fs.existsSync(projectReact))) {
    const runtimeModules = path.join(runtimeDir, "node_modules");
    if (!fs.existsSync(runtimeModules)) {
      fail(
        "runtime_missing",
        "Pinned runtime node_modules is missing and the project has no bundled dependencies"
      );
      return;
    }
    const stageDir = path.join(request.work_dir, "project");
    try {
      fs.rmSync(stageDir, { recursive: true, force: true });
      fs.mkdirSync(stageDir, { recursive: true });
      fs.cpSync(projectDir, stageDir, {
        recursive: true,
        filter: (source) => {
          const relative = path.relative(projectDir, source);
          if (!relative) {
            return true;
          }
          const top = relative.split(path.sep)[0];
          return top !== "node_modules" && top !== ".git";
        },
      });
      for (const entry of ["node_modules", "node_modules_cache"]) {
        const target = path.join(stageDir, entry);
        if (fs.existsSync(target)) {
          fs.rmSync(target, { recursive: true, force: true });
        }
      }
      fs.symlinkSync(runtimeModules, path.join(stageDir, "node_modules"), "dir");
    } catch (error) {
      fail(
        "staging_failed",
        `Cannot stage project for the pinned runtime: ${error.message}`,
        true
      );
      return;
    }
    servingProjectDir = stageDir;
  }
  const bundleEntry = path.resolve(servingProjectDir, String(request.entry || "index.tsx"));
  const publicDir = path.join(servingProjectDir, "public");
  const bundleOptions = { entryPoint: bundleEntry, enableCaching: false };
  if (fs.existsSync(publicDir)) bundleOptions.publicDir = publicDir;

  let serveUrl;
  try {
    serveUrl = await bundle(bundleOptions);
  } catch (error) {
    fail("bundle_failed", String(error && error.message ? error.message : error), true);
    return;
  }

  if (request.kind === "discover") {
    try {
      const compositions = await getCompositions({
        serveUrl,
        inputProps,
        envVariables: {},
        browserExecutable,
        chromiumOptions: {},
        timeoutInMilliseconds: 60000,
      });
      emit({ type: "result", ok: true, compositions:
        compositions.map((composition) => ({
          id: composition.id,
          width: composition.width,
          height: composition.height,
          fps: composition.fps,
          durationInFrames: composition.durationInFrames,
          props: composition.props || {},
          version: EXPECTED_VERSION,
        })),
      });
    } catch (error) {
      fail("discover_failed", String(error && error.message ? error.message : error), true);
    }
    return;
  }

  if (request.kind === "render") {
    const outputName = String(request.output_name || "");
    if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(outputName)) {
      fail("invalid_request", "Invalid output_name");
      return;
    }
    const outputLocation = path.join(request.output_dir, outputName);
    let codec = request.codec || "prores4444";
    const extra = {
      codec,
      outputLocation,
      inputProps,
      envVariables: {},
      browserExecutable,
      chromiumOptions: {},
    };
    if (codec === "prores4444") {
      extra.codec = "prores";
      extra.proResProfile = "4444";
      extra.pixelFormat = request.pixel_format || "yuva444p10le";
      extra.imageFormat = "png";
    } else if (codec === "prores") {
      extra.proResProfile = "4444";
      extra.pixelFormat = request.pixel_format || "yuva444p10le";
      extra.imageFormat = "png";
    } else if (codec === "h264" || codec === "h265") {
      extra.codec = codec;
      extra.pixelFormat = request.pixel_format || "yuv420p";
    } else if (codec === "ffv1") {
      fail("unsupported_codec", "The upstream worker does not support ffv1; use the native renderer for lossless chunks");
      return;
    }
    if (request.muted || request.transparent) extra.muted = Boolean(request.muted);
    if (Array.isArray(request.frame_range)) {
      extra.frameRange = [request.frame_range[0], request.frame_range[1] - 1];
    }
    let lastProgress = -1;
    extra.onProgress = ({ progress, renderedFrames, encodedFrames }) => {
      const bucket = Math.floor(progress * 100);
      if (bucket !== lastProgress) {
        lastProgress = bucket;
        emit({
          type: "progress",
          phase: "render",
          progress,
          renderedFrames: renderedFrames || 0,
          encodedFrames: encodedFrames || 0,
        });
      }
    };
    try {
      const composition = await selectComposition({
        serveUrl,
        id: request.composition,
        inputProps,
        browserExecutable,
        chromiumOptions: {},
      });
      await renderMedia({ composition, serveUrl, ...extra });
      if (!fs.existsSync(outputLocation)) {
        fail("missing_output", "renderMedia completed without producing the expected output");
        return;
      }
      emit({ type: "result", ok: true, output: outputName, composition: request.composition });
    } catch (error) {
      fail("render_failed", String(error && error.message ? error.message : error), true);
    }
    return;
  }

  fail("unsupported_kind", `Unsupported request kind: ${request.kind}`);
}

main().catch((error) => {
  fail("worker_crash", String(error && error.stack ? error.stack : error));
});
