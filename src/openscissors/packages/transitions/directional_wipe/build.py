"""Wipe between selected cuts in a chosen direction with optional feathering."""

from openscissors.component_support import cut_transition_plan
from openscissors.components import Proposal


def build(ctx):
    params = ctx.params
    plan = cut_transition_plan(
        ctx,
        kind="wipe",
        frames=params.frames,
        ease=params.ease,
        blend=params.blend,
        direction=params.direction,
        feather=params.feather,
        allow_shorter=params.allow_shorter,
    )
    cuts = plan["metadata"]["cuts"]
    metadata = {
        **plan["metadata"],
        "fallback": any(
            cut["fallback"] or cut["applied_frames"] < cut["requested_frames"]
            for cut in cuts
        ),
        "transition_kind": "wipe",
        "direction": params.direction,
        "feather": params.feather,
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
