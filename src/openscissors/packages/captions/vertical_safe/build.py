"""Apply orientation-aware caption safe margins to existing styles."""

from openscissors.captions import Style
from openscissors.components import InspectionHint, Proposal
from openscissors.edit import Captions


def _orientation(width: int, height: int) -> str:
    if height > width:
        return "portrait"
    if width > height:
        return "landscape"
    return "square"


def _previous_owned_fields(ctx, seq_id: str) -> set[tuple[str, str]]:
    fields: set[tuple[str, str]] = set()
    if ctx.existing is None:
        return fields
    prefix = f"sequences/{seq_id}/styles/"
    for owned in ctx.existing.fields:
        if not owned.path.startswith(prefix):
            continue
        tokens = owned.path.split("/")
        if len(tokens) == 5 and tokens[0] == "sequences" and tokens[2] == "styles":
            fields.add((tokens[3], tokens[4]))
    return fields


def _safe_metrics(seq, params):
    orientation = _orientation(seq.width, seq.height)
    effective_vertical = params.vertical_fraction
    if orientation == "portrait":
        effective_vertical = min(0.45, params.vertical_fraction + params.vertical_boost)
    margin = int(round(seq.height * effective_vertical))
    margin_x = int(round(seq.width * params.side_fraction))
    return {
        "orientation": orientation,
        "width": seq.width,
        "height": seq.height,
        "side_fraction": params.side_fraction,
        "vertical_fraction": params.vertical_fraction,
        "vertical_boost": params.vertical_boost,
        "effective_vertical_fraction": effective_vertical,
        "margin": margin,
        "margin_x": margin_x,
        "scale": params.scale,
        "safe_width": max(0, seq.width - 2 * margin_x),
        "safe_height": max(0, seq.height - 2 * margin),
    }


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    metrics = _safe_metrics(seq, params)
    styles = list(seq.styles)
    requested = list(params.style_names)
    if requested:
        known = {style.name for style in styles}
        for name in requested:
            if name not in known:
                raise ValueError(f"Unknown caption style: {name}")
        target_names = set(requested)
    else:
        target_names = {style.name for style in styles}

    if not styles:
        hint = InspectionHint(
            kind="fallback",
            reason=(
                "No caption styles exist on the selected sequence; captions.vertical_safe "
                "updates existing styles and does not create one. Create or restore a "
                "caption style first."
            ),
            commands=("captions list", "inspect plan"),
            fallback=True,
            details={"orientation": metrics["orientation"]},
        )
        operations = ()
        return Proposal(
            operations=operations,
            generated=(),
            tasks=(),
            affected=(),
            hints=(hint,),
            metadata={
                **metrics,
                "style_names": [],
                "style_count": 0,
                "modified_style_count": 0,
                "styles": [],
                "cue_count": len(seq.cues),
                "size_scaled": params.scale != 1.0,
                "fallback": True,
                "fallback_reason": "no_styles",
            },
        )

    previous_owned = _previous_owned_fields(ctx, seq.id)
    final_styles = []
    generated = []
    entries = []
    target_styles = []
    for style in styles:
        prefix = f"sequences/{seq.id}/styles/{style.name}"
        dumped = style.model_dump(mode="json")
        for field in ("margin", "margin_x", "size"):
            if (style.name, field) in previous_owned:
                dumped[field] = ctx.original(f"{prefix}/{field}", dumped[field])
        if style.name in target_names:
            base_size = int(dumped["size"])
            new_size = (
                base_size
                if params.scale == 1.0
                else max(1, int(round(base_size * params.scale)))
            )
            updated = Style.model_validate(
                {
                    **dumped,
                    "margin": metrics["margin"],
                    "margin_x": metrics["margin_x"],
                    "size": new_size,
                }
            )
            final_styles.append(updated)
            generated.append(ctx.own(f"{prefix}/margin", metrics["margin"]))
            generated.append(ctx.own(f"{prefix}/margin_x", metrics["margin_x"]))
            if params.scale != 1.0:
                generated.append(ctx.own(f"{prefix}/size", new_size))
            target_styles.append(updated)
            entries.append(
                {
                    "name": style.name,
                    "margin": metrics["margin"],
                    "margin_x": metrics["margin_x"],
                    "size": new_size,
                    "previous_margin": style.margin,
                    "previous_margin_x": style.margin_x,
                    "previous_size": style.size,
                    "size_scaled": params.scale != 1.0,
                    "changed": (
                        metrics["margin"] != style.margin
                        or metrics["margin_x"] != style.margin_x
                        or new_size != style.size
                    ),
                }
            )
        else:
            baseline = Style.model_validate(dumped)
            final_styles.append(baseline)

    operation = Captions(
        sequence=seq.id,
        cues=seq.cues,
        styles=tuple(final_styles),
    )
    affected = tuple(cue.span for cue in seq.cues)
    hints = [
        InspectionHint(
            kind="inspect",
            reason=(
                "Review caption bounds inside the computed safe area; margins use the "
                "sequence width and orientation-aware vertical fraction, and optional size "
                "scaling was applied once to the target styles."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            details={
                "orientation": metrics["orientation"],
                "margin": metrics["margin"],
                "margin_x": metrics["margin_x"],
                "safe_width": metrics["safe_width"],
                "safe_height": metrics["safe_height"],
                "styles": [style.name for style in target_styles],
            },
        )
    ]
    metadata = {
        **metrics,
        "style_names": [style.name for style in target_styles],
        "style_count": len(target_styles),
        "modified_style_count": len(target_styles),
        "styles": entries,
        "cue_count": len(seq.cues),
        "size_scaled": params.scale != 1.0,
        "fallback": False,
        "fallback_reason": None,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=(),
        affected=affected,
        hints=tuple(hints),
        metadata=metadata,
    )
