import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openscissors.components import load_studio
from openscissors.edit import Mixdown, apply
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))

EXPECTED_COMPONENTS = {
    "interview": {
        ("dialogue.tighten", "tighten"),
        ("color.backlit_face", "backlit"),
        ("color.match", "match"),
        ("color.film_contrast", "contrast"),
        ("color.soft_diffusion", "diffusion"),
        ("audio.cleanup", "cleanup"),
        ("audio.deess", "deess"),
        ("audio.leveling", "leveling"),
        ("audio.duck", "duck"),
        ("rhythm.still_push_pull", "push"),
        ("captions.bilingual", "bilingual"),
        ("captions.terminology", "terms"),
        ("captions.word_emphasis", "emphasis"),
        ("captions.speaker_labels", "speakers"),
        ("graphics.opening_title", "title"),
        ("graphics.lower_third", "lower"),
    },
    "promo": {
        ("rhythm.beat_montage", "montage"),
        ("motion.ramp", "ramp"),
        ("transitions.directional_wipe", "wipe"),
        ("transitions.whip_pan", "whip"),
        ("transitions.luma_reveal", "luma"),
        ("transitions.dip_to_color", "dip"),
        ("transitions.foreground_occlusion", "occlusion"),
        ("color.film_contrast", "contrast"),
        ("color.halation", "halation"),
        ("color.grain", "grain"),
        ("captions.lyrics", "lyrics"),
        ("captions.word_emphasis", "emphasis"),
        ("audio.shortening", "shorten"),
        ("audio.mastering", "master"),
        ("graphics.opening_title", "title"),
        ("graphics.chapter_card", "chapter"),
        ("graphics.data_counter", "energy"),
        ("graphics.rolling_credits", "credits"),
    },
    "lecture": {
        ("multiview.presenter_inset", "inset"),
        ("color.backlit_face", "backlit"),
        ("color.film_contrast", "slide_contrast"),
        ("audio.cleanup", "cleanup"),
        ("audio.deess", "deess"),
        ("audio.leveling", "leveling"),
        ("captions.bilingual", "bilingual"),
        ("captions.terminology", "terms"),
        ("captions.word_emphasis", "emphasis"),
        ("captions.speaker_labels", "speakers"),
        ("captions.vertical_safe", "safety"),
        ("graphics.opening_title", "title"),
        ("graphics.chapter_card", "chapter"),
        ("graphics.lower_third", "lower"),
    },
    "research": {
        ("multiview.side_by_side", "sbs"),
        ("multiview.detail_magnifier", "detail"),
        ("multiview.data_overlay", "data"),
        ("audio.cleanup", "cleanup"),
        ("audio.deess", "deess"),
        ("audio.leveling", "leveling"),
        ("captions.bilingual", "bilingual"),
        ("captions.terminology", "terms"),
        ("captions.word_emphasis", "emphasis"),
        ("captions.speaker_labels", "speakers"),
        ("graphics.opening_title", "title"),
        ("graphics.lower_third", "lower"),
    },
}


@pytest.fixture(scope="module")
def delivered(tmp_path_factory):
    import deliver_briefs

    root = tmp_path_factory.mktemp("workflow-deliveries")
    summary = deliver_briefs.generate(root, seconds=2, overwrite=True)
    return root, summary


def _full_report(root: Path, name: str) -> dict:
    return json.loads((root / name / "report.json").read_text(encoding="utf8"))


def _project(root: Path, name: str):
    return Store(root / name / "project.osc.json").load()


def _step(full: dict, component: str, instance: str | None = None, action: str = "apply"):
    matches = [
        step
        for step in full["steps"]
        if step["component"] == component
        and (instance is None or step["instance"] == instance)
        and step["action"] == action
    ]
    assert matches, (component, instance, action)
    return matches[-1]


def _style(project, name: str):
    return next(
        style
        for style in project.sequence("main").styles
        if style.name == name
    )


def _clip(project, clip_id: str):
    for track in project.sequence("main").tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    raise AssertionError(f"Missing clip {clip_id}")


def _ffprobe_video(path: Path) -> tuple[int, int, int]:
    output = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_frames,width,height",
            "-of",
            "json",
            str(path),
        ]
    )
    stream = json.loads(output)["streams"][0]
    return (
        int(stream["nb_read_frames"]),
        int(stream["width"]),
        int(stream["height"]),
    )


def test_all_briefs_deliver_editable_projects_and_previews(delivered):
    import deliver_briefs

    root, summary = delivered
    assert summary["kind"] == "synthetic"
    assert summary["label"] == "synthetic"
    assert summary["seconds"] == 2
    assert set(summary["briefs"]) == set(deliver_briefs.BRIEFS)
    assert json.loads((root / "deliveries.report.json").read_text()) == summary

    for name in deliver_briefs.BRIEFS:
        brief = summary["briefs"][name]
        folder = root / name
        full = _full_report(root, name)
        assert brief["kind"] == "synthetic"
        assert brief["label"] == "synthetic"
        assert brief["brief"] == name
        assert full["kind"] == "synthetic"
        for filename in (
            "STUDIO.md",
            "project.osc.json",
            "report.json",
            "selection.json",
            "preview.mp4",
        ):
            path = folder / filename
            assert path.is_file(), (name, filename)
            assert path.stat().st_size > 0, (name, filename)
        assert set(brief["files"]) == {
            "STUDIO.md",
            "project.osc.json",
            "selection.json",
            "report.json",
            "preview.mp4",
        }
        assert brief["component_stack"] == full["component_stack"]
        assert brief["known_limits"]
        assert brief["decisions"]
        assert brief["fallback_playbook"]

        project = _project(root, name)
        sequence = project.sequence("main")
        assert project.revision == brief["revisions"]["final"]
        assert project.revision == full["revisions"]["final"]
        assert brief["revisions"]["final"] > brief["revisions"]["initial"]
        assert brief["revisions"]["component_commits"] == len(full["steps"])
        assert brief["revisions"]["ordinary_commits"] == len(full["ordinary_commits"])

        pairs = {(item.component, item.id) for item in project.components}
        assert pairs == EXPECTED_COMPONENTS[name]
        installed_steps = {
            (step["component"], step["instance"]) for step in full["steps"]
        }
        assert installed_steps == pairs
        assert all(
            item.fields
            for item in project.components
            if item.component != "dialogue.tighten"
        )
        assert all(step["changed"] is True for step in full["steps"])
        revisions = [step["revision"] for step in full["steps"]]
        assert revisions == sorted(revisions)
        assert len(set(revisions)) == len(revisions)
        assert all(step["revision"] > brief["revisions"]["initial"] for step in full["steps"])

        # The generated project carries ordinary assets, tracks, clips, cues and
        # styles and accepts another ordinary edit through the shared engine.
        assert project.assets
        assert sequence.tracks
        assert any(track.clips for track in sequence.tracks)
        assert all(clip.span.end > clip.span.start for track in sequence.tracks for clip in track.clips)
        master_doc = sequence.master.model_dump(mode="python")
        edited = apply(
            project,
            Mixdown(
                sequence="main",
                settings=sequence.master.model_copy(
                    update={"gain_db": sequence.master.gain_db + 0.25}
                ),
                lufs=sequence.lufs,
            ),
            root=folder,
        )
        assert edited.revision == project.revision + 1
        assert edited.sequence("main").master.gain_db == pytest.approx(
            sequence.master.gain_db + 0.25
        )
        assert master_doc["gain_db"] != edited.sequence("main").master.gain_db

        observations = brief["observations"]
        assert observations["provider"] == "synthetic-workflow-example"
        assert observations["count"] == len(project.observations) > 0
        assert observations["by_kind"] == full["observations"]["by_kind"]
        assert sum(observations["by_kind"].values()) == observations["count"]
        assert brief["revisions"]["observations"] == full["observations"]["revision"]

        selection = json.loads((folder / "selection.json").read_text())
        assert selection["kind"] == "synthetic"
        assert selection["brief"] == name
        assert selection["brand_pack"] == deliver_briefs.BRAND_PACKS[name]
        assert selection["duration_frames"] == sequence.duration_frames == brief["duration_frames"]
        assert selection["preview_range"] == brief["preview_range"]
        assert selection["component_instances"] == [
            {
                "id": item.id,
                "component": item.component,
                "version": item.version,
                "preset": item.preset,
            }
            for item in project.components
        ]
        assert [track["id"] for track in selection["tracks"]] == [
            track.id for track in sequence.tracks
        ]
        assert [cue["id"] for cue in selection["cues"]] == [
            cue.id for cue in sequence.cues
        ]
        assert selection["observations"]["count"] == len(project.observations)
        assert selection["render"] == brief["render"]

        brand = brief["brand"]
        assert brand["pack"] == deliver_briefs.BRAND_PACKS[name]
        assert (folder / "STUDIO.md").read_text(encoding="utf8") == brand["studio_final"]
        assert deliver_briefs._studio_snapshot(folder) == brand["resolved_tokens"]
        change = brand["token_change"]
        assert change is not None
        assert change["brand_pack"] == brand["pack"]
        assert change["style_changed"] is True
        assert change["style_color_before"] != change["style_color_after"]
        assert _style(project, change["style"]).color == change["style_color_after"]
        assert (
            load_studio(folder).get(change["token"]) == change["after_token_value"]
        )

        render = brief["render"]
        assert render["rendered"] is True
        assert render["preview"] is True
        assert render["path"] == "preview.mp4"
        assert render["frames"] == render["range"]["end"] - render["range"]["start"]
        assert render["frames"] > 0
        assert 0 <= render["range"]["start"] < render["range"]["end"] <= brief["duration_frames"]
        assert render["range"] == brief["preview_range"]
        preview = folder / "preview.mp4"
        assert render["bytes"] == preview.stat().st_size > 0
        frames, width, height = _ffprobe_video(preview)
        assert frames == render["frames"]
        assert (width, height) == (320, 180)

        # Expected fallback reporting: only host font substitution may produce
        # advisory fallback hints; all other components complete normally.
        for fallback in brief["fallbacks"]:
            assert fallback["component"] == "captions.bilingual"
            assert fallback["fallback_hints"]
            assert all(hint["kind"] == "fallback" for hint in fallback["fallback_hints"])
            step = next(
                item
                for item in full["steps"]
                if item["component"] == fallback["component"]
                and item["instance"] == fallback["instance"]
                and item["action"] == fallback["action"]
            )
            metadata = step["metadata"]
            assert "fonts" in fallback["fallback_hints"][0]["reason"].lower()
            assert isinstance(metadata.get("font_fallbacks"), list)
        assert "metadata" not in brief["steps"][0]
        assert "metadata" in full["steps"][0]


def test_manual_overrides_reapply_reset_and_brand_tokens(delivered):
    root, _summary = delivered

    # Interview: manual music gain keys survive a duck update; manual cue text
    # survives a brand-token reapply.
    interview = _full_report(root, "interview")
    interview_project = _project(root, "interview")
    override = interview["manual_override"]
    assert override["path"] == "sequences/main/tracks/music/mix/gain_keys"
    assert override["preserved"] is True
    assert override["update_params"] == {"reduction_db": 10.0}
    assert override["report_overrides"]
    assert any(
        item["path"] == override["path"]
        for item in override["report_overrides"]
    )
    music_track = next(
        track
        for track in interview_project.sequence("main").tracks
        if track.id == "music"
    )
    assert len(music_track.mix.gain_keys) == len(override["final_values"]) >= 2
    assert all(key.gain_db == -2.5 for key in music_track.mix.gain_keys)
    assert [str(key.at) for key in music_track.mix.gain_keys] == [
        item["at"] for item in override["final_values"]
    ]
    assert any(
        item["component"] == "audio.duck"
        and item["action"] == "update"
        and item["path"] == override["path"]
        for item in interview["overrides"]
    )
    cue_override = interview["manual_cue_override"]
    assert cue_override["preserved"] is True
    cue = next(
        item
        for item in interview_project.sequence("main").cues
        if item.id == cue_override["cue_id"]
    )
    assert cue.text == cue_override["after"] == cue_override["final_text"]
    assert cue_override["final_text"] != cue_override["before"]
    assert cue_override["reapply_overrides"]
    assert any(
        item["path"] == cue_override["path"]
        for item in cue_override["reapply_overrides"]
    )
    assert any(
        item["component"] == "captions.bilingual"
        and item["action"] == "reapply"
        and item["path"] == cue_override["path"]
        for item in interview["overrides"]
    )
    assert _step(interview, "audio.duck", "duck", "update")["overrides"]
    reapply = _step(interview, "captions.bilingual", "bilingual", "reapply")
    assert any(item["path"] == cue_override["path"] for item in reapply["overrides"])
    brand = interview["brand"]["token_change"]
    assert brand["token"] == "caption.primary_color"
    assert brand["style"] == "InterviewPrimary"
    assert brand["style_color_before"] == "#F7F1E5"
    assert brand["style_color_after"] == "#FFE08A"
    assert brand["style_changed"] is True
    assert any(item["path"] == cue_override["path"] for item in brand["overrides"])
    tokens = load_studio(root / "interview")
    assert tokens["caption.primary_color"] == "#FFE08A"
    assert tokens["color.caption"] == "#F7F1E5"

    # Lecture: manual margin survives the update and reset restores the new safe
    # generated value for exactly that path.
    lecture = _full_report(root, "lecture")
    lecture_project = _project(root, "lecture")
    lecture_override = lecture["manual_override"]
    assert lecture_override["path"] == "sequences/main/styles/LecturePrimary/margin"
    assert lecture_override["preserved"] is True
    assert lecture_override["preserved_on_update"] is True
    assert lecture_override["value_after_update"] == 55
    assert lecture_override["resolved_by_reset"] is True
    assert lecture_override["value_after_reset"] == 22
    update_step = _step(lecture, "captions.vertical_safe", "safety", "update")
    assert any(
        item["path"] == lecture_override["path"] and item["current"] == 55
        for item in update_step["overrides"]
    )
    reset_step = _step(lecture, "captions.vertical_safe", "safety", "reset")
    assert reset_step["reset"] == [lecture_override["path"]]
    assert any(
        item["component"] == "captions.vertical_safe"
        and item["action"] == "reset"
        and item["path"] == lecture_override["path"]
        for item in lecture["overrides"]
    ) is False
    assert any(
        item["component"] == "captions.vertical_safe"
        and item["action"] == "reset"
        and item["entry"] == lecture_override["path"]
        for item in lecture["reset"]
    )
    reset_evidence = lecture["reset_evidence"]
    assert reset_evidence["before_reset_value"] == 55
    assert reset_evidence["after_reset_value"] == 22
    assert reset_evidence["restored_generated"] is True
    assert reset_evidence["reset_entries"] == [lecture_override["path"]]
    assert _style(lecture_project, "LecturePrimary").margin == 22
    safety = next(item for item in lecture_project.components if item.id == "safety")
    assert safety.metadata["margin"] == 22
    assert safety.metadata["effective_vertical_fraction"] == pytest.approx(0.12)
    lecture_brand = lecture["brand"]["token_change"]
    assert lecture_brand["token"] == "caption.secondary_color"
    assert lecture_brand["style"] == "LectureSecondary"
    assert lecture_brand["style_color_before"] == "#8FD3FF"
    assert lecture_brand["style_color_after"] == "#FFD166"
    assert lecture_brand["style_changed"] is True
    lecture_tokens = load_studio(root / "lecture")
    assert lecture_tokens["caption.secondary_color"] == "#FFD166"
    assert lecture_tokens["color.caption"] == "#FFFFFF"

    # Promo: lyric reapply threads inputs.lines again and applies the STUDIO
    # style token override while preserving the cinematic brand pack tokens.
    promo = _full_report(root, "promo")
    promo_project = _project(root, "promo")
    promo_brand = promo["brand"]["token_change"]
    assert promo_brand["token"] == "caption.lyrics_color"
    assert promo_brand["style"] == "Lyrics"
    assert promo_brand["style_color_before"] == "#FFFFFF"
    assert promo_brand["style_color_after"] == "#FFD166"
    assert promo_brand["style_changed"] is True
    assert _style(promo_project, "Lyrics").color == "#FFD166"
    lyrics_reapply = _step(promo, "captions.lyrics", "lyrics", "reapply")
    assert lyrics_reapply["inputs_requested"]["lines"] == ["Hold the light", "Sing it twice"]
    promo_tokens = load_studio(root / "promo")
    assert promo_tokens["caption.lyrics_color"] == "#FFD166"
    assert promo_tokens["brand.primary"] == "#F5D08A"

    # Research: secondary language color change plus a neutral color policy.
    research = _full_report(root, "research")
    research_project = _project(root, "research")
    research_brand = research["brand"]["token_change"]
    assert research_brand["token"] == "caption.secondary_color"
    assert research_brand["style"] == "ResearchSecondary"
    assert research_brand["style_color_before"] == "#FFC72C"
    assert research_brand["style_color_after"] == "#8FD3FF"
    assert research_brand["style_changed"] is True
    assert _style(research_project, "ResearchSecondary").color == "#8FD3FF"
    research_tokens = load_studio(root / "research")
    assert research_tokens["caption.secondary_color"] == "#8FD3FF"
    assert research_tokens["color.caption"] == "#FFFFFF"
    assert all(
        not instance.component.startswith("color.")
        for instance in research_project.components
    )
    assert "No color.match" in research["decisions"]["color_policy"]


def test_workflow_component_evidence(delivered):
    root, _summary = delivered

    # Interview: tightening removed frames, local backlight mask, matching on
    # both cameras, decoded leveling, ducking, motion, captions and graphics.
    interview = _full_report(root, "interview")
    interview_project = _project(root, "interview")
    tighten = _step(interview, "dialogue.tighten", "tighten")
    assert tighten["metadata"]["fallback"] is False
    assert tighten["metadata"]["removed_frames"] == 8
    assert tighten["operations"] == ["range"]
    assert interview_project.sequence("main").duration_frames == 52
    backlit = _step(interview, "color.backlit_face", "backlit")
    assert backlit["metadata"]["method"] == "local_mask"
    assert backlit["metadata"]["mask_created"] is True
    assert backlit["metadata"]["fallback"] is False
    match = _step(interview, "color.match", "match")
    assert match["metadata"]["reference_clip"] == "mc.video.0"
    assert match["metadata"]["target_count"] == 2
    assert {item["clip"] for item in match["metadata"]["corrections"]} == {
        "mc.video.1",
        "mc.video.1.at50",
    }
    leveling = _step(interview, "audio.leveling", "leveling")
    assert leveling["metadata"]["fallback"] is False
    assert leveling["metadata"]["applied_count"] == 2
    assert leveling["metadata"]["level_source_mode"] == "decode"
    duck = _step(interview, "audio.duck", "duck")
    assert duck["metadata"]["fallback"] is False
    assert duck["metadata"]["missing_lead_in"] is False
    assert duck["metadata"]["music_gain_keys"] > 0
    push = _step(interview, "rhythm.still_push_pull", "push")
    assert push["metadata"]["key_count"] == 6
    assert push["metadata"]["fallback"] is False
    bilingual = _step(interview, "captions.bilingual", "bilingual")
    assert bilingual["metadata"]["missing_translations"] == []
    assert bilingual["metadata"]["cue_count"] == 6
    assert _step(interview, "captions.terminology", "terms")["metadata"]["callout_count"] == 1
    assert _step(interview, "captions.word_emphasis", "emphasis")["metadata"]["match_count"] == 1
    assert _step(interview, "captions.speaker_labels", "speakers")["metadata"]["label_count"] == 1
    assert _step(interview, "graphics.opening_title", "title")["metadata"]["fallback"] is False
    assert _step(interview, "graphics.lower_third", "lower")["metadata"]["fallback"] is False

    # Promo: full-coverage beat montage, beat-anchored speed ramp, each
    # transition kind, texture stack, beat lyrics, shortening, mastering and
    # quarter-timeline graphics.
    promo = _full_report(root, "promo")
    promo_project = _project(root, "promo")
    promo_sequence = promo_project.sequence("main")
    montage = _step(promo, "rhythm.beat_montage", "montage")
    assert montage["metadata"]["beat_source"] == "inputs"
    assert montage["metadata"]["shot_count"] == 6
    assert montage["metadata"]["track"] == "Montage"
    assert len(montage["metadata"]["clip_ids"]) == 6
    montage_track = next(
        track for track in promo_sequence.tracks if track.id == "Montage"
    )
    assert len(montage_track.clips) == 7
    ramp = _step(promo, "motion.ramp", "ramp")
    assert ramp["metadata"]["mode"] == "output_length"
    assert ramp["metadata"]["segment_count"] == 2
    assert ramp["metadata"]["beat_frames"] == [3]
    assert ramp["fallback"] is False
    expected_transition_kinds = {
        "montage-shot-2": "wipe",
        "montage-shot-3": "push",
        "montage-shot-4": "luma",
        "montage-shot-5": "dip",
    }
    for clip_id, kind in expected_transition_kinds.items():
        _track, clip = _clip(promo_project, clip_id)
        assert clip.transition is not None
        assert clip.transition.kind == kind
    _track, shot6 = _clip(promo_project, "montage-shot-6")
    assert shot6.transition is None
    occlusion = _step(promo, "transitions.foreground_occlusion", "occlusion")
    assert occlusion["metadata"]["applied_count"] == 1
    assert occlusion["metadata"]["fallback"] is False
    assert occlusion["metadata"]["clip_ids"] == ["occlusion-occ-1"]
    occlusion_track = next(
        track for track in promo_sequence.tracks if track.id == "Occlusion"
    )
    assert occlusion_track.clips[0].span.start <= 50 < occlusion_track.clips[0].span.end
    for component in ("color.film_contrast", "color.halation", "color.grain"):
        step = _step(promo, component)
        assert step["metadata"]["target_count"] == 7
        assert step["metadata"]["fallback"] is False
    lyrics = _step(promo, "captions.lyrics", "lyrics")
    assert lyrics["metadata"]["line_source"] == "inputs.lines"
    assert lyrics["metadata"]["cue_count"] == 2
    assert lyrics["metadata"]["missing_beats"] is False
    assert _step(promo, "captions.word_emphasis", "emphasis")["metadata"]["match_count"] == 1
    shorten = _step(promo, "audio.shortening", "shorten")
    assert shorten["metadata"]["fallback"] is False
    assert shorten["metadata"]["beat_source"] == "observations"
    assert shorten["metadata"]["output_length_frames"] == 45
    assert shorten["metadata"]["removed_frames"] == 15
    music_track = next(
        track for track in promo_sequence.tracks if track.id == "music"
    )
    assert sum(clip.span.length for clip in music_track.clips) == 45
    assert any(clip.id.endswith(".cut1") for clip in music_track.clips)
    master = _step(promo, "audio.mastering", "master")
    assert master["metadata"]["fallback"] is False
    assert promo_sequence.lufs == -18.0
    assert promo_sequence.master.gain_db == -1.0
    assert promo_sequence.master.compress is True
    assert promo_sequence.master.limit is True
    assert tuple(promo_sequence.master.eq) == (0.5, 1.5, 0.5)
    counter = _step(promo, "graphics.data_counter", "energy")
    assert len(counter["metadata"]["step_spans"]) == 4
    assert len(counter["metadata"]["texts"]) == 4
    assert counter["metadata"]["texts"][0] == "0%"
    assert _step(promo, "graphics.chapter_card", "chapter")["metadata"]["fallback"] is False
    credits = _step(promo, "graphics.rolling_credits", "credits")
    assert credits["metadata"]["line_count"] == 3
    assert credits["metadata"]["fallback"] is False

    # Lecture: presenter inset plus border track, local mask, slide tone, audio
    # processing, bilingual caption helpers and safe margins after reset.
    lecture = _full_report(root, "lecture")
    lecture_project = _project(root, "lecture")
    lecture_sequence = lecture_project.sequence("main")
    inset = _step(lecture, "multiview.presenter_inset", "inset")
    assert inset["metadata"]["mode"] == "transform"
    assert inset["metadata"]["fallback"] is False
    _presenter_track, presenter = _clip(lecture_project, "presenter")
    assert presenter.picture.corners is not None
    assert presenter.picture.mask is not None
    assert presenter.picture.grade.exposure != 0.0
    assert any(
        clip.id == "inset-border-clip"
        for track in lecture_sequence.tracks
        if track.id == "InsetBorder"
        for clip in track.clips
    )
    lecture_backlit = _step(lecture, "color.backlit_face", "backlit")
    assert lecture_backlit["metadata"]["method"] == "local_mask"
    assert lecture_backlit["metadata"]["mask_created"] is True
    slide_step = _step(lecture, "color.film_contrast", "slide_contrast")
    assert slide_step["metadata"]["target_count"] == 1
    _slide_track, slide = _clip(lecture_project, "slide")
    assert slide.picture.grade.curve
    lecture_leveling = _step(lecture, "audio.leveling", "leveling")
    assert lecture_leveling["metadata"]["level_source_mode"] == "inputs"
    assert lecture_leveling["metadata"]["applied_count"] == 1
    assert lecture_leveling["metadata"]["fallback"] is False
    lecture_bilingual = _step(lecture, "captions.bilingual", "bilingual")
    assert lecture_bilingual["metadata"]["missing_translations"] == []
    assert lecture_bilingual["metadata"]["cue_count"] == 6
    assert _step(lecture, "captions.terminology", "terms")["metadata"]["callout_count"] == 1
    assert _step(lecture, "captions.word_emphasis", "emphasis")["metadata"]["match_count"] == 1
    assert _step(lecture, "captions.speaker_labels", "speakers")["metadata"]["label_count"] == 3
    safety_apply = _step(lecture, "captions.vertical_safe", "safety", "apply")
    assert safety_apply["metadata"]["orientation"] == "landscape"
    assert safety_apply["metadata"]["margin"] == 18
    assert safety_apply["metadata"]["fallback"] is False
    assert _style(lecture_project, "LecturePrimary").margin == 22
    assert _style(lecture_project, "LectureSecondary").color == "#FFD166"
    assert _step(lecture, "graphics.chapter_card", "chapter")["metadata"]["fallback"] is False
    assert _step(lecture, "graphics.opening_title", "title")["metadata"]["fallback"] is False

    # Research: side-by-side layout, matched-aspect magnifier, labelled
    # synthetic data overlay, neutral grades, audio processing and captions.
    research = _full_report(root, "research")
    research_project = _project(root, "research")
    research_sequence = research_project.sequence("main")
    sbs = _step(research, "multiview.side_by_side", "sbs")
    assert sbs["metadata"]["clip_ids"] == ["reference", "treatment"]
    assert sbs["metadata"]["fallback"] is False
    for clip_id in ("reference", "treatment"):
        _track_id, clip = _clip(research_project, clip_id)
        assert clip.picture.corners is not None
        assert clip.picture.crop is not None
    _reference_track, reference = _clip(research_project, "reference")
    _treatment_track, treatment = _clip(research_project, "treatment")
    assert reference.picture.grade == treatment.picture.grade
    assert reference.picture.grade.exposure == 0.0
    assert reference.picture.grade.contrast == 1.0
    assert reference.picture.grade.saturation == 1.0
    detail = _step(research, "multiview.detail_magnifier", "detail")
    assert detail["metadata"]["mode"] == "overlay"
    assert detail["metadata"]["region"] == [0.15, 0.20, 0.24, 0.18]
    assert detail["metadata"]["box"] == [0.03, 0.06, 0.24, 0.18]
    assert detail["metadata"]["fallback"] is False
    assert any(
        track.id == "DetailMagnifier" and track.clips[0].id == "detail-detail"
        for track in research_sequence.tracks
    )
    data = _step(research, "multiview.data_overlay", "data")
    assert data["metadata"]["fallback"] is False
    assert data["metadata"]["event_count"] == 3
    assert data["metadata"]["readout_count"] == 3
    assert len(data["metadata"]["clip_ids"]) == 3
    data_track = next(
        track for track in research_sequence.tracks if track.id == "DataOverlay"
    )
    assert len(data_track.clips) == 3
    research_leveling = _step(research, "audio.leveling", "leveling")
    assert research_leveling["metadata"]["level_source_mode"] == "inputs"
    assert research_leveling["metadata"]["applied_count"] == 1
    assert research_leveling["metadata"]["fallback"] is False
    research_bilingual = _step(research, "captions.bilingual", "bilingual")
    assert research_bilingual["metadata"]["missing_translations"] == []
    assert research_bilingual["metadata"]["cue_count"] == 6
    assert _step(research, "captions.terminology", "terms")["metadata"]["callout_count"] == 1
    assert _step(research, "captions.word_emphasis", "emphasis")["metadata"]["match_count"] == 2
    research_speakers = _step(research, "captions.speaker_labels", "speakers")
    assert research_speakers["metadata"]["label_count"] == 2
    assert research_speakers["metadata"]["turn_count"] == 2
    assert _step(research, "graphics.opening_title", "title")["metadata"]["fallback"] is False
    assert _step(research, "graphics.lower_third", "lower")["metadata"]["fallback"] is False


def test_cli_smoke_no_render_overwrite_and_determinism(tmp_path, capsys):
    import deliver_briefs

    root = tmp_path / "cli"
    assert (
        deliver_briefs.main(
            [str(root), "--seconds", "2", "--only", "promo", "--no-render"]
        )
        == 0
    )
    first_output = capsys.readouterr().out
    first = json.loads(first_output)
    assert first["kind"] == "synthetic"
    assert first["label"] == "synthetic"
    assert set(first["briefs"]) == {"promo"}
    promo = first["briefs"]["promo"]
    assert promo["render"]["rendered"] is False
    assert promo["render"]["preview"] is False
    assert promo["render"]["path"] is None
    assert promo["render"]["frames"] == 0
    assert promo["render"]["reason"] == "--no-render"
    assert "preview.mp4" not in promo["files"]
    folder = root / "promo"
    assert (folder / "project.osc.json").is_file()
    assert (folder / "STUDIO.md").is_file()
    assert (folder / "report.json").is_file()
    assert (folder / "selection.json").is_file()
    assert not (folder / "preview.mp4").exists()
    selection = json.loads((folder / "selection.json").read_text())
    assert selection["render"]["rendered"] is False
    assert json.loads((root / "deliveries.report.json").read_text()) == first
    full = json.loads((folder / "report.json").read_text())
    assert full["render"]["path"] is None
    assert full["kind"] == "synthetic"
    project = Store(folder / "project.osc.json").load()
    assert project.revision == promo["revisions"]["final"]

    with pytest.raises(FileExistsError):
        deliver_briefs.main(
            [str(root), "--seconds", "2", "--only", "promo", "--no-render"]
        )

    assert (
        deliver_briefs.main(
            [
                str(root),
                "--seconds",
                "2",
                "--only",
                "promo",
                "--no-render",
                "--overwrite",
            ]
        )
        == 0
    )
    second_output = capsys.readouterr().out
    assert json.loads(second_output) == first
    assert Store(folder / "project.osc.json").load().revision == promo["revisions"]["final"]

    fresh = tmp_path / "cli-fresh"
    assert (
        deliver_briefs.main(
            [str(fresh), "--seconds", "2", "--only", "promo", "--no-render"]
        )
        == 0
    )
    third_output = capsys.readouterr().out
    assert json.loads(third_output) == first
    assert not (fresh / "promo" / "preview.mp4").exists()
