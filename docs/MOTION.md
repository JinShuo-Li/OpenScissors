# Color, type and motion

All three workflows produce ordinary project records. The native controls
work from JSON, Python and MCP. React compositions use an optional, explicitly
invoked local toolchain.

## CSS colors and grading

Colors accept HTML names, `transparent`, `#RGB`, `#RGBA`, `#RRGGBB`,
`#RRGGBBAA`, RGB(A) or HSL(A). Examples include `rebeccapurple`,
`rgb(20 120 230 / 60%)` and `hsl(.55turn 70% 50%)`. Alpha comes last.
Values normalize to sRGB hex. Backgrounds, dip colors and chroma keys require
opaque colors. The original normalized RGB triples still work as keys.

Try this edit on the four-second README project. A curve is a strictly ordered
list of input and output pairs in [0, 1]. `curve` applies to all channels
before the individual red, green and blue curves. The tint slider covers
green to magenta. Hue is in degrees. Shadows and highlights weight the chosen
color by luminance and alpha. A final `colorize` tint precedes the 3D LUT.

```json
[
  {"op":"background","color":"#101820"},
  {"op":"picture","track":"V2","clip_id":"detail","settings":{
    "grade":{
      "exposure":0.15,"tint":0.03,"hue":-4,"saturation":0.95,
      "blue_curve":[[0,0.025],[0.5,0.5],[1,0.98]],
      "shadows":"#12306028","highlights":"rgba(255,189,103,0.09)"
    },
    "scale":0.36,"y":0.25,
    "keys":[
      {"channel":"x","frame":0,"value":1.2,"ease":{"kind":"spring","stiffness":150,"damping":18,"seconds":0.75}},
      {"channel":"x","frame":24,"value":0.75}
    ]
  }}
]
```

A dip uses `{"kind":"dip","frames":12,"color":"ivory"}` as the incoming
transition's value. Colors operate on an 8-bit SDR working image. Input
transfer tags are metadata. Convert camera Log or HDR to the intended
working space before grading.

## Typography

Run this batch through `openscissors apply` in a project with a 1920×1080
sequence. Named styles can be shared across cues and emphasis spans. Cue
positions are canvas pixels. Alignment follows the numeric keypad, with
2 meaning bottom center and 5 center. Emphasis indices count Unicode code
points from zero and exclude the right boundary.

```json
[
  {"op":"captions","styles":[
    {"name":"Default","font":"Noto Sans","size":56,"color":"white",
     "weight":500,"spacing":1,"outline":2,"outline_color":"#152134",
     "shadow":3,"shadow_color":"#0009","scale_x":100,"scale_y":105},
    {"name":"Accent","font":"Noto Sans","size":56,"color":"gold",
     "weight":700,"italic":true,"underline":true}
  ],"cues":[
    {"span":{"start":0,"end":90},"text":"Start with motion",
     "position":[960,990],"fade_ms":[120,180],
     "emphasis":[{"start":11,"end":17,"style":"Accent"}]}
  ]}
]
```

For a project face, add `"font_file":"fonts/Brand.otf"` to the style.
Relative paths resolve from the project file. TrueType and OpenType files
and collections are supported. `font_index` selects a collection face.
OpenScissors reads the family metadata and stages project fonts for libass.
Check that the requested face, weight and language glyphs exist on the
render machine. Use `italic`, `bold`, `strikeout`, `angle`, `box`,
`scale_x` and `scale_y` to adjust the appearance. Scale is a percentage.
A numeric weight overrides the style's bold flag. Exact weight matching
depends on the available fonts and renderer. Edit custom glyph outlines in
a font editor or animate vector paths in a composition.

ASS export includes the supported styles. Send the font files separately
when their licenses allow it. SRT/VTT preserve text and time. Import still
normalizes external subtitles to plain text, including ASS overrides.

## Native animation

Keyframes use local integer frames. The starting key selects the easing
for its outgoing segment. The supported curves are linear, hold, smooth,
in, out, in-out, cubic Bézier and a spring. Spring `seconds` is the
simulated duration of one interval. Endpoints are pinned. Position can
overshoot, while opacity stays between zero and one.

```python
from openscissors.animation import Bezier, Spring, interpolate, interpolate_colors

curve = Bezier(x1=.22, y1=1, x2=.36, y2=1)
x = interpolate(12, [0, 24], [1.2, .75], curve)
opacity = Spring(stiffness=140, damping=20, clamp=True).response(12 / 30)
color = interpolate_colors(8, [0, 16], ["transparent", "coral"])
```

## Remotion authoring

Install Node.js and npm for authoring. Normal editing and playback of baked
media do not require them. The starter pins the Remotion packages to
4.0.549. Review [Remotion licensing](https://www.remotion.dev/license)
for your intended use. Use trusted local projects because bundling and
rendering execute their code.

```bash
mkdir motion-demo && cd motion-demo
openscissors init --width 1280 --height 720 --fps 30
openscissors motion init graphics
(cd graphics && npm install && npm run check)
openscissors motion list graphics
echo '{"width":1280,"height":720,"fps":30,"frames":90,"title":"Chapter one","accent":"#F3CB71"}' > title.json
openscissors motion bake graphics Chapter opener --props title.json --opaque --track V1
openscissors motion bake graphics LowerThird title --props title.json --track V2 --at 15f
openscissors preview review.mp4
```

Start the interactive React editor with `npm run studio` inside `graphics`.
Use `--entry src/index.tsx` for an existing project and `--browser PATH`
to select a local Chromium executable. The supplied props are passed directly
to the selected composition. Starter compositions accept width, height, fps,
frames, title, label, accent, ink and font. They have an eight-frame minimum.
Other projects define their own metadata and props.

The starter demonstrates `useCurrentFrame`, `useVideoConfig`, interpolation,
springs, sequencing, looping, SVG path drawing and a transition series.
Use the installed packages for shapes, paths, motion blur, layout, media
analysis, GIFs, Lottie or React Three Fiber. Add other Remotion integrations
to the local project as needed. The full [Remotion CLI](https://www.remotion.dev/docs/cli/render)
remains available in that directory. The OpenScissors bridge exposes local
composition listing, transparent overlays and opaque renders.

By default, the bridge bakes a silent ProRes 4444 MOV with alpha. The
`--opaque` option bakes H.264 and retains any composition audio. Placement
targets the specified video track. Place the same asset on an audio track
to hear its audio. Omit `--track` for asset-only import. Automatic placement
uses the whole number of sequence frames that fit within the asset duration.

Revise the props, then update all timeline references in place.

```bash
openscissors motion bake graphics LowerThird title --props title.json --replace
openscissors undo
openscissors redo
openscissors render final.mp4
```

Store the generated `motion-media/` directory with the project. Media is
addressed by SHA-256 and older files support undo. References that would exceed
a shorter replacement fail validation. The project records the directory,
entry point, composition and serialized props. Reopening never runs the TSX.
Keep the original source tree and its npm lockfile for future changes. MCP
can inspect and reuse the results. Code execution is local to the CLI or
Python caller.

## Performance checks

Use `python examples/benchmark.py --export` in an installed checkout. The
script reports medians after warm-up for 30 frame operations on 1080p RGB
and three complete 60-frame 720p exports. It fixes the OpenCV thread count
to one. Keep the machine, FFmpeg build, inputs and script fixed when
comparing revisions. Whole exports include decoding and encoding.

Aligned, static insets on matching opaque CFR media can use native FFmpeg
filters. Other transforms use the compositor. Scaled edges may differ slightly
between FFmpeg and OpenCV sampling. The compositor tests compare its optimized
path to a full affine reference with a one-code-value tolerance.
