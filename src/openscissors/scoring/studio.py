"""Public sound design operations shared by the CLI and MCP."""

import os
import tempfile
from pathlib import Path

from .audio_io import write_audio_file
from .foley import EFFECTS, synth_effect
from .midi import export_midi_file
from .render import build_render_plan, render_plan_audio
from .styles import STYLES, style_score
from .voiceover import PROFILES, process_voice


def catalog():
    return {
        "styles": STYLES,
        "effects": EFFECTS,
        "voice_profiles": PROFILES,
        "skills": [f"score-{slug}" for slug in STYLES] + ["sound-design", "voice-direction"],
    }


def write_cue(style, out: Path, *, bars=8, bpm=None, seed=0):
    """Publish a complete editable take to a fresh directory."""
    if out.exists() or out.is_symlink():
        raise FileExistsError(f"Choose a new cue directory: {out}")
    score, performance = style_score(style, bars, bpm, seed)
    plan = build_render_plan(score, performance, sample_rate=48000)
    audio = render_plan_audio(plan, seed=seed).master
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as staging:
        bundle = Path(staging) / "take"
        bundle.mkdir()
        for name, obj in (("score", score), ("performance", performance)):
            (bundle / f"{name}.json").write_text(obj.model_dump_json(indent=2), encoding="utf8")
        loss = export_midi_file(bundle / "cue.mid", score, performance)
        checksum, _ = write_audio_file(bundle / "cue.wav", audio, sample_rate=48000)
        (bundle / "midi-loss.json").write_text(loss.model_dump_json(indent=2), encoding="utf8")
        bundle.rename(out)
    return dict(
        style=style,
        bars=bars,
        bpm=bpm or STYLES[style]["bpm"],
        seed=seed,
        directory=str(out),
        samples=len(audio),
        sample_rate=48000,
        checksum=checksum,
    )


def write_effect(effect, output: Path, *, seconds=None, seed=0, overwrite=False):
    if output.suffix.lower() != ".wav" or output.is_symlink():
        raise ValueError("Choose a regular WAV output path")
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    audio = synth_effect(effect, seconds, seed)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        staged = Path(work) / "effect.wav"
        checksum, size = write_audio_file(staged, audio, sample_rate=48000)
        if overwrite:
            os.replace(staged, output)
        else:
            os.link(staged, output)
    return dict(
        effect=effect,
        output=str(output),
        samples=len(audio),
        sample_rate=48000,
        checksum=checksum,
        bytes=size,
        seed=seed,
    )


def register(sub):
    sub.add_parser("palette", help="List local styles, effects and voice profiles")
    style = sub.add_parser("style", help="Compose a fresh editable cue and bounce its mix")
    style.add_argument("style", choices=sorted(STYLES))
    style.add_argument("--bars", type=int, default=8)
    style.add_argument("--bpm", type=int)
    style.add_argument("--seed", type=int, default=0)
    style.add_argument("--out", type=Path, required=True)
    effect = sub.add_parser("sfx", help="Synthesize a stereo sound effect")
    effect.add_argument("effect", choices=sorted(EFFECTS))
    effect.add_argument("--seconds", type=float)
    effect.add_argument("--seed", type=int, default=0)
    voice = sub.add_parser("voice", help="Condition a recorded take without trimming pauses")
    voice.add_argument("source", type=Path)
    voice.add_argument("--profile", choices=sorted(PROFILES), default="narration")
    for command in (effect, voice):
        command.add_argument("--out", type=Path, required=True)
        command.add_argument("--overwrite", action="store_true")
    dub = sub.add_parser("dub", help="Assemble a timecoded sheet of local WAV takes")
    dub.add_argument("sheet", type=Path)
    dub.add_argument("--out", type=Path, required=True)


def execute(args):
    match args.scoring_action:
        case "palette":
            return catalog()
        case "style":
            return write_cue(args.style, args.out, bars=args.bars, bpm=args.bpm, seed=args.seed)
        case "sfx":
            return write_effect(
                args.effect,
                args.out,
                seconds=args.seconds,
                seed=args.seed,
                overwrite=args.overwrite,
            )
        case "voice":
            return process_voice(args.source, args.out, args.profile, overwrite=args.overwrite)
        case "dub":
            from .dubbing import assemble_dub

            return assemble_dub(args.sheet, args.out)
        case _:
            raise ValueError("Unknown studio action")
