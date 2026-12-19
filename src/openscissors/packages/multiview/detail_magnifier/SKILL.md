# multiview.detail_magnifier

Create a synchronized overlay clip that magnifies a normalized source region
inside a rounded, optionally shadowed inset box. By default the component
resolves one main video clip (selected clip, roles
`main`/`source`/`presenter`/`clip`/`target`, or `inputs.main` / `inputs.clip`),
copies its asset and exact span/source-in/rate/end-rate/interpolation mapping
into a new ordinary clip on an owned `DetailMagnifier` track, crops to
`region = [x, y, width, height]`, maps the crop onto `box = [x, y, width, height]`
with a four-corner quad, and applies `corner_radius` and a drop shadow.

## Existing detail clip mode

When role `detail` or `inputs.detail` identifies an existing clip, the
component transforms that clip's own picture instead of creating an overlay.
If a main role/input or exactly one other selected clip is present it is
recorded as the main reference and must be distinct from the detail clip;
otherwise the detail clip alone is reframed. The transform preserves the
detail clip's span and maps `region` onto `box` with crop, corners,
`corner_radius` and optional `drop_shadow`.

## Aspect validation and failures

Both `region` and `box` must be normalized inside the frame with positive width
and height. The region's source pixel aspect must match the inset box's canvas
pixel aspect within `aspect_tolerance` (default 2%); otherwise the component
fails with a clear aspect error instead of stretching the image. Source aspect
uses asset `info.width`/`info.height`, then `info.aspect`, falling back to the
sequence canvas aspect for native assets. In overlay mode, targeting the main
clip's own track is rejected explicitly because the synchronized clip would
overlap its source; generated clip IDs also avoid self-collision.

## Ownership and repair

Transform mode owns only changed `crop`, `corners` and `corner_radius` fields,
plus `drop_shadow` when `shadow` is enabled, preserving masks, keys and other
picture settings. Overlay mode owns the generated track only when it creates
it and every field of the generated clip. Reapply removes old generated clips
before placing synchronized replacements; delete restores inline picture
fields and removes created overlay clips and tracks while preserving modified
objects; detach keeps the ordinary clip.
