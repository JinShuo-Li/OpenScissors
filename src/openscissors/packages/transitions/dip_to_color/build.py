"""Dip video cuts through an opaque color using real source handles."""

from openscissors.component_support import cut_transition_plan
from openscissors.components import Proposal


def build(ctx):
    params = ctx.params
    plan = cut_transition_plan(
        ctx,
        kind="dip",
        frames=params.frames,
        ease=params.ease,
        blend=params.blend,
        color=params.color,
        allow_shorter=params.allow_shorter,
    )
    cuts = plan["metadata"]["cuts"]
    metadata = {
        **plan["metadata"],
        "fallback": any(
            cut["fallback"] or cut["applied_frames"] < cut["requested_frames"]
            for cut in cuts
        ),
        "transition_kind": "dip",
        "color": params.color,
        "dip_color": params.color,
        "ease": params.ease,
        "blend": params.blend,
    }
    return Proposal(
        operations=plan["operations"],
        generated=plan["generated"],
        affected=plan["affected"],
        hints=plan["hints"],
        metadata=metadata,
    )
