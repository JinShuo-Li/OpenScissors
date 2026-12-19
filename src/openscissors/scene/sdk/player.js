/* OpenScissors native scene player runtime (dependency-free ES2020). */
(function (root) {
  "use strict";

  function createEventEmitter() {
    const listeners = new Map();
    return {
      on(type, callback) {
        if (typeof callback !== "function") {
          throw new TypeError("Event listener must be a function");
        }
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(callback);
        return () => this.off(type, callback);
      },
      once(type, callback) {
        const wrapper = (payload) => {
          this.off(type, wrapper);
          callback(payload);
        };
        return this.on(type, wrapper);
      },
      off(type, callback) {
        const list = listeners.get(type);
        if (!list) return;
        const index = list.indexOf(callback);
        if (index >= 0) list.splice(index, 1);
        if (list.length === 0) listeners.delete(type);
      },
      emit(type, payload) {
        const message = Object.assign({ type }, payload || {});
        const list = listeners.get(type);
        if (list) {
          for (const callback of list.slice()) callback(message);
        }
        return message;
      },
      clear() {
        listeners.clear();
      },
    };
  }

  function parseFps(value) {
    if (typeof value === "number") {
      if (!Number.isFinite(value) || value <= 0) throw new RangeError("fps must be positive and finite");
      return value;
    }
    if (typeof value === "string") {
      const parts = value.split("/");
      if (parts.length === 2) {
        const numerator = Number(parts[0]);
        const denominator = Number(parts[1]);
        if (Number.isFinite(numerator) && Number.isFinite(denominator) && numerator > 0 && denominator > 0) {
          return numerator / denominator;
        }
      }
      const parsed = Number(value);
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
    throw new RangeError("fps must be a positive number or rational string");
  }

  function positiveInteger(value, name) {
    const number = Number(value);
    if (!Number.isInteger(number) || number <= 0) {
      throw new RangeError(name + " must be a positive integer");
    }
    return number;
  }

  function createPlayerCore(options) {
    const config = Object.assign({}, options || {});
    const emitter = createEventEmitter();
    const name = typeof config.name === "string" ? config.name : "player";
    let props = Object.assign({}, config.props || {});
    let width = positiveInteger(config.width || 1280, "width");
    let height = positiveInteger(config.height || 720, "height");
    let fps = parseFps(config.fps === undefined ? 30 : config.fps);
    let duration = Math.max(0, Math.floor(Number(config.duration_in_frames) || 0));
    let position = 0;
    let playing = false;
    let rate = 1;
    let loop = Boolean(config.loop);
    let lastError = null;
    let destroyed = false;
    let renderGeneration = 0;

    function ensureAlive() {
      if (destroyed) throw new Error("Player has been destroyed");
    }

    function emit(type, payload) {
      return emitter.emit(type, Object.assign({ player: name }, payload || {}));
    }

    function currentFrame() {
      if (duration <= 0) return 0;
      return Math.max(0, Math.min(duration - 1, Math.round(position)));
    }

    function clampPosition(value) {
      if (duration <= 0) return 0;
      return Math.max(0, Math.min(duration - 1, value));
    }

    function seek(frame, optionsArg) {
      ensureAlive();
      const value = Number(frame);
      if (!Number.isFinite(value)) throw new RangeError("Player frame must be finite");
      const clamp = Boolean(optionsArg && optionsArg.clamp);
      const target = clamp ? clampPosition(value) : value;
      if (target < 0 || target > Math.max(0, duration - 1)) {
        throw new RangeError("Frame " + frame + " is outside player range [0, " + Math.max(0, duration - 1) + "]");
      }
      position = target;
      const frameNumber = currentFrame();
      emit("seek", { frame: frameNumber });
      emit("frame", { frame: frameNumber });
      return frameNumber;
    }

    function step(delta) {
      ensureAlive();
      const change = delta === undefined ? 1 : delta;
      if (!Number.isInteger(change)) throw new RangeError("Step delta must be an integer");
      return seek(currentFrame() + change, { clamp: true });
    }

    function play(playOptions) {
      ensureAlive();
      if (playOptions && typeof playOptions.loop === "boolean") loop = playOptions.loop;
      if (duration <= 0) return api;
      if (!playing) {
        playing = true;
        emit("play", { frame: currentFrame(), loop });
      }
      return api;
    }

    function pause() {
      ensureAlive();
      if (playing) {
        playing = false;
        emit("pause", { frame: currentFrame() });
      }
      return api;
    }

    function toggle() {
      return playing ? pause() : play();
    }

    function stop() {
      ensureAlive();
      const wasPlaying = playing;
      playing = false;
      if (wasPlaying) emit("pause", { frame: currentFrame() });
      return seek(0);
    }

    function setRate(value) {
      ensureAlive();
      const next = Number(value);
      if (!Number.isFinite(next) || next <= 0) {
        throw new RangeError("Playback rate must be positive and finite");
      }
      rate = next;
      emit("rate", { rate });
      return api;
    }

    function setLoop(value) {
      ensureAlive();
      loop = Boolean(value);
      emit("loop", { loop });
      return api;
    }

    function advance(deltaTime) {
      ensureAlive();
      const delta = Number(deltaTime);
      if (!Number.isFinite(delta) || delta < 0) {
        throw new RangeError("deltaTime must be non-negative and finite");
      }
      if (!playing) return currentFrame();
      if (duration <= 0) return 0;
      position += delta * fps * rate;
      if (position >= duration) {
        if (loop) {
          position = position % duration;
        } else {
          position = duration - 1;
          playing = false;
          emit("frame", { frame: currentFrame() });
          emit("ended", { frame: currentFrame() });
          return currentFrame();
        }
      }
      emit("frame", { frame: currentFrame() });
      return currentFrame();
    }

    function setProps(overrides) {
      ensureAlive();
      if (overrides === null || typeof overrides !== "object" || Array.isArray(overrides)) {
        const error = new TypeError("Prop updates must be an object");
        lastError = String(error.message || error);
        emit("error", { message: lastError });
        throw error;
      }
      const candidate = Object.assign({}, props, overrides);
      try {
        if (typeof config.validateProps === "function") {
          const validated = config.validateProps(candidate);
          if (validated && typeof validated === "object") Object.assign(candidate, validated);
        }
      } catch (error) {
        lastError = String((error && error.message) || error);
        emit("error", { message: lastError });
        throw error;
      }
      props = candidate;
      position = clampPosition(position);
      emit("props", { props: Object.assign({}, props), frame: currentFrame() });
      return Object.assign({}, props);
    }

    function resize(nextWidth, nextHeight) {
      ensureAlive();
      width = positiveInteger(nextWidth, "width");
      height = positiveInteger(nextHeight, "height");
      emit("resize", { width, height });
      return api;
    }

    function render(frameOverride) {
      ensureAlive();
      const target = frameOverride === undefined ? currentFrame() : frameOverride;
      if (typeof config.frameSource !== "function") {
        const error = new Error("No frameSource configured for player rendering");
        lastError = String(error.message);
        emit("error", { message: lastError });
        return Promise.reject(error);
      }
      const generation = ++renderGeneration;
      const request = {
        frame: target,
        width,
        height,
        fps,
        props: Object.assign({}, props),
        transparent: Boolean(config.transparent),
      };
      return Promise.resolve()
        .then(() => config.frameSource(request))
        .then((result) => {
          if (generation === renderGeneration && lastError) {
            lastError = null;
          }
          return result;
        })
        .catch((error) => {
          if (generation === renderGeneration) {
            lastError = String((error && error.message) || error);
            emit("error", { message: lastError });
          }
          return null;
        });
    }

    function recover() {
      ensureAlive();
      lastError = null;
      emit("recovered", { frame: currentFrame() });
      return api;
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      playing = false;
      renderGeneration += 1;
      emitter.clear();
    }

    function getState() {
      ensureAlive();
      return {
        name,
        frame: currentFrame(),
        position,
        duration,
        fps,
        width,
        height,
        playing,
        rate,
        loop,
        props: Object.assign({}, props),
        error: lastError,
      };
    }

    const api = {
      on: (type, callback) => emitter.on(type, callback),
      once: (type, callback) => emitter.once(type, callback),
      off: (type, callback) => emitter.off(type, callback),
      getState,
      get frame() { return currentFrame(); },
      get position() { return position; },
      get duration() { return duration; },
      get fps() { return fps; },
      get width() { return width; },
      get height() { return height; },
      get playing() { return playing; },
      get rate() { return rate; },
      get loop() { return loop; },
      get props() { return Object.assign({}, props); },
      get error() { return lastError; },
      seek,
      step,
      play,
      pause,
      toggle,
      stop,
      setRate,
      setLoop,
      advance,
      setProps,
      resize,
      render,
      recover,
      destroy,
    };
    return api;
  }

  function createPlayer(options) {
    const config = Object.assign({}, options || {});
    const core = createPlayerCore(config);
    const emitter = createEventEmitter();
    const eventTypes = ["play", "pause", "seek", "frame", "ended", "props", "resize", "error", "recovered", "rate", "loop"];
    let canvas = null;
    let context = null;
    let tickHandle = null;
    let lastTick = null;
    let container = null;

    if (typeof config.onEvent === "function") {
      for (const type of eventTypes) core.on(type, config.onEvent);
    }

    function emitDom(type, payload) {
      const detail = Object.assign({ type }, payload || {});
      if (container && typeof container.dispatchEvent === "function" && typeof CustomEvent === "function") {
        container.dispatchEvent(new CustomEvent("openscissors:" + type, { detail }));
      }
      return emitter.emit(type, detail);
    }

    if (!config.headless) {
      const doc = config.document || (typeof document !== "undefined" ? document : null);
      container = config.container || (doc && config.container_id ? doc.getElementById(config.container_id) : null);
      if (doc && container) {
        canvas = doc.createElement("canvas");
        canvas.width = core.width;
        canvas.height = core.height;
        canvas.style.width = "100%";
        canvas.style.height = "auto";
        canvas.style.display = "block";
        context = canvas.getContext && canvas.getContext("2d");
        container.appendChild(canvas);
      }
    }

    for (const type of eventTypes) {
      core.on(type, (payload) => {
        if (type === "resize" && canvas) {
          canvas.width = payload.width;
          canvas.height = payload.height;
        }
        emitDom(type, payload);
      });
    }

    function paint(result) {
      if (!result || !canvas || !context) return result;
      const state = core.getState();
      try {
        if (typeof ImageData !== "undefined" && result instanceof ImageData) {
          context.putImageData(result, 0, 0);
        } else {
          const bytes = result instanceof ArrayBuffer ? new Uint8Array(result) : result;
          if (bytes && bytes.length >= state.width * state.height * 4) {
            const image = context.createImageData(state.width, state.height);
            image.data.set(bytes.subarray(0, image.data.length));
            context.putImageData(image, 0, 0);
          }
        }
      } catch (error) {
        core.recover();
        emitDom("error", { message: String((error && error.message) || error) });
      }
      return result;
    }

    function renderFrame() {
      return core.render().then(paint).catch(() => null);
    }

    function clock(timestamp) {
      if (!core.playing) {
        tickHandle = null;
        lastTick = null;
        return;
      }
      if (lastTick === null) lastTick = timestamp;
      const deltaSeconds = Math.max(0, (timestamp - lastTick) / 1000);
      lastTick = timestamp;
      core.advance(deltaSeconds);
      renderFrame();
      if (core.playing) schedule();
    }

    function schedule() {
      if (typeof requestAnimationFrame === "function") {
        if (tickHandle === null) tickHandle = requestAnimationFrame(clock);
      } else {
        if (tickHandle === null) {
          tickHandle = setTimeout(() => {
            tickHandle = null;
            clock(Date.now());
          }, 1000 / Math.max(1, core.fps));
        }
      }
    }

    if (container && config.controls && typeof container.addEventListener === "function") {
      container.tabIndex = 0;
      container.addEventListener("keydown", (event) => {
        if (event.key === " ") {
          event.preventDefault();
          core.toggle();
          if (core.playing) schedule(); else renderFrame();
        } else if (event.key === "ArrowRight") {
          core.step(1);
          renderFrame();
        } else if (event.key === "ArrowLeft") {
          core.step(-1);
          renderFrame();
        }
      });
    }

    const player = {
      core,
      canvas,
      on: (type, callback) => emitter.on(type, callback),
      once: (type, callback) => emitter.once(type, callback),
      off: (type, callback) => emitter.off(type, callback),
      getState: () => core.getState(),
      get frame() { return core.frame; },
      get duration() { return core.duration; },
      get fps() { return core.fps; },
      get width() { return core.width; },
      get height() { return core.height; },
      get playing() { return core.playing; },
      seek: (frame, seekOptions) => { const result = core.seek(frame, seekOptions); renderFrame(); return result; },
      step: (delta) => { const result = core.step(delta); renderFrame(); return result; },
      play: (playOptions) => { core.play(playOptions); renderFrame(); schedule(); return player; },
      pause: () => { core.pause(); return player; },
      toggle: () => { core.toggle(); if (core.playing) schedule(); else renderFrame(); return player; },
      stop: () => { core.stop(); renderFrame(); return player; },
      setRate: (value) => { core.setRate(value); return player; },
      setLoop: (value) => { core.setLoop(value); return player; },
      advance: (deltaTime) => { const result = core.advance(deltaTime); renderFrame(); return result; },
      setProps: (overrides) => { const result = core.setProps(overrides); renderFrame(); return result; },
      resize: (w, h) => { core.resize(w, h); renderFrame(); return player; },
      render: renderFrame,
      recover: () => { core.recover(); return renderFrame(); },
      destroy: () => {
        core.destroy();
        if (tickHandle !== null) {
          if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(tickHandle);
          else clearTimeout(tickHandle);
          tickHandle = null;
        }
        if (canvas && canvas.parentNode) canvas.parentNode.removeChild(canvas);
        emitter.clear();
      },
    };
    if (config.autoplay) {
      core.play();
      schedule();
    }
    return player;
  }

  const api = { version: "1.0.0", createEventEmitter, createPlayerCore, createPlayer };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.OpenScissorsPlayer = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
