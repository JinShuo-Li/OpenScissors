"""Handler for the MCP `discover` tool."""

from __future__ import annotations

from typing import Any

from ._context import (
    _schema,
    brands,
    components,
    delivery,
    handoff,
    interchange,
    packaging,
    player,
    providers,
    scene_remotion,
    scene_schema,
    scoring_exercises,
    scoring_instruments,
    scoring_one_clock,
    scoring_studio,
    skills_module,
    workers,
)


def handle_discover(
    ctx,
    operation: str | None = None,
    component: str | None = None,
    include: list[str] | None = None,
    intent: str | None = None,
    skill: str | None = None,
    brand: str | None = None,
) -> dict[str, Any]:
    """List edit operations, components, editorial Skills and motion/scoring inventories, or fetch one operation schema, component detail (schema, presets, examples, Skill and cost on demand), workflow Skill body or brand pack."""
    scene_inventory = scene_remotion.load_inventory()
    base = {
        "operations": _schema(operation),
        "time": "Half-open sequence frames, rational source seconds",
        "review": ["plan", "peek", "sheet", "scopes", "listen", "measure"],
        "observations": ["word", "speech", "beat", "shot"],
        "analysis": ["speech", "beats", "onsets", "shots", "words", "speakers"],
        "providers": providers.available_providers(),
        "search": ["index", "image", "text"],
        "skills": skills_module.list_skills(),
        "brands": brands.list_brands(ctx.root),
        "interchange": {
            "formats": interchange.FORMAT_VERSION,
            "loss_report": interchange.LOSS_REPORT_FORMAT,
        },
        "delivery": {
            "format": delivery.DELIVERY_FORMAT,
            "archives": sorted(delivery.ARCHIVE_FORMATS),
        },
        "workers": {
            "protocol": workers.PROTOCOL_VERSION,
            "job": workers.JOB_FORMAT,
            "worker": workers.WORKER_FORMAT,
            "adapter": workers.ADAPTER_CONTRACT,
        },
        "player": {
            "format": player.PLAYER_FORMAT,
            "version": player.PLAYER_VERSION,
            "manifest": player.MANIFEST_FORMAT,
        },
        "release": {
            "format": packaging.RELEASE_FORMAT,
            "archives": sorted(packaging.ARCHIVE_FORMATS),
        },
        "handoff": {
            "format": handoff.HANDOFF_FORMAT,
            "preflight": handoff.PREFLIGHT_FORMAT,
            "verify": handoff.VERIFY_FORMAT,
            "relink": handoff.RELINK_FORMAT,
            "rebuild": handoff.REBUILD_FORMAT,
            "notice": handoff.NOTICE_FORMAT,
            "audit": handoff.AUDIT_FORMAT,
            "policies": list(handoff.POLICIES),
        },
        "motion": {
            "scene_schema_version": scene_schema.SCHEMA_VERSION,
            "remotion": {
                "pinned_version": scene_remotion.REMOTION_VERSION,
                "inventory_id": scene_inventory.get("inventory_id"),
                "pinned_release": scene_inventory.get("pinned_release"),
                "counts": scene_remotion.inventory_counts(scene_inventory),
                "families": sorted(scene_inventory["families"]),
                "surfaces": list(scene_inventory["surfaces"]),
                "exclusions": list(scene_inventory.get("exclusions", [])),
            },
        },
        "scoring": {
            "formats": {
                "score": "openscissors.score/1",
                "performance": "openscissors.performance/1",
                "render_plan": "openscissors.scoring.render_plan/1",
                "session": "openscissors.scoring.session/1",
                "document": "openscissors.scoring.document/1",
                "render_report": "openscissors.scoring.render_report/1",
                "worker_protocol": "openscissors.scoring.audio-worker/1",
                "adapter_protocol": scoring_instruments.ADAPTER_PROTOCOL,
                "edit_view": "openscissors.scoring.edit_view/1",
                "links": "openscissors.scoring.links/1",
                "bar_revision": "openscissors.scoring.bar_revision/1",
                "hit_refit": "openscissors.scoring.hit_refit/1",
                "lock_choice": "openscissors.scoring.lock_choice/1",
                "audition_inventory": "openscissors.scoring.audition_inventory/1",
            },
            "instruments": ctx.instruments_index().summary(),
            "palette": scoring_studio.catalog(),
            "exercises": scoring_exercises.exercise_catalog(),
            "one_clock": {
                "bars": scoring_one_clock.ORIGINAL_BARS,
                "fps": str(scoring_one_clock.FPS),
                "sample_rate": scoring_one_clock.SAMPLE_RATE,
                "bpm": str(scoring_one_clock.BPM),
                "bar9_frame": scoring_one_clock.BAR9_FRAME,
                "bar9_sample": scoring_one_clock.BAR9_SAMPLE,
                "cut_shift_frames": scoring_one_clock.CUT_SHIFT_FRAMES,
                "new_hit_frame": scoring_one_clock.NEW_HIT_FRAME,
                "new_hit_sample": scoring_one_clock.NEW_HIT_SAMPLE,
                "endpoint_frame": scoring_one_clock.ENDPOINT_FRAME,
                "endpoint_sample": scoring_one_clock.ENDPOINT_SAMPLE,
            },
        },
    }
    if component:
        detail = components.get_component(component, ctx.root, include)
        result = {**base, **detail, "component": detail}
        if skill:
            result["workflow_skill"] = skills_module.get_skill(skill)
        if brand:
            result["brand_pack"] = brands.describe_brand(brand, ctx.root)
        return result
    if skill:
        return {**base, "skill": skills_module.get_skill(skill)}
    if brand:
        return {**base, "brand": brands.describe_brand(brand, ctx.root)}
    return {**base, "components": components.list_components(ctx.root, intent=intent)}
