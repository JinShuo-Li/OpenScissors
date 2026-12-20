/** Authoring workflow fixtures mirrored by the Python parity test. */

import {
  asset,
  bezier,
  box,
  colorTrack,
  group,
  image,
  mask,
  nestedScene,
  path,
  prop,
  rect,
  scene,
  sequence,
  solid,
  spring,
  text,
  track,
  transform,
  type Scene,
} from "./scene.ts";

export function titleWorkflowScene(): Scene {
  return scene("title_workflow", {
    title: "Waterline title",
    width: 640,
    height: 360,
    fps: 30,
    duration_in_frames: 36,
    background: "#0B1220",
    seed: 7,
    props: {
      title: prop("string", { default: "OpenScissors Waterline" }),
      subtitle: prop("string", { default: "Revision exercise" }),
      accent: prop("color", { default: "#F3CB71" }),
    },
    assets: [asset("badge", "media/badge.png", { label: "Badge" })],
    layers: [
      solid("title_bg", { color: "#0B1220" }),
      rect("title_panel", {
        box: box(0.08, 0.14, 0.84, 0.72),
        radius: 0.06,
        fill: "#111827CC",
        mask: mask({
          shape: "rectangle",
          x: 0.5,
          y: 0.5,
          width: 0.84,
          height: 0.72,
          feather: 0.04,
          invert: false,
        }),
        transform: transform({
          opacity: track([
            [0, 0, bezier(0.2, 0.0, 0.2, 1.0)],
            [8, 1, "linear"],
          ]),
        }),
      }),
      path("title_rule", "M 0 50 L 100 50", {
        box: box(0.24, 0.58, 0.52, 0.02),
        fill: null,
        stroke: "#F3CB71",
        stroke_width: 0.02,
        trim_end: track([
          [0, 0, "in-out"],
          [10, 1, "linear"],
        ]),
        linecap: "round",
      }),
      text("title_text", "{title}", {
        box: box(0.1, 0.26, 0.8, 0.16),
        font_family: "DejaVu Sans",
        size: 0.1,
        weight: 700,
        color: "#FFFFFF",
        align: "center",
        valign: "middle",
        transform: transform({
          x: 0.5,
          y: track([
            [
              0,
              0.42,
              spring({ stiffness: 150, damping: 14, mass: 1, seconds: 1.0, clamp: false }),
            ],
            [10, 0.34, "linear"],
          ]),
          scale: track([
            [0, 0.9, "out"],
            [10, 1.0, "linear"],
          ]),
          rotation: track([
            [0, -2, "linear"],
            [18, 0, "linear"],
          ]),
          opacity: track([
            [0, 0, "linear"],
            [6, 1, "smooth"],
          ]),
          anchor_x: 0.5,
          anchor_y: 0.34,
        }),
      }),
      text("title_subtitle", "{subtitle}", {
        box: box(0.1, 0.63, 0.8, 0.08),
        font_family: "DejaVu Sans",
        size: 0.045,
        weight: 400,
        color: colorTrack([
          [0, "#94A3B8", "smooth"],
          [18, "#CBD5E1", "linear"],
        ]),
        align: "center",
        valign: "top",
      }),
      image("title_badge", "badge", {
        box: box(0.44, 0.06, 0.12, 0.12),
        fit: "contain",
        from_frame: 4,
        duration_in_frames: 28,
        trim_start: 2,
        transform: transform({ opacity: 0.9 }),
      }),
    ],
  });
}

export function chapterCardScene(): Scene {
  return scene("chapter_card", {
    title: "Chapter card",
    width: 640,
    height: 360,
    fps: 24,
    duration_in_frames: 48,
    background: "#0F172A",
    seed: 11,
    props: {
      chapter: prop("string", { default: "Chapter 02" }),
      kicker: prop("string", { default: "FIELD NOTES" }),
    },
    layers: [
      solid("chapter_bg", { color: "#0F172A" }),
      group("chapter_backdrop", [
        rect("chapter_panel", {
          box: box(0.1, 0.18, 0.8, 0.64),
          radius: 0.04,
          fill: "#1E293B",
          mask: mask({
            shape: "ellipse",
            x: 0.5,
            y: 0.5,
            width: 0.8,
            height: 0.64,
            feather: 0.03,
            invert: false,
          }),
          transform: transform({
            opacity: track([
              [0, 0, "linear"],
              [10, 1, "linear"],
            ]),
          }),
        }),
        path("chapter_line", "M 0 20 L 80 20 L 100 50 L 80 80 L 0 80", {
          box: box(0.14, 0.3, 0.12, 0.4),
          fill: null,
          stroke: "#38BDF8",
          stroke_width: 0.015,
          trim_end: track([
            [0, 0.2, "out"],
            [16, 1.0, "linear"],
          ]),
          linecap: "square",
          linejoin: "bevel",
        }),
      ]),
      sequence(
        "chapter_reveal",
        [
          text("chapter_kicker", "{kicker}", {
            box: box(0.3, 0.3, 0.52, 0.08),
            font_family: "DejaVu Sans",
            size: 0.045,
            weight: 600,
            letter_spacing: 0.04,
            color: "#38BDF8",
            align: "left",
            valign: "middle",
            transform: transform({
              opacity: track([
                [0, 0, bezier(0.4, 0.0, 0.2, 1.0)],
                [8, 1, "linear"],
              ]),
            }),
          }),
          text("chapter_title", "{chapter}", {
            box: box(0.3, 0.38, 0.52, 0.2),
            font_family: "DejaVu Sans",
            size: 0.14,
            weight: 700,
            color: "#F8FAFC",
            align: "left",
            valign: "middle",
            transform: transform({
              x: track([
                [0, 0.28, "out"],
                [12, 0.3, "linear"],
              ]),
              y: 0.48,
              anchor_x: 0.3,
              anchor_y: 0.48,
              scale: track([
                [0, 0.94, "linear"],
                [12, 1.0, "linear"],
              ]),
            }),
          }),
          text("chapter_note", "Waterline revision", {
            box: box(0.3, 0.6, 0.52, 0.08),
            font_family: "DejaVu Sans",
            size: 0.05,
            color: "#CBD5E1",
            align: "left",
            valign: "middle",
          }),
        ],
        { from_frame: 2, duration_in_frames: 36, trim_start: 4 },
      ),
    ],
  });
}

export function lowerThirdScene(): Scene {
  const slide = track([
    [
      0,
      0.02,
      spring({ stiffness: 180, damping: 20, mass: 1, seconds: 0.7, clamp: true }),
    ],
    [10, 0.06, "linear"],
  ]);
  const pivot = {
    x: slide,
    y: 0.8,
    anchor_x: 0.06,
    anchor_y: 0.8,
  };
  return scene("lower_third", {
    title: "Lower third",
    width: 640,
    height: 360,
    fps: 30,
    duration_in_frames: 42,
    background: "#00000000",
    seed: 21,
    props: {
      name: prop("string", { default: "林薇" }),
      role: prop("string", { default: "Editorial Lead" }),
    },
    layers: [
      rect("lower_back", {
        box: box(0.06, 0.72, 0.42, 0.16),
        radius: 0.02,
        fill: "#1F2937E6",
        mask: mask({
          shape: "rectangle",
          x: 0.27,
          y: 0.8,
          width: 0.42,
          height: 0.16,
          feather: 0.02,
          invert: false,
        }),
        transform: transform(pivot),
      }),
      path("lower_accent", "M 0 0 L 0 100", {
        box: box(0.06, 0.72, 0.012, 0.16),
        fill: null,
        stroke: "#F59E0B",
        stroke_width: 0.03,
        trim_end: track([
          [0, 0, "out"],
          [8, 1, "linear"],
        ]),
        transform: transform(pivot),
      }),
      text("lower_name", "{name}", {
        box: box(0.1, 0.735, 0.32, 0.075),
        font_family: "Noto Sans SC",
        font_file: "fonts/NotoSansSC-Regular.otf",
        size: 0.075,
        weight: 400,
        color: "#F8FAFC",
        align: "left",
        valign: "middle",
        transform: transform(pivot),
      }),
      text("lower_role", "{role}", {
        box: box(0.1, 0.805, 0.32, 0.05),
        font_family: "DejaVu Sans",
        size: 0.04,
        weight: 400,
        color: "#F3CB71",
        align: "left",
        valign: "middle",
        transform: transform(pivot),
      }),
    ],
  });
}

export function nestedWorkflowScene(): Scene {
  const inner = scene("nested_callout", {
    title: "Nested callout",
    width: 320,
    height: 180,
    fps: 24,
    duration_in_frames: 30,
    background: "#0B1220",
    props: {
      label: prop("string", { default: "Nested callout" }),
      detail: prop("string", { default: "Inner clock 24 fps" }),
    },
    layers: [
      rect("inner_panel", {
        box: box(0.06, 0.12, 0.88, 0.76),
        radius: 0.05,
        fill: "#1D4ED8",
        mask: mask({
          shape: "ellipse",
          x: 0.5,
          y: 0.5,
          width: 0.88,
          height: 0.76,
          feather: 0.06,
          invert: false,
        }),
        transform: transform({
          opacity: track([
            [0, 0.6, "linear"],
            [12, 1, "linear"],
          ]),
        }),
      }),
      path("inner_swoosh", "M 0 100 C 40 0 100 100 140 30", {
        box: box(0.12, 0.2, 0.76, 0.55),
        view_box: [0, 0, 140, 100],
        fill: null,
        stroke: "#93C5FD",
        stroke_width: 0.04,
        trim_end: track([
          [0, 0, "in-out"],
          [12, 1, "linear"],
        ]),
        linecap: "round",
      }),
      text("inner_label", "{label}", {
        box: box(0.1, 0.68, 0.8, 0.16),
        font_family: "DejaVu Sans",
        size: 0.09,
        weight: 700,
        color: "#FFFFFF",
        align: "center",
        valign: "middle",
        transform: transform({
          x: 0.5,
          y: 0.76,
          anchor_x: 0.5,
          anchor_y: 0.76,
          scale: track([
            [
              0,
              0.8,
              spring({ stiffness: 120, damping: 12, mass: 1, seconds: 0.8, clamp: false }),
            ],
            [14, 1.0, "linear"],
          ]),
        }),
      }),
    ],
  });
  return scene("nested_workflow", {
    title: "Nested workflow",
    width: 640,
    height: 360,
    fps: 30,
    duration_in_frames: 60,
    background: "#111827",
    seed: 31,
    props: {
      caption: prop("string", { default: "Outer composition" }),
    },
    layers: [
      solid("outer_bg", { color: "#111827" }),
      text("outer_caption", "{caption}", {
        box: box(0.08, 0.08, 0.84, 0.1),
        font_family: "DejaVu Sans",
        size: 0.055,
        color: "#E2E8F0",
        align: "left",
        valign: "middle",
      }),
      nestedScene("callout", inner, {
        box: box(0.24, 0.22, 0.52, 0.56),
        fit: "contain",
        props: { label: "Waterline inner" },
        from_frame: 6,
        duration_in_frames: 36,
        trim_start: 2,
        transform: transform({
          opacity: track([
            [0, 0, "smooth"],
            [10, 1, "linear"],
          ]),
          scale: track([
            [0, 0.92, "out"],
            [10, 1, "linear"],
          ]),
        }),
      }),
    ],
  });
}

export function workflowFixtures(): Record<string, Scene> {
  return {
    title_workflow: titleWorkflowScene(),
    chapter_card: chapterCardScene(),
    lower_third: lowerThirdScene(),
    nested_workflow: nestedWorkflowScene(),
  };
}
