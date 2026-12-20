/**
 * OpenScissors native scene authoring SDK (schema version 1).
 *
 * Builders emit plain JSON records matching the Python pydantic schema after
 * canonical normalization. They never execute scene content.
 */

export type JsonValue =
  | null
  | boolean
  | number
  | string
  | JsonValue[]
  | { [key: string]: JsonValue };

export type Ease =
  | "linear"
  | "hold"
  | "smooth"
  | "in"
  | "out"
  | "in-out"
  | Bezier
  | Spring;

export interface Bezier {
  kind: "bezier";
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface Spring {
  kind: "spring";
  stiffness: number;
  damping: number;
  mass: number;
  seconds: number;
  clamp: boolean;
}

export interface TrackKey {
  at: number;
  value: number;
  ease: Ease;
}

export interface NumberTrack {
  kind: "track";
  keys: TrackKey[];
  extrapolate: "clamp" | "linear";
}

export interface NoiseValue {
  kind: "noise";
  seed: number;
  amplitude: number;
  frequency: number;
  octaves: number;
  offset: number;
}

export interface RandomValue {
  kind: "random";
  seed: number;
  minimum: number;
  maximum: number;
  every: number;
}

export type NumberValue = number | NumberTrack | NoiseValue | RandomValue;

export interface ColorKey {
  at: number;
  value: string;
  ease: Ease;
}

export interface ColorTrack {
  kind: "color_track";
  keys: ColorKey[];
  extrapolate: "clamp" | "linear";
}

export type ColorValue = string | ColorTrack;

export interface GradientStop {
  offset: number;
  color: string;
}

export interface Gradient {
  kind: "linear" | "radial";
  angle: number;
  stops: GradientStop[];
  center: [number, number];
  radius: number;
}

export type PaintValue = string | ColorTrack | Gradient;

export interface Transform {
  x: NumberValue;
  y: NumberValue;
  scale: NumberValue;
  rotation: NumberValue;
  opacity: NumberValue;
  anchor_x: NumberValue;
  anchor_y: NumberValue;
}

export interface SceneMask {
  shape: "ellipse" | "rectangle";
  x: NumberValue;
  y: NumberValue;
  width: NumberValue;
  height: NumberValue;
  feather: number;
  invert: boolean;
}

export interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface BaseFields {
  id: string;
  enabled: boolean;
  from_frame: number;
  duration_in_frames: number | null;
  trim_start: number;
}

export interface VisualFields {
  transform: Transform;
  mask: SceneMask | null;
  blend: "normal" | "screen" | "multiply" | "add";
}

export interface BaseOptions {
  enabled?: boolean;
  from_frame?: number;
  duration_in_frames?: number | null;
  trim_start?: number;
}

export interface VisualOptions extends BaseOptions {
  transform?: Partial<Transform>;
  mask?: Partial<SceneMask> | null;
  blend?: "normal" | "screen" | "multiply" | "add";
}

export interface SceneLayerRecord extends BaseFields, VisualFields {
  kind: string;
  [key: string]: unknown;
}

export interface SceneAsset {
  id: string;
  kind: "image" | "video" | "audio" | "animated_image";
  path: string;
  fingerprint: string | null;
  label: string;
}

export interface PropSpec {
  type: "string" | "number" | "integer" | "boolean" | "color" | "enum" | "array" | "object";
  default: JsonValue | null;
  required: boolean;
  description: string;
  choices: JsonValue[];
  minimum: number | null;
  maximum: number | null;
  item_type: "string" | "number" | "integer" | "boolean" | null;
}

export interface DynamicMetadata {
  width: string | null;
  height: string | null;
  fps: string | null;
  duration_in_frames: string | null;
}

export interface Scene {
  schema_version: 1;
  id: string;
  title: string;
  folder: string;
  width: number;
  height: number;
  fps: string;
  duration_in_frames: number;
  background: string;
  seed: number;
  props: Record<string, PropSpec>;
  metadata: DynamicMetadata;
  assets: SceneAsset[];
  layers: SceneLayerRecord[];
}

const CSS_NAMES: Record<string, string> = {
  black: "#000000",
  white: "#FFFFFF",
  red: "#FF0000",
  green: "#008000",
  blue: "#0000FF",
  yellow: "#FFFF00",
  cyan: "#00FFFF",
  magenta: "#FF00FF",
  gray: "#808080",
  grey: "#808080",
  orange: "#FFA500",
  purple: "#800080",
  transparent: "#00000000",
};

function hex2(value: number): string {
  if (!Number.isFinite(value) || value < 0 || value > 255) {
    throw new RangeError("Color channel outside 0..255");
  }
  return Math.round(value).toString(16).padStart(2, "0").toUpperCase();
}

function hlsToRgb(h: number, l: number, s: number): [number, number, number] {
  if (s === 0) return [l, l, l];
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const p = 2 * l - q;
  const channel = (t: number): number => {
    let value = t;
    if (value < 0) value += 1;
    if (value > 1) value -= 1;
    if (value < 1 / 6) return p + (q - p) * 6 * value;
    if (value < 1 / 2) return q;
    if (value < 2 / 3) return p + (q - p) * (2 / 3 - value) * 6;
    return p;
  };
  return [channel(h + 1 / 3), channel(h), channel(h - 1 / 3)];
}

/** Normalize a color to uppercase #RRGGBB or #RRGGBBAA. */
export function normalizeColor(input: string): string {
  if (typeof input !== "string") throw new TypeError("Color must be a string");
  let text = input.trim().toLowerCase();
  if (Object.prototype.hasOwnProperty.call(CSS_NAMES, text)) text = CSS_NAMES[text];
  if (/^#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/.test(text)) {
    let digits = text.slice(1);
    if (digits.length === 3 || digits.length === 4) {
      digits = digits.split("").map((part) => part + part).join("");
    }
    if (digits.length === 6) return "#" + digits.toUpperCase();
    if (digits.endsWith("ff")) digits = digits.slice(0, 6);
    return "#" + digits.toUpperCase();
  }
  const match = /^(rgb|hsl)a?\(([^()]+)\)$/.exec(text);
  if (!match) throw new RangeError("Unsupported color syntax: " + input);
  const kind = match[1];
  const body = match[2].trim();
  let parts: string[];
  if (body.includes(",")) {
    parts = body.split(",").map((part) => part.trim());
  } else {
    const [values, separator, alpha] = body.split("/");
    parts = values.trim().split(/\s+/);
    if (separator !== undefined) parts.push(alpha.trim());
  }
  if (parts.length !== 3 && parts.length !== 4) {
    throw new RangeError("Expected three channels and optional alpha");
  }
  const component = (part: string, scale: number): number => {
    const value = part.endsWith("%") ? Number(part.slice(0, -1)) / 100 : Number(part) / scale;
    if (!Number.isFinite(value) || value < 0 || value > 1) {
      throw new RangeError("Color component outside its range");
    }
    return value;
  };
  let rgb: number[];
  if (kind === "rgb") {
    rgb = parts.slice(0, 3).map((part) => component(part, 255));
  } else {
    if (!parts[1].endsWith("%") || !parts[2].endsWith("%")) {
      throw new RangeError("HSL saturation and lightness require percentages");
    }
    const angle = (Number(parts[0]) / 360) % 1;
    rgb = hlsToRgb(angle < 0 ? angle + 1 : angle, component(parts[2], 1), component(parts[1], 1));
  }
  const alpha = parts.length === 4 ? component(parts[3], 1) : 1;
  const channels = [...rgb, alpha].map((value) => Math.floor(value * 255 + 0.5));
  const hex = channels.map((value) => hex2(value)).join("");
  return "#" + (alpha !== 1 ? hex : hex.slice(0, 6));
}

function positiveNumber(value: number, name: string): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    throw new RangeError(name + " must be positive and finite");
  }
  return value;
}

function gcd(a: number, b: number): number {
  let x = Math.abs(a);
  let y = Math.abs(b);
  while (y) [x, y] = [y, x % y];
  return x || 1;
}

/** Normalize a rational to the Fraction string form used by the Python SDK. */
export function rational(value: number | string): string {
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new RangeError("Rational must be finite");
    const text = String(value);
    if (!text.includes(".") && !text.includes("e") && !text.includes("E")) return text;
    value = text;
  }
  const text = String(value).trim();
  if (/^[+-]?\d+$/.test(text)) return String(Number(text));
  if (/^[+-]?\d+\/[+-]?\d+$/.test(text)) {
    const [a, b] = text.split("/").map(Number);
    if (b === 0) throw new RangeError("Rational denominator cannot be zero");
    const sign = b < 0 ? -1 : 1;
    const num = sign * a;
    const den = sign * b;
    const factor = gcd(num, den);
    const reducedNum = num / factor;
    const reducedDen = den / factor;
    return reducedDen === 1 ? String(reducedNum) : reducedNum + "/" + reducedDen;
  }
  const decimal = /^([+-]?)(\d*)\.(\d+)$/.exec(text);
  if (decimal) {
    const sign = decimal[1] === "-" ? -1 : 1;
    const whole = decimal[2] || "0";
    const fraction = decimal[3];
    const denominator = 10 ** fraction.length;
    const numerator = sign * (Number(whole + fraction));
    const factor = gcd(numerator, denominator);
    const reducedNum = numerator / factor;
    const reducedDen = denominator / factor;
    return reducedDen === 1 ? String(reducedNum) : reducedNum + "/" + reducedDen;
  }
  throw new RangeError("Invalid rational: " + value);
}

function base(id: string, options: BaseOptions = {}): BaseFields {
  return {
    id,
    enabled: options.enabled !== undefined ? Boolean(options.enabled) : true,
    from_frame: options.from_frame !== undefined ? options.from_frame : 0,
    duration_in_frames:
      options.duration_in_frames !== undefined ? options.duration_in_frames : null,
    trim_start: options.trim_start !== undefined ? options.trim_start : 0,
  };
}

function normalizeNumberValue(value: NumberValue | number): NumberValue {
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new RangeError("Numeric value must be finite");
    return value;
  }
  return value;
}

export function transform(options: Partial<Transform> = {}): Transform {
  return {
    x: normalizeNumberValue(options.x !== undefined ? options.x : 0.5),
    y: normalizeNumberValue(options.y !== undefined ? options.y : 0.5),
    scale: normalizeNumberValue(options.scale !== undefined ? options.scale : 1),
    rotation: normalizeNumberValue(options.rotation !== undefined ? options.rotation : 0),
    opacity: normalizeNumberValue(options.opacity !== undefined ? options.opacity : 1),
    anchor_x: normalizeNumberValue(options.anchor_x !== undefined ? options.anchor_x : 0.5),
    anchor_y: normalizeNumberValue(options.anchor_y !== undefined ? options.anchor_y : 0.5),
  };
}

export function mask(options: Partial<SceneMask> = {}): SceneMask {
  return {
    shape: options.shape !== undefined ? options.shape : "ellipse",
    x: normalizeNumberValue(options.x !== undefined ? options.x : 0.5),
    y: normalizeNumberValue(options.y !== undefined ? options.y : 0.5),
    width: normalizeNumberValue(options.width !== undefined ? options.width : 0.25),
    height: normalizeNumberValue(options.height !== undefined ? options.height : 0.25),
    feather: options.feather !== undefined ? options.feather : 0,
    invert: options.invert !== undefined ? Boolean(options.invert) : false,
  };
}

function visual(options: VisualOptions = {}): VisualFields {
  return {
    transform: transform(options.transform || {}),
    mask: options.mask ? mask(options.mask) : null,
    blend: options.blend !== undefined ? options.blend : "normal",
  };
}

export function box(x = 0, y = 0, width = 1, height = 1): Box {
  return { x, y, width, height };
}

export function bezier(x1: number, y1: number, x2: number, y2: number): Bezier {
  return { kind: "bezier", x1, y1, x2, y2 };
}

export function spring(options: Partial<Spring> = {}): Spring {
  return {
    kind: "spring",
    stiffness: options.stiffness !== undefined ? options.stiffness : 150,
    damping: options.damping !== undefined ? options.damping : 18,
    mass: options.mass !== undefined ? options.mass : 1,
    seconds: options.seconds !== undefined ? options.seconds : 1,
    clamp: options.clamp !== undefined ? Boolean(options.clamp) : false,
  };
}

export function track(
  keys: Array<[number, number, Ease?] | TrackKey>,
  extrapolate: "clamp" | "linear" = "clamp",
): NumberTrack {
  return {
    kind: "track",
    keys: keys.map((key) =>
      Array.isArray(key)
        ? { at: key[0], value: key[1], ease: key[2] !== undefined ? key[2] : "linear" }
        : { at: key.at, value: key.value, ease: key.ease !== undefined ? key.ease : "linear" },
    ),
    extrapolate,
  };
}

export function colorTrack(
  keys: Array<[number, string, Ease?] | ColorKey>,
  extrapolate: "clamp" | "linear" = "clamp",
): ColorTrack {
  return {
    kind: "color_track",
    keys: keys.map((key) =>
      Array.isArray(key)
        ? { at: key[0], value: normalizeColor(key[1]), ease: key[2] !== undefined ? key[2] : "linear" }
        : { at: key.at, value: normalizeColor(key.value), ease: key.ease !== undefined ? key.ease : "linear" },
    ),
    extrapolate,
  };
}

export function noise(options: Partial<NoiseValue> = {}): NoiseValue {
  return {
    kind: "noise",
    seed: options.seed !== undefined ? options.seed : 0,
    amplitude: options.amplitude !== undefined ? options.amplitude : 1,
    frequency: options.frequency !== undefined ? options.frequency : 1,
    octaves: options.octaves !== undefined ? options.octaves : 1,
    offset: options.offset !== undefined ? options.offset : 0,
  };
}

export function randomValue(options: Partial<RandomValue> = {}): RandomValue {
  return {
    kind: "random",
    seed: options.seed !== undefined ? options.seed : 0,
    minimum: options.minimum !== undefined ? options.minimum : 0,
    maximum: options.maximum !== undefined ? options.maximum : 1,
    every: options.every !== undefined ? options.every : 1,
  };
}

function paint(value: PaintValue): PaintValue {
  if (typeof value === "string") return normalizeColor(value);
  if (value.kind === "color_track") {
    return colorTrack(value.keys, value.extrapolate);
  }
  return gradient(value.kind, value.stops.map((stop) => [stop.offset, normalizeColor(stop.color)] as [number, string]), {
    angle: value.angle,
    center: value.center,
    radius: value.radius,
  });
}

function colorValue(value: ColorValue): ColorValue {
  return typeof value === "string" ? normalizeColor(value) : colorTrack(value.keys, value.extrapolate);
}

export function linearGradient(
  stops: Array<[number, string] | GradientStop>,
  options: { angle?: number; center?: [number, number]; radius?: number } = {},
): Gradient {
  return gradient("linear", stops, options);
}

export function radialGradient(
  stops: Array<[number, string] | GradientStop>,
  options: { angle?: number; center?: [number, number]; radius?: number } = {},
): Gradient {
  return gradient("radial", stops, options);
}

function gradient(
  kind: "linear" | "radial",
  stops: Array<[number, string] | GradientStop>,
  options: { angle?: number; center?: [number, number]; radius?: number } = {},
): Gradient {
  return {
    kind,
    angle: options.angle !== undefined ? options.angle : 0,
    stops: stops.map((stop) =>
      Array.isArray(stop)
        ? { offset: stop[0], color: normalizeColor(stop[1]) }
        : { offset: stop.offset, color: normalizeColor(stop.color) },
    ),
    center: options.center !== undefined ? [options.center[0], options.center[1]] : [0.5, 0.5],
    radius: options.radius !== undefined ? options.radius : 0.5,
  };
}

export function prop(
  type: PropSpec["type"] = "string",
  options: Partial<Omit<PropSpec, "type">> = {},
): PropSpec {
  return {
    type,
    default: options.default !== undefined ? options.default : null,
    required: options.required !== undefined ? Boolean(options.required) : false,
    description: options.description !== undefined ? options.description : "",
    choices: options.choices !== undefined ? [...options.choices] : [],
    minimum: options.minimum !== undefined ? options.minimum : null,
    maximum: options.maximum !== undefined ? options.maximum : null,
    item_type: options.item_type !== undefined ? options.item_type : null,
  };
}

export function asset(
  id: string,
  path: string,
  options: { kind?: SceneAsset["kind"]; fingerprint?: string | null; label?: string } = {},
): SceneAsset {
  return {
    id,
    kind: options.kind !== undefined ? options.kind : "image",
    path,
    fingerprint: options.fingerprint !== undefined ? options.fingerprint : null,
    label: options.label !== undefined ? options.label : "",
  };
}

export function metadata(
  options: Partial<DynamicMetadata> = {},
): DynamicMetadata {
  return {
    width: options.width !== undefined ? options.width : null,
    height: options.height !== undefined ? options.height : null,
    fps: options.fps !== undefined ? options.fps : null,
    duration_in_frames: options.duration_in_frames !== undefined ? options.duration_in_frames : null,
  };
}

export function solid(
  id: string,
  options: VisualOptions & { color?: ColorValue } = {},
): SceneLayerRecord {
  return { ...base(id, options), ...visual(options), kind: "solid", color: colorValue(options.color ?? "#000000") };
}

export function rect(
  id: string,
  options: VisualOptions & {
    box?: Box;
    radius?: number;
    fill?: PaintValue | null;
    stroke?: ColorValue | null;
    stroke_width?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "rect",
    box: options.box ?? box(0.1, 0.1, 0.8, 0.8),
    radius: options.radius !== undefined ? options.radius : 0,
    fill: options.fill !== undefined ? (options.fill === null ? null : paint(options.fill)) : "#FFFFFF",
    stroke: options.stroke !== undefined ? (options.stroke === null ? null : colorValue(options.stroke)) : null,
    stroke_width: options.stroke_width !== undefined ? options.stroke_width : 0,
  };
}

export function ellipse(
  id: string,
  options: VisualOptions & {
    box?: Box;
    fill?: PaintValue | null;
    stroke?: ColorValue | null;
    stroke_width?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "ellipse",
    box: options.box ?? box(0.1, 0.1, 0.8, 0.8),
    fill: options.fill !== undefined ? (options.fill === null ? null : paint(options.fill)) : "#FFFFFF",
    stroke: options.stroke !== undefined ? (options.stroke === null ? null : colorValue(options.stroke)) : null,
    stroke_width: options.stroke_width !== undefined ? options.stroke_width : 0,
  };
}

export function path(
  id: string,
  d: string,
  options: VisualOptions & {
    box?: Box;
    view_box?: [number, number, number, number];
    preserve_aspect?: boolean;
    fill?: PaintValue | null;
    stroke?: ColorValue | null;
    stroke_width?: number;
    trim_start?: NumberValue;
    trim_end?: NumberValue;
    linecap?: "butt" | "round" | "square";
    linejoin?: "miter" | "round" | "bevel";
  } = {},
): SceneLayerRecord {
  const pathBase = base(id, options);
  return {
    ...pathBase,
    ...visual(options),
    kind: "path",
    d,
    box: options.box ?? box(0, 0, 1, 1),
    view_box: options.view_box ? [...options.view_box] : [0, 0, 100, 100],
    preserve_aspect: options.preserve_aspect !== undefined ? Boolean(options.preserve_aspect) : true,
    fill: options.fill !== undefined ? (options.fill === null ? null : paint(options.fill)) : null,
    stroke: options.stroke !== undefined ? (options.stroke === null ? null : colorValue(options.stroke)) : "#FFFFFF",
    stroke_width: options.stroke_width !== undefined ? options.stroke_width : 0.01,
    trim_start: normalizeNumberValue(options.trim_start !== undefined ? options.trim_start : 0),
    trim_end: normalizeNumberValue(options.trim_end !== undefined ? options.trim_end : 1),
    linecap: options.linecap !== undefined ? options.linecap : "butt",
    linejoin: options.linejoin !== undefined ? options.linejoin : "round",
  };
}

export function svg(
  id: string,
  markup: string,
  options: VisualOptions & { box?: Box } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "svg",
    markup,
    box: options.box ?? box(0, 0, 1, 1),
  };
}

export interface CardText {
  text: string;
  font_file: string | null;
  size: number;
  color: string;
  weight: "regular" | "bold";
  align: "left" | "center" | "right";
  leading: number;
}

export function cardText(
  text = "",
  options: Partial<Omit<CardText, "text">> = {},
): CardText {
  return {
    text,
    font_file: options.font_file !== undefined ? options.font_file : null,
    size: options.size !== undefined ? options.size : 0.08,
    color: normalizeColor(options.color ?? "#FFFFFF"),
    weight: options.weight !== undefined ? options.weight : "regular",
    align: options.align !== undefined ? options.align : "left",
    leading: options.leading !== undefined ? options.leading : 1.2,
  };
}

export interface CardStyle {
  box: [number, number, number, number];
  radius: number;
  fill: string;
  gradient: [string, string] | null;
  border: string;
  border_width: number;
  padding: number;
  lines: CardText[];
}

export function cardStyle(options: Partial<CardStyle> = {}): CardStyle {
  return {
    box: options.box ? [...options.box] as [number, number, number, number] : [0.05, 0.05, 0.9, 0.9],
    radius: options.radius !== undefined ? options.radius : 0.03,
    fill: normalizeColor(options.fill ?? "#000000CC"),
    gradient: options.gradient ? [normalizeColor(options.gradient[0]), normalizeColor(options.gradient[1])] : null,
    border: normalizeColor(options.border ?? "#00000000"),
    border_width: options.border_width !== undefined ? options.border_width : 0,
    padding: options.padding !== undefined ? options.padding : 0.06,
    lines: options.lines ? options.lines.map((line) => cardText(line.text, line)) : [],
  };
}

export function card(
  id: string,
  style: CardStyle = cardStyle(),
  options: VisualOptions = {},
): SceneLayerRecord {
  return { ...base(id, options), ...visual(options), kind: "card", card: style };
}

export function text(
  id: string,
  content = "",
  options: VisualOptions & {
    box?: Box;
    font_family?: string;
    font_file?: string | null;
    font_index?: number;
    size?: number;
    weight?: number;
    italic?: boolean;
    line_height?: number;
    letter_spacing?: number;
    color?: ColorValue;
    align?: "left" | "center" | "right";
    valign?: "top" | "middle" | "bottom";
    wrap?: boolean;
    fit?: "none" | "shrink";
    outline?: number;
    outline_color?: string;
    shadow?: number;
    shadow_color?: string;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "text",
    text: content,
    box: options.box ?? box(0.05, 0.05, 0.9, 0.9),
    font_family: options.font_family !== undefined ? options.font_family : "Arial",
    font_file: options.font_file !== undefined ? options.font_file : null,
    font_index: options.font_index !== undefined ? options.font_index : 0,
    size: options.size !== undefined ? options.size : 0.08,
    weight: options.weight !== undefined ? options.weight : 400,
    italic: options.italic !== undefined ? Boolean(options.italic) : false,
    line_height: options.line_height !== undefined ? options.line_height : 1.2,
    letter_spacing: options.letter_spacing !== undefined ? options.letter_spacing : 0,
    color: colorValue(options.color ?? "#FFFFFF"),
    align: options.align !== undefined ? options.align : "left",
    valign: options.valign !== undefined ? options.valign : "top",
    wrap: options.wrap !== undefined ? Boolean(options.wrap) : true,
    fit: options.fit !== undefined ? options.fit : "none",
    outline: options.outline !== undefined ? options.outline : 0,
    outline_color: normalizeColor(options.outline_color ?? "#000000"),
    shadow: options.shadow !== undefined ? options.shadow : 0,
    shadow_color: normalizeColor(options.shadow_color ?? "#00000080"),
  };
}

export interface CaptionStyle {
  text: string;
  start_frame: number;
  end_frame: number;
  font: string;
  font_file: string | null;
  font_index: number;
  size: number;
  color: string;
  weight: number;
  italic: boolean;
  underline: boolean;
  strikeout: boolean;
  spacing: number;
  scale_x: number;
  scale_y: number;
  angle: number;
  outline: number;
  outline_color: string;
  shadow: number;
  shadow_color: string;
  box: boolean;
  alignment: number;
  position: [number, number] | null;
  margin: number;
  fade_ms: [number, number];
}

export function caption(
  content: string,
  start_frame: number,
  end_frame: number,
  options: Partial<Omit<CaptionStyle, "text" | "start_frame" | "end_frame">> = {},
): CaptionStyle {
  return {
    text: content,
    start_frame,
    end_frame,
    font: options.font !== undefined ? options.font : "Arial",
    font_file: options.font_file !== undefined ? options.font_file : null,
    font_index: options.font_index !== undefined ? options.font_index : 0,
    size: options.size !== undefined ? options.size : 0.055,
    color: normalizeColor(options.color ?? "#FFFFFF"),
    weight: options.weight !== undefined ? options.weight : 700,
    italic: options.italic !== undefined ? Boolean(options.italic) : false,
    underline: options.underline !== undefined ? Boolean(options.underline) : false,
    strikeout: options.strikeout !== undefined ? Boolean(options.strikeout) : false,
    spacing: options.spacing !== undefined ? options.spacing : 0,
    scale_x: options.scale_x !== undefined ? options.scale_x : 100,
    scale_y: options.scale_y !== undefined ? options.scale_y : 100,
    angle: options.angle !== undefined ? options.angle : 0,
    outline: options.outline !== undefined ? options.outline : 0.002,
    outline_color: normalizeColor(options.outline_color ?? "#000000"),
    shadow: options.shadow !== undefined ? options.shadow : 0,
    shadow_color: normalizeColor(options.shadow_color ?? "#00000080"),
    box: options.box !== undefined ? Boolean(options.box) : false,
    alignment: options.alignment !== undefined ? options.alignment : 2,
    position: options.position ? [options.position[0], options.position[1]] : null,
    margin: options.margin !== undefined ? options.margin : 0.05,
    fade_ms: options.fade_ms ? [options.fade_ms[0], options.fade_ms[1]] : [0, 0],
  };
}

export function captions(
  id: string,
  cues: CaptionStyle[],
  options: BaseOptions = {},
): SceneLayerRecord {
  return { ...base(id, options), kind: "captions", cues: [...cues] };
}

export function image(
  id: string,
  assetId: string,
  options: VisualOptions & {
    fit?: "contain" | "cover" | "stretch";
    box?: Box;
    interpolation?: "nearest" | "bilinear" | "lanczos";
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "image",
    asset: assetId,
    fit: options.fit !== undefined ? options.fit : "contain",
    box: options.box ?? box(0, 0, 1, 1),
    interpolation: options.interpolation !== undefined ? options.interpolation : "bilinear",
  };
}

export function animatedImage(
  id: string,
  assetId: string,
  options: VisualOptions & {
    fit?: "contain" | "cover" | "stretch";
    box?: Box;
    loop?: boolean;
    playback_rate?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "animated_image",
    asset: assetId,
    fit: options.fit !== undefined ? options.fit : "contain",
    box: options.box ?? box(0, 0, 1, 1),
    loop: options.loop !== undefined ? Boolean(options.loop) : true,
    playback_rate: options.playback_rate !== undefined ? options.playback_rate : 1,
  };
}

export function video(
  id: string,
  assetId: string,
  options: VisualOptions & {
    fit?: "contain" | "cover" | "stretch";
    box?: Box;
    source_start?: number | string;
    play_audio?: boolean;
    volume?: number;
    loop?: boolean;
    sampling?: "nearest" | "blend" | "flow";
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "video",
    asset: assetId,
    fit: options.fit !== undefined ? options.fit : "contain",
    box: options.box ?? box(0, 0, 1, 1),
    source_start: rational(options.source_start !== undefined ? options.source_start : 0),
    play_audio: options.play_audio !== undefined ? Boolean(options.play_audio) : true,
    volume: options.volume !== undefined ? options.volume : 1,
    loop: options.loop !== undefined ? Boolean(options.loop) : false,
    sampling: options.sampling !== undefined ? options.sampling : "nearest",
  };
}

export function audio(
  id: string,
  assetId: string,
  options: BaseOptions & {
    source_start?: number | string;
    volume?: number;
    fade_in_frames?: number;
    fade_out_frames?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    kind: "audio",
    asset: assetId,
    source_start: rational(options.source_start !== undefined ? options.source_start : 0),
    volume: options.volume !== undefined ? options.volume : 1,
    fade_in_frames: options.fade_in_frames !== undefined ? options.fade_in_frames : 0,
    fade_out_frames: options.fade_out_frames !== undefined ? options.fade_out_frames : 0,
  };
}

export interface ChartPoint {
  label: string;
  value: number;
  color: string | null;
}

export function chartPoint(label: string, value: number, color: string | null = null): ChartPoint {
  return { label, value, color: color !== null ? normalizeColor(color) : null };
}

export function chart(
  id: string,
  options: VisualOptions & {
    chart?: "bar" | "line" | "pie" | "area";
    data?: ChartPoint[];
    data_from_prop?: string | null;
    box?: Box;
    title?: string;
    colors?: string[];
    background?: string;
    axis?: boolean;
    grid?: boolean;
    show_values?: boolean;
    font_family?: string;
    font_file?: string | null;
    font_size?: number;
    text_color?: string;
    progress?: NumberValue;
    max_value?: number | null;
    padding?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "chart",
    chart: options.chart !== undefined ? options.chart : "bar",
    data: options.data ? options.data.map((point) => chartPoint(point.label, point.value, point.color)) : [],
    data_from_prop: options.data_from_prop !== undefined ? options.data_from_prop : null,
    box: options.box ?? box(0.1, 0.1, 0.8, 0.8),
    title: options.title !== undefined ? options.title : "",
    colors: options.colors
      ? options.colors.map((color) => normalizeColor(color))
      : ["#F3CB71", "#A9F2D4", "#F28F8F", "#8FB8F2", "#D6A7F2"],
    background: normalizeColor(options.background ?? "#00000000"),
    axis: options.axis !== undefined ? Boolean(options.axis) : true,
    grid: options.grid !== undefined ? Boolean(options.grid) : true,
    show_values: options.show_values !== undefined ? Boolean(options.show_values) : false,
    font_family: options.font_family !== undefined ? options.font_family : "Arial",
    font_file: options.font_file !== undefined ? options.font_file : null,
    font_size: options.font_size !== undefined ? options.font_size : 0.03,
    text_color: normalizeColor(options.text_color ?? "#FFFFFF"),
    progress: normalizeNumberValue(options.progress !== undefined ? options.progress : 1),
    max_value: options.max_value !== undefined ? options.max_value : null,
    padding: options.padding !== undefined ? options.padding : 0.08,
  };
}

export function waveform(
  id: string,
  assetId: string,
  options: VisualOptions & {
    box?: Box;
    color?: ColorValue;
    background?: string;
    bars?: number;
    mode?: "window" | "full";
    window_seconds?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "waveform",
    asset: assetId,
    box: options.box ?? box(0.1, 0.1, 0.8, 0.8),
    color: colorValue(options.color ?? "#A9F2D4"),
    background: normalizeColor(options.background ?? "#00000000"),
    bars: options.bars !== undefined ? options.bars : 64,
    mode: options.mode !== undefined ? options.mode : "window",
    window_seconds: options.window_seconds !== undefined ? options.window_seconds : 1,
  };
}

export function spectrum(
  id: string,
  assetId: string,
  options: VisualOptions & {
    box?: Box;
    color?: ColorValue;
    background?: string;
    bands?: number;
    window_seconds?: number;
    scale?: "log" | "linear";
    min_db?: number;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "spectrum",
    asset: assetId,
    box: options.box ?? box(0.1, 0.1, 0.8, 0.8),
    color: colorValue(options.color ?? "#F3CB71"),
    background: normalizeColor(options.background ?? "#00000000"),
    bands: options.bands !== undefined ? options.bands : 32,
    window_seconds: options.window_seconds !== undefined ? options.window_seconds : 0.05,
    scale: options.scale !== undefined ? options.scale : "log",
    min_db: options.min_db !== undefined ? options.min_db : -72,
  };
}

export interface ParticleState {
  x: number;
  y: number;
  vx: number;
  vy: number;
}

export interface SimulationCheckpoint {
  frame: number;
  state: ParticleState[];
  config_digest: string;
}

export function particleState(x: number, y: number, vx: number, vy: number): ParticleState {
  return { x, y, vx, vy };
}

export function simulationCheckpoint(
  frame: number,
  state: ParticleState[],
  config_digest: string,
): SimulationCheckpoint {
  return { frame, state: state.map((item) => ({ x: item.x, y: item.y, vx: item.vx, vy: item.vy })), config_digest };
}

export function simulation(
  id: string,
  options: VisualOptions & {
    seed?: number;
    count?: number;
    gravity?: number;
    restitution?: number;
    radius?: number;
    color?: ColorValue;
    colors?: string[];
    preroll?: number | null;
    checkpoint?: SimulationCheckpoint | null;
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "simulation",
    seed: options.seed !== undefined ? options.seed : 0,
    count: options.count !== undefined ? options.count : 16,
    gravity: options.gravity !== undefined ? options.gravity : 2,
    restitution: options.restitution !== undefined ? options.restitution : 0.75,
    radius: options.radius !== undefined ? options.radius : 0.012,
    color: colorValue(options.color ?? "#FFFFFF"),
    colors: options.colors ? options.colors.map((color) => normalizeColor(color)) : [],
    preroll: options.preroll !== undefined ? options.preroll : null,
    checkpoint: options.checkpoint !== undefined ? options.checkpoint : null,
  };
}

export function group(id: string, children: SceneLayerRecord[], options: BaseOptions = {}): SceneLayerRecord {
  return { ...base(id, options), kind: "group", children: [...children] };
}

export function sequence(id: string, children: SceneLayerRecord[], options: BaseOptions = {}): SceneLayerRecord {
  return { ...base(id, options), kind: "sequence", children: [...children] };
}

export function loop(
  id: string,
  children: SceneLayerRecord[],
  options: BaseOptions & { loop_duration_in_frames: number; times?: number | null },
): SceneLayerRecord {
  return {
    ...base(id, options),
    kind: "loop",
    children: [...children],
    loop_duration_in_frames: options.loop_duration_in_frames,
    times: options.times !== undefined ? options.times : null,
  };
}

export function freeze(
  id: string,
  children: SceneLayerRecord[],
  options: BaseOptions & { frame: number },
): SceneLayerRecord {
  return { ...base(id, options), kind: "freeze", children: [...children], frame: options.frame };
}

export function timeRemap(
  id: string,
  children: SceneLayerRecord[],
  options: BaseOptions & { mapping: NumberTrack },
): SceneLayerRecord {
  return { ...base(id, options), kind: "time_remap", children: [...children], mapping: options.mapping };
}

export function seriesEntry(layer: SceneLayerRecord, duration_in_frames: number): { layer: SceneLayerRecord; duration_in_frames: number } {
  return { layer, duration_in_frames };
}

export function transition(
  options: {
    kind?: "dissolve" | "wipe" | "slide" | "push" | "dip" | "luma";
    duration_in_frames: number;
    direction?: "left" | "right" | "up" | "down";
    ease?: Ease;
    color?: string;
  },
): { kind: string; duration_in_frames: number; direction: string; ease: Ease; color: string } {
  return {
    kind: options.kind !== undefined ? options.kind : "dissolve",
    duration_in_frames: options.duration_in_frames,
    direction: options.direction !== undefined ? options.direction : "left",
    ease: options.ease !== undefined ? options.ease : "linear",
    color: normalizeColor(options.color ?? "#000000"),
  };
}

export function transitionSeriesEntry(
  layer: SceneLayerRecord,
  duration_in_frames: number,
  transitionValue: ReturnType<typeof transition> | null = null,
): { layer: SceneLayerRecord; duration_in_frames: number; transition: ReturnType<typeof transition> | null } {
  return { layer, duration_in_frames, transition: transitionValue };
}

export function series(
  id: string,
  items: Array<{ layer: SceneLayerRecord; duration_in_frames: number }>,
  options: BaseOptions = {},
): SceneLayerRecord {
  return { ...base(id, options), kind: "series", items: [...items] };
}

export function transitionSeries(
  id: string,
  items: Array<{ layer: SceneLayerRecord; duration_in_frames: number; transition: ReturnType<typeof transition> | null }>,
  options: BaseOptions = {},
): SceneLayerRecord {
  return { ...base(id, options), kind: "transition_series", items: [...items] };
}

export function nestedScene(
  id: string,
  scene: Scene,
  options: VisualOptions & {
    props?: Record<string, JsonValue>;
    box?: Box;
    fit?: "contain" | "cover" | "stretch";
  } = {},
): SceneLayerRecord {
  return {
    ...base(id, options),
    ...visual(options),
    kind: "scene",
    scene,
    props: options.props ? { ...options.props } : {},
    box: options.box ?? box(0, 0, 1, 1),
    fit: options.fit !== undefined ? options.fit : "contain",
  };
}

export function scene(
  id: string,
  options: {
    title?: string;
    folder?: string;
    width?: number;
    height?: number;
    fps?: number | string;
    duration_in_frames?: number;
    background?: string;
    seed?: number;
    props?: Record<string, PropSpec>;
    metadata?: Partial<DynamicMetadata>;
    assets?: SceneAsset[];
    layers?: SceneLayerRecord[];
  } = {},
): Scene {
  return {
    schema_version: 1,
    id,
    title: options.title !== undefined ? options.title : "",
    folder: options.folder !== undefined ? options.folder : "",
    width: options.width !== undefined ? options.width : 1280,
    height: options.height !== undefined ? options.height : 720,
    fps: rational(options.fps !== undefined ? options.fps : 30),
    duration_in_frames: options.duration_in_frames !== undefined ? options.duration_in_frames : 90,
    background: normalizeColor(options.background ?? "#000000"),
    seed: options.seed !== undefined ? options.seed : 0,
    props: options.props ? { ...options.props } : {},
    metadata: metadata(options.metadata || {}),
    assets: options.assets ? [...options.assets] : [],
    layers: options.layers ? [...options.layers] : [],
  };
}

/** Stable key-sorted compact JSON matching canonical_scene_json in Python. */
export function canonicalJson(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) {
    return "[" + value.map((item) => canonicalJson(item)).join(",") + "]";
  }
  if (typeof value === "object") {
    const object = value as Record<string, unknown>;
    const keys = Object.keys(object).filter((key) => object[key] !== undefined).sort();
    return "{" + keys.map((key) => JSON.stringify(key) + ":" + canonicalJson(object[key])).join(",") + "}";
  }
  return JSON.stringify(value);
}
