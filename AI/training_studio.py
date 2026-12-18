#!/usr/bin/env python3
"""A small, local training studio for the snooker neural networks.

Run it with the system Python (it uses only the standard library):

    python3 AI/training_studio.py

It opens a page in your browser. From there you choose what to train, how much data the Hard/Exact teacher
should generate, the model's size, and the session folder; press Run and watch the log. A "Full run" does
the export, the training, the Core ML conversion and a test frame in order.

The training itself needs `torch` and `coremltools`. Point the *Python for training* field at the interpreter
that has them; the "Check" button says whether it does. The engine (the Snooker binary) is only used to
generate data and to play the test frame.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from prune_runtime import prune_session

ROOT = Path(__file__).resolve().parent.parent
PORT = 8765
TRAINING_TASKS = {"train_shot", "train_candidate", "train_decider",
                  "full_shot", "full_candidate", "full_decider", "full_exact", "full_exact_ppo",
                  "shooter_ppo", "shooter_ppo_drills", "shooter_spin_ppo_drills", "seed_shooter_aim",
                  "full_throat",
                  "convert_candidate", "evolve_win", "evolve_break", "evolve_accuracy",
                  "match_versions"}
EVOLUTION_TASKS = {"evolve_win", "evolve_break", "evolve_accuracy"}
PACKAGE_CACHE: dict[str, bool] = {}
ARCHITECTURE = "relational-position-v3.1"


@dataclass
class Job:
    """One run of the studio: the commands being executed and what they said."""
    running: bool = False
    finished: bool = False
    cancelled: bool = False
    returncode: int | None = None
    lines: list[str] = field(default_factory=list)
    started: float = 0.0
    stage: str = ""
    session: Path | None = None
    process: subprocess.Popen | None = None
    command: list[str] = field(default_factory=list)
    log_path: Path | None = None


JOB = Job()
LOCK = threading.Lock()
CURRENT: dict = {"task": "", "config": {}}


def say(text: str) -> None:
    with LOCK:
        JOB.lines.append(text)
        del JOB.lines[:-4000]
        if JOB.log_path:
            try:
                with JOB.log_path.open("a", encoding="utf-8") as log:
                    log.write(text + "\n")
            except OSError:
                pass


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "", name).strip().replace(" ", "-")
    return cleaned or "session"


def engine_path(config: dict) -> Path:
    given = (config.get("engine") or "").strip()
    if given:
        return Path(given).expanduser()
    return ROOT / "build" / "Snooker.app" / "Contents" / "MacOS" / "Snooker"


def python_path(config: dict) -> str:
    given = (config.get("python") or "").strip()
    return given or sys.executable


def find_training_python() -> str:
    """The first Python that looks like a training environment.

    Looking is cheap and does not import torch: the studio's own start must not wait for it. The
    *Check environment* and *Run* buttons do the real import and tell the truth.
    """
    override = os.environ.get("SNOOKER_PYTHON", "").strip()
    candidates = [override,
                  str(ROOT / "AI" / ".venv" / "bin" / "python"),
                  "/private/tmp/snooker-ai/venv/bin/python"]
    for candidate in candidates:
        if candidate and Path(candidate).exists() and supported_python(candidate):
            return candidate
    return compatible_interpreter()


def python_minor(python: str) -> int:
    """The interpreter's minor version, or 99 when it cannot even be run."""
    try:
        result = subprocess.run([python, "-c", "import sys; print(sys.version_info[1])"],
                                capture_output=True, text=True, timeout=30)
        return int(result.stdout.strip())
    except Exception:  # noqa: BLE001
        return 99


def supported_python(python: str) -> bool:
    """Core ML conversion needs coremltools' native extension, which does not exist for 3.14 yet."""
    return python_minor(python) <= 13


def compatible_interpreter() -> str:
    """The newest interpreter on this Mac that Core ML conversion supports."""
    for name in ("/opt/homebrew/bin/python3.13", "/usr/local/bin/python3.13",
                 "/opt/homebrew/bin/python3.12", "/usr/local/bin/python3.12",
                 "/opt/homebrew/bin/python3.11", "/usr/local/bin/python3.11",
                 "python3.13", "python3.12", "python3.11", "python3.10"):
        found = name if Path(name).exists() else shutil.which(name)
        if found and Path(found).exists() and supported_python(found):
            return found
    return sys.executable


def has_training_packages(python: str) -> bool:
    if python in PACKAGE_CACHE:
        return PACKAGE_CACHE[python]
    if not Path(python).exists():
        PACKAGE_CACHE[python] = False
        return False
    try:
        # Import is not enough: coremltools can import on a Python it has no native extension for and then
        # fail at the first conversion ("BlobWriter not loaded"). The smoke test converts a tiny model.
        result = subprocess.run([python, "-c",
                                 "import torch, coremltools as ct;"
                                 "m = torch.jit.trace(torch.nn.Conv1d(4, 2, 1), torch.zeros(1, 4, 1));"
                                 "ct.convert(m, inputs=[ct.TensorType(name='x', shape=(1, 4, 1))],"
                                 " outputs=[ct.TensorType(name='y')], convert_to='mlprogram')"],
                                capture_output=True, timeout=240)
        ok = result.returncode == 0
    except Exception:  # noqa: BLE001
        ok = False
    PACKAGE_CACHE[python] = ok
    return ok


def session_dir(config: dict) -> Path:
    base = Path((config.get("sessions") or "").strip() or ROOT / "AI" / "Sessions").expanduser()
    return base / safe_name(config.get("session") or "session")


def teacher_flags(config: dict) -> list[str]:
    teacher = config.get("teacher", "hard")
    flags = {"hard": "--hard", "exact": "--exact", "medium": "--medium", "easy": "--easy"}.get(
        teacher, "--hard")
    result = [flags, "--frames", str(int(config.get("frames", 12))),
              "--reds", str(int(config.get("reds", 10))),
              "--seed", str(int(config.get("seed", 1)))]
    if config.get("aimSweep"):
        result.append("--aim-sweep")
    if config.get("lineTuning"):
        result.append("--line-tuning")
    return result


def training_flags(config: dict, kind: str) -> list[str]:
    keys = {
        "decider": ("deciderHidden", 512),
        "candidate": ("modelHidden", 1024),
        "shot": ("modelHidden", 1024),
        "shooter": ("shooterHidden", 512),
    }
    key, default = keys[kind]
    hidden = int(config.get(key, config.get("hidden", default)))
    return ["--epochs", str(int(config.get("epochs", 200))),
            "--hidden", str(hidden),
            "--batch", str(int(config.get("batch", 64))),
            "--lr", str(float(config.get("lr", 0.001))),
            "--weight-decay", str(float(config.get("weightDecay", 0.0001))),
            "--seed", str(int(config.get("seed", 1)))]


def retention_settings(config: dict) -> tuple[int, int, int]:
    return (
        max(1, int(config.get("keepPpoRollouts", 2))),
        max(1, int(config.get("keepGenerations", 2))),
        max(64 * 1024, int(float(config.get("maxLogMB", 8)) * 1024 * 1024)),
    )


def prune_stage(folder: Path, python: str, config: dict) -> tuple[str, list[str]]:
    ppo, generations, log_bytes = retention_settings(config)
    return (
        "Pruning stale runtime files",
        [python, str(ROOT / "AI" / "prune_runtime.py"), "--session", str(folder),
         "--keep-ppo", str(ppo), "--keep-generations", str(generations),
         "--max-log-mib", str(log_bytes / 1024 / 1024)],
    )


def stages_for(task: str, config: dict) -> list[tuple[str, list[str]]]:
    if task == "match_versions":
        first = (config.get("versionA") or "").strip()
        second = (config.get("versionB") or "").strip()
        if not first or not second:
            raise SystemExit("choose two versions to play against each other")
        report = session_dir(config) / "version-match.json"
        command = [str(engine_path(config)), "--ai-match-versions",
                   str(VERSIONS / first), str(VERSIONS / second),
                   "--frames", str(max(1, int(config.get("matchFrames", 3)))),
                   "--reds", str(int(config.get("reds", 10))),
                   "--seed", str(int(config.get("seed", 1))),
                   "--selfplay-error", str(max(0.0, float(config.get("matchAimSigma", 0.03)))),
                   "--report", str(report)]
        return [("Playing version against version", command)]
    """The commands a task runs, in order. Each is (name, argv)."""
    engine = str(engine_path(config))
    python = python_path(config)
    folder = session_dir(config)
    dataset = folder / "training.bin"
    # `Model` chooses geometry and the cue-ball target; `Shooter` turns that into stroke controls; `Decider`
    # makes every other decision.
    model = folder / "Model.mlpackage"
    compiled = folder / "Model.mlmodelc"
    shooter_model = folder / "Shooter.mlpackage"
    shooter_compiled = folder / "Shooter.mlmodelc"
    decider_model = folder / "Decider.mlpackage"
    decider_compiled = folder / "Decider.mlmodelc"
    teacher = teacher_flags(config)
    decider_training = training_flags(config, "decider")
    model_training = training_flags(config, "candidate")
    shooter_training = training_flags(config, "shooter")
    shot_training = training_flags(config, "shot")

    def with_init(command: list[str], kind: str) -> list[str]:
        path = init_weights(config, kind)
        return command + (["--init", str(path)] if path else [])

    export_candidates = [engine, "--ai-export-candidates", str(dataset)] + teacher
    export_shots = [engine, "--ai-export-policy", str(dataset)] + teacher
    export_all = [engine, "--ai-export-all", str(dataset)] + teacher
    train_candidate = with_init([python, str(ROOT / "AI" / "train_candidate_net.py"), str(dataset),
                                 str(model)] + model_training, "candidate")
    train_shooter = with_init([python, str(ROOT / "AI" / "train_shooter_net.py"), str(dataset),
                               str(shooter_model)] + shooter_training, "shooter")
    train_shot = with_init([python, str(ROOT / "AI" / "train_policy_net.py"), str(dataset),
                            str(model)] + shot_training, "shot")
    train_decider = with_init([python, str(ROOT / "AI" / "train_decider_net.py"), str(dataset),
                               str(decider_model)] + decider_training, "decider")
    compile_model = ["xcrun", "coremlcompiler", "compile", str(model), str(folder)]
    compile_shooter = ["xcrun", "coremlcompiler", "compile", str(shooter_model), str(folder)]
    compile_decider = ["xcrun", "coremlcompiler", "compile", str(decider_model), str(folder)]
    make_session = [("Creating the session folder", ["/bin/mkdir", "-p", str(folder)])]
    play = [engine, "--ai-play", "1", "--allow-trouble"]
    if config.get("teacher") == "exact":
        play.append("--exact")
    else:
        play.append("--hard")
    if task in ("full_candidate", "train_candidate", "play_candidate"):
        play += ["--candidate-policy", str(compiled), "--shooter", str(shooter_compiled)]
    if task == "full_shot":
        # The shot-only network: the flat position in, the whole stroke out. `--policy`, not
        # `--candidate-policy` — otherwise the test frame would quietly be the search.
        play += ["--policy", str(compiled)]
    if task == "full_decider":
        play += ["--decider", str(decider_compiled)]
    if task == "full_exact":
        # Both are compiled earlier in this same run, so the paths are the ones the test frame will use.
        # Exact is forced: the models were taught by a teacher with no aim error, and the frame is played
        # with the same cue action.
        play = [engine, "--ai-play", "1", "--allow-trouble", "--exact",
                "--decider", str(folder / "Decider.mlmodelc"),
                "--candidate-policy", str(compiled), "--shooter", str(shooter_compiled)]

    if task == "export_shot":
        return [("Exporting shots", export_shots)]
    if task == "export_candidate":
        return [("Exporting candidate rows", export_candidates)]
    if task == "export_all":
        return [("Exporting every decision", export_all)]
    if task == "train_shot":
        return [("Training the shot policy", train_shot)]
    if task == "train_candidate":
        return [("Training Model", train_candidate), ("Training Shooter", train_shooter)]
    if task == "train_decider":
        return [("Training the all-decisions policy", train_decider)]
    if task == "play_candidate":
        return [("A test frame", play)]
    if task == "full_shot":
        return make_session + [("Exporting shots", export_shots), ("Training the shot policy", train_shot),
                ("Compiling the model", compile_model), ("A test frame", play)]
    if task == "full_candidate":
        return make_session + [("Exporting candidate rows", export_candidates),
                ("Training Model", train_candidate), ("Training Shooter", train_shooter),
                ("Compiling Model", compile_model), ("Compiling Shooter", compile_shooter),
                ("A test frame", play)]
    if task == "full_decider":
        return make_session + [("Exporting every decision", export_all),
                ("Training the all-decisions policy", train_decider),
                ("Compiling the decisions model", compile_decider), ("A test frame", play)]
    if task == "full_exact":
        # The exact network the ESC menu uses: Decider, Model and Shooter, trained
        # on the clean Exact teacher.
        decider_dataset = folder / "decisions.bin"
        decider_train = with_init([python, str(ROOT / "AI" / "train_decider_net.py"),
                                   str(decider_dataset), str(decider_model)]
                                  + decider_training, "decider")
        clean_teacher = ["--exact", "--frames", str(int(config.get("frames", 12))),
                         "--reds", str(int(config.get("reds", 10))),
                         "--seed", str(int(config.get("seed", 1)))]
        if config.get("aimSweep"):
            clean_teacher.append("--aim-sweep")
        stages = make_session + [("Exporting the decisions", [engine, "--ai-export-all",
                                             str(decider_dataset)] + clean_teacher),
                ("Exporting the candidate rows",
                 [engine, "--ai-export-candidates", str(dataset)] + clean_teacher),
                ("Training the all-decisions hands", decider_train),
                ("Training Model", train_candidate),
                ("Training Shooter", train_shooter),
                ("Compiling Model", compile_model),
                ("Compiling Shooter", compile_shooter),
                ("Compiling the decisions model", compile_decider),
                ("A test frame", play)]
        # A successful run is saved as a version; which one the game plays is the player's choice, made in
        # the Versions panel.
        return stages
    if task == "full_exact_ppo":
        return ppo_exact_stages(folder, engine, python, config)
    if task == "shooter_ppo":
        return shooter_ppo_stages(folder, engine, python, config)
    if task == "shooter_ppo_drills":
        return shooter_drill_ppo_stages(folder, engine, python, config, spin_rich=False)
    if task == "shooter_spin_ppo_drills":
        return shooter_drill_ppo_stages(folder, engine, python, config, spin_rich=True)
    if task == "seed_shooter_aim":
        return geometry_seeded_shooter_stages(folder, python, config)
    if task == "measure_version":
        return measure_version_stages(folder, engine, python, config)
    if task == "full_throat":
        # A focused Model+Shooter pair: the Exact search is the teacher, and every frame puts the target
        # ball in a pocket's throat or on a jaw.
        throat_teacher = ["--exact", "--throat-positions", "--frames",
                          str(int(config.get("frames", 240))), "--reds", "1",
                          "--seed", str(int(config.get("seed", 1)))]
        if config.get("aimSweep", True):
            throat_teacher.append("--aim-sweep")
        throat_train = with_init(
            [python, str(ROOT / "AI" / "train_candidate_net.py"),
             str(folder / "throat-training.bin"), str(model)] + model_training, "candidate")
        throat_shooter = with_init(
            [python, str(ROOT / "AI" / "train_shooter_net.py"),
             str(folder / "throat-training.bin"), str(shooter_model)] + shooter_training, "shooter")
        throat_play = [engine, "--ai-play", "1", "--allow-trouble", "--exact",
                       "--candidate-policy", str(compiled), "--shooter", str(shooter_compiled)]
        return make_session + [
            ("Exporting throat candidate rows",
             [engine, "--ai-export-candidates", str(folder / "throat-training.bin")]
             + throat_teacher),
            ("Training throat Model", throat_train),
            ("Training throat Shooter", throat_shooter),
            ("Compiling throat Model", compile_model),
            ("Compiling throat Shooter", compile_shooter),
            ("A test frame with the throat networks", throat_play),
        ]
    if task == "deploy":
        stages = deploy_stages(folder)
        if len(stages) == 1:
            raise SystemExit("this session has no compiled models to deploy — run a full training first")
        return stages
    if task == "setup_python":
        venv = ROOT / "AI" / ".venv"
        return [("Creating the training environment",
                 [compatible_interpreter(), "-m", "venv", "--clear", str(venv)]),
                ("Installing torch and coremltools",
                 [str(venv / "bin" / "pip"), "install", "--upgrade", "torch", "coremltools"])]
    if task == "convert_candidate":
        # The weights are already in training.bin.pt; this only re-runs the Core ML conversion, which is
        # the step a Python 3.14 environment cannot do.
        return [("Converting the saved weights", [python,
                                                  str(ROOT / "AI" / "train_candidate_net.py"),
                                                  str(dataset), str(model), "--convert-only"]),
                ("Compiling the model", compile_model)]
    if task == "selfplay_wins":
        # The network plays itself with the models already in this session; its own decisions are the
        # samples and **who won the frame** is the only weight. Then old and new play each other: a round
        # counts as an improvement only if the new model wins the match.
        bootstrap, decider = self_play_decider(folder)
        candidate = folder / "Model.mlmodelc"
        play_self = [engine, "--ai-selfplay-wins", str(folder / "selfplay.bin"),
                     "--decider", str(decider),
                     "--frames", str(int(config.get("frames", 8))),
                     "--reds", str(int(config.get("reds", 10))),
                     "--seed", str(int(config.get("seed", 1))),
                     "--selfplay-error", str(float(config.get("selfPlayError", 0.03)))]
        if candidate.exists():
            play_self += ["--candidate-policy", str(candidate)]
        keep_old = ["cp", "-R", str(decider), str(folder / "Decider-old.mlmodelc")]
        fine_tune = [python, str(ROOT / "AI" / "train_decider_net.py"),
                     str(folder / "selfplay.bin"), str(folder / "Decider.mlpackage"),
                     "--win-weighted", "--init", str(folder / "Decider.mlpackage.pt")] \
            + decider_training
        compile_decider = ["xcrun", "coremlcompiler", "compile",
                           str(folder / "Decider.mlpackage"), str(folder)]
        stroke = stroke_training_stages(folder, folder / "selfplay-candidates.bin",
                                        "--win-weighted", python, model_training)
        match = [engine, "--ai-match", str(folder / "Decider-old.mlmodelc"), str(decider),
                 "--frames", str(max(2, int(config.get("frames", 8)) // 2)),
                 "--selfplay-error", str(float(config.get("selfPlayError", 0.03))),
                 "--report", str(folder / "old-vs-new.json")]
        if candidate.exists():
            match += ["--candidate-policy", str(candidate)]
        return bootstrap + [("The network plays itself", play_self),
                ("Keeping the old model", keep_old),
                *stroke,
                ("Training on the frames it won", fine_tune),
                ("Compiling the new model", compile_decider),
                ("A match: old against new", match)]
    if task == "selfplay_breaks":
        # The same round, weighted by the **highest break** each side made rather than by who won: an
        # 80 break in a lost frame still teaches the decisions that built it.
        bootstrap, decider = self_play_decider(folder)
        candidate = folder / "Model.mlmodelc"
        play_self = [engine, "--ai-selfplay-wins", str(folder / "breaks.bin"),
                     "--decider", str(decider),
                     "--frames", str(int(config.get("frames", 8))),
                     "--reds", str(int(config.get("reds", 10))),
                     "--seed", str(int(config.get("seed", 1))),
                     "--selfplay-error", str(float(config.get("selfPlayError", 0.03)))]
        if candidate.exists():
            play_self += ["--candidate-policy", str(candidate)]
        keep_old = ["cp", "-R", str(decider), str(folder / "Decider-old.mlmodelc")]
        fine_tune = [python, str(ROOT / "AI" / "train_decider_net.py"),
                     str(folder / "breaks.bin"), str(folder / "Decider.mlpackage"),
                     "--break-weighted", "--init", str(folder / "Decider.mlpackage.pt")] \
            + decider_training
        compile_decider = ["xcrun", "coremlcompiler", "compile",
                           str(folder / "Decider.mlpackage"), str(folder)]
        stroke = stroke_training_stages(folder, folder / "breaks-candidates.bin",
                                        "--break-weighted", python, model_training)
        match = [engine, "--ai-match", str(folder / "Decider-old.mlmodelc"), str(decider),
                 "--frames", str(max(2, int(config.get("frames", 8)) // 2)),
                 "--selfplay-error", str(float(config.get("selfPlayError", 0.03))),
                 "--report", str(folder / "old-vs-new.json")]
        if candidate.exists():
            match += ["--candidate-policy", str(candidate)]
        return bootstrap + [("The network plays itself", play_self),
                ("Keeping the old model", keep_old),
                *stroke,
                ("Training on the frames with the highest breaks", fine_tune),
                ("Compiling the new model", compile_decider),
                ("A match: old against new", match)]
    if task in EVOLUTION_TASKS:
        return evolution_stages(task, config)
    if task == "save_version":
        return []
    raise SystemExit(f"unknown task {task}")


def shooter_ppo_stages(folder: Path, engine: str, python: str,
                       config: dict) -> list[tuple[str, list[str]]]:
    """PPO-tune Shooter only while Decider and Model stay frozen."""
    version_id = (config.get("initVersion") or "").strip()
    if not version_id:
        raise SystemExit("Shooter PPO starts from a complete architecture-v3.1 version")
    source = VERSIONS / version_id
    if not version_compatible(source):
        raise SystemExit(f"{version_id} is not a compatible Shooter PPO base")
    stages: list[tuple[str, list[str]]] = [
        ("Creating the Shooter PPO session", ["/bin/mkdir", "-p", str(folder)]),
    ]
    for name in ("Decider", "Model", "Shooter"):
        for suffix in (".mlmodelc", ".mlpackage"):
            stages.append((f"Copying the base {name}",
                           ["/bin/rm", "-rf", str(folder / f"{name}{suffix}")]))
            if (source / f"{name}{suffix}").exists():
                stages.append((f"Copying the base {name}",
                               ["/bin/cp", "-R", str(source / f"{name}{suffix}"),
                                str(folder / f"{name}{suffix}")]))
        stages.append((f"Copying the base {name} weights",
                       ["/bin/cp", str(source / f"{name}.mlpackage.pt"),
                        str(folder / f"{name}.mlpackage.pt")]))

    iterations = max(1, int(config.get("ppoIterations", 64)))
    frames = max(1, int(config.get("ppoFrames", 9)))
    reds = max(1, min(15, int(config.get("reds", 15))))
    seed = int(config.get("seed", 1))
    aim_sigma = max(0.0, float(config.get("ppoAimSigma", 0.03)))
    batch = max(1, int(config.get("ppoBatch", 64)))
    epochs = max(1, int(config.get("ppoEpochs", 1)))
    critic_epochs = max(1, int(config.get("ppoCriticEpochs", 8)))
    critic_lr = max(0.0, float(config.get("ppoCriticLr", 0.001)))
    clip = max(0.0, float(config.get("ppoClip", 0.1)))
    target_kl = max(0.0001, float(config.get("ppoTargetKL", 0.02)))
    gamma = min(1.0, max(0.0, float(config.get("ppoGamma", 0.95))))
    gae_lambda = min(1.0, max(0.0, float(config.get("ppoLambda", 0.95))))
    lr = max(0.0, float(config.get("ppoLr", 1e-5)))
    ppo_dir = folder / "PPO"
    stages.append(("Creating the PPO data folder", ["/bin/mkdir", "-p", str(ppo_dir)]))
    for iteration in range(iterations):
        rollout = ppo_dir / f"rollout-{iteration + 1:03d}.bin"
        stages.append((
            f"Shooter PPO {iteration + 1}/{iterations}: collecting Exact-opponent transitions",
            [engine, "--ai-export-ppo", str(rollout), "--exact",
             "--frames", str(frames), "--reds", str(reds),
             "--seed", str(seed + iteration * 1009),
             "--selfplay-error", str(aim_sigma),
             "--decider", str(folder / "Decider.mlmodelc"),
             "--candidate-policy", str(folder / "Model.mlmodelc"),
             "--shooter", str(folder / "Shooter.mlmodelc")]))
        stages.append((
            f"Shooter PPO {iteration + 1}/{iterations}: updating Shooter",
            [python, str(ROOT / "AI" / "train_ppo_shooter.py"), str(rollout),
             str(folder / "Shooter.mlpackage"),
             "--init", str(folder / "Shooter.mlpackage.pt"),
             "--critic", str(folder / "Shooter-PPO-Critic.pt"),
             "--epochs", str(epochs), "--critic-epochs", str(critic_epochs),
             "--batch", str(batch), "--lr", str(lr), "--critic-lr", str(critic_lr),
             "--clip", str(clip),
             "--target-kl", str(target_kl),
             "--gamma", str(gamma), "--lambda", str(gae_lambda),
             "--seed", str(seed + iteration)]))
        stages.append((
            f"Shooter PPO {iteration + 1}/{iterations}: compiling Shooter",
            ["xcrun", "coremlcompiler", "compile",
             str(folder / "Shooter.mlpackage"), str(folder)]))
        stages.append(prune_stage(folder, python, config))
    stages.append((
        "Measuring Shooter PPO against Exact",
        [engine, "--ai-export-ppo", str(ppo_dir / "evaluation.bin"), "--exact",
         "--frames", str(frames), "--reds", str(reds), "--seed", str(seed + 7919),
         "--selfplay-error", str(aim_sigma),
         "--decider", str(folder / "Decider.mlmodelc"),
         "--candidate-policy", str(folder / "Model.mlmodelc"),
         "--shooter", str(folder / "Shooter.mlmodelc")]))
    return stages


def geometry_seeded_shooter_stages(folder: Path, python: str,
                                   config: dict) -> list[tuple[str, list[str]]]:
    """Copy a complete base and reset only the Shooter's learned aim correction.

    The result is a complete version whose Shooter follows the selected geometry angle exactly at the
    initial point. It is a starting point for further training, not a training run of its own.
    """
    version_id = (config.get("initVersion") or "").strip()
    if not version_id:
        raise SystemExit("geometry-aim initialisation starts from a complete architecture-v3.1 version")
    source = VERSIONS / version_id
    if not version_compatible(source):
        raise SystemExit(f"{version_id} is not a compatible Shooter base")
    required = [source / "Decider.mlmodelc", source / "Model.mlmodelc",
                source / "Shooter.mlpackage.pt"]
    missing = [path for path in required if not path.exists()]
    if missing:
        raise SystemExit("the geometry-aim base is incomplete: "
                         + ", ".join(path.name for path in missing))

    stages: list[tuple[str, list[str]]] = [
        ("Creating the geometry-aim session", ["/bin/mkdir", "-p", str(folder)]),
    ]
    for name in ("Decider", "Model"):
        for suffix in (".mlmodelc", ".mlpackage"):
            stages.append((f"Copying the base {name}",
                           ["/bin/rm", "-rf", str(folder / f"{name}{suffix}")]))
            if (source / f"{name}{suffix}").exists():
                stages.append((f"Copying the base {name}",
                               ["/bin/cp", "-R", str(source / f"{name}{suffix}"),
                                str(folder / f"{name}{suffix}")]))
        weights = source / f"{name}.mlpackage.pt"
        if weights.exists():
            stages.append((f"Copying the base {name} weights",
                           ["/bin/cp", str(weights), str(folder / weights.name)]))

    for name in ("Shooter.mlpackage", "Shooter.mlmodelc", "Shooter.mlpackage.pt"):
        stages.append(("Clearing the old Shooter initialisation",
                       ["/bin/rm", "-rf", str(folder / name)]))
    stages += [
        ("Copying the base Shooter weights",
         ["/bin/cp", str(source / "Shooter.mlpackage.pt"),
          str(folder / "Shooter.mlpackage.pt")]),
        ("Resetting the Shooter aim correction to geometry",
         [python, str(ROOT / "AI" / "reset_shooter_aim.py"),
          str(folder / "Shooter.mlpackage.pt"), str(folder / "Shooter.mlpackage")]),
        ("Compiling the geometry-following Shooter",
         ["xcrun", "coremlcompiler", "compile",
          str(folder / "Shooter.mlpackage"), str(folder)]),
    ]
    return stages


def measure_version_stages(folder: Path, engine: str, python: str,
                           config: dict) -> list[tuple[str, list[str]]]:
    """Measure a version's Shooter on a fresh, Exact-labelled positional drill set."""
    version_id = (config.get("initVersion") or "").strip()
    if not version_id:
        raise SystemExit("choose the version to measure under Start from")
    source = VERSIONS / version_id
    shooter = source / "Shooter.mlmodelc"
    if not version_compatible(source) or not shooter.is_dir():
        raise SystemExit(f"{version_id} has no compatible compiled Shooter to measure")

    drills = max(12, int(config.get("measurementDrills", 120)))
    reds = max(1, min(15, int(config.get("reds", 15))))
    seed = int(config.get("measurementSeed", config.get("seed", 1)))
    aim_sigma = max(0.0, float(config.get("measurementAimSigma", 0)))
    drill_path = folder / "measurement-drills.json"
    accuracy_path = folder / "measurement-accuracy.json"
    summary_path = folder / "measurement-summary.json"
    return [
        ("Creating the measurement folder", ["/bin/mkdir", "-p", str(folder)]),
        ("Building independent Exact-labelled drills",
         [engine, "--ai-build-accuracy-drills", str(drill_path),
          "--exact", "--frames", str(drills), "--reds", str(reds),
          "--seed", str(seed), "--drill-split", "validation"]),
        (f"Measuring {version_id}",
         [engine, "--ai-accuracy", str(drill_path),
          "--shooter", str(shooter),
          "--accuracy-error", str(aim_sigma),
          "--report", str(accuracy_path)]),
        ("Summarising potting, rules and positional control",
         [python, str(ROOT / "AI" / "summarize_accuracy.py"),
          str(accuracy_path), "--label", version_id,
          "--output", str(summary_path)]),
    ]


def shooter_drill_ppo_stages(folder: Path, engine: str, python: str,
                             config: dict, spin_rich: bool) -> list[tuple[str, list[str]]]:
    """PPO-tune Shooter on fast, fixed potting drills while Decider and Model stay frozen.

    Most transitions are one-shot drills. A configurable share asks the frozen Model for the geometry and
    cue-ball target instead of using the Exact drill's proposal, keeping the Shooter in the distribution it
    will actually meet. At the configured interval an iteration is a short whole-frame rollout against
    Exact instead, so turn-taking, fouls and the next shot are not completely absent from training.
    """
    version_id = (config.get("initVersion") or "").strip()
    if not version_id:
        raise SystemExit("Shooter drill PPO starts from a complete architecture-v3.1 version")
    source = VERSIONS / version_id
    if not version_compatible(source):
        raise SystemExit(f"{version_id} is not a compatible Shooter drill PPO base")
    required = [source / "Decider.mlmodelc", source / "Model.mlmodelc",
                source / "Shooter.mlmodelc", source / "Shooter.mlpackage.pt"]
    missing = [path for path in required if not path.exists()]
    if missing:
        raise SystemExit("the drill PPO base is incomplete: " + ", ".join(path.name for path in missing))

    stages: list[tuple[str, list[str]]] = [
        ("Creating the drill PPO session", ["/bin/mkdir", "-p", str(folder)]),
    ]
    for name in ("Decider", "Model", "Shooter"):
        for suffix in (".mlmodelc", ".mlpackage"):
            stages.append((f"Copying the base {name}",
                           ["/bin/rm", "-rf", str(folder / f"{name}{suffix}")]))
            if (source / f"{name}{suffix}").exists():
                stages.append((f"Copying the base {name}",
                               ["/bin/cp", "-R", str(source / f"{name}{suffix}"),
                                str(folder / f"{name}{suffix}")]))
        weights = source / f"{name}.mlpackage.pt"
        if weights.exists():
            stages.append((f"Copying the base {name} weights",
                           ["/bin/cp", str(weights), str(folder / weights.name)]))

    iterations = max(1, int(config.get("ppoIterations", 64)))
    drills = max(12, int(config.get("ppoDrills", 240)))
    validation_drills = max(12, int(config.get("ppoValidationDrills", 80)))
    drill_repeats = max(1, int(config.get("ppoDrillRepeats", 1)))
    model_share = min(1.0, max(0.0, float(config.get("ppoDrillModelShare", 20)) / 100))
    full_frame_every = max(1, int(config.get("ppoFullFrameEvery", 5)))
    full_frames = max(1, int(config.get("ppoFrames", 2)))
    reds = max(1, min(15, int(config.get("reds", 15))))
    seed = int(config.get("seed", 1))
    aim_sigma = max(0.0, float(config.get("ppoAimSigma", 0.03)))
    batch = max(1, int(config.get("ppoBatch", 64)))
    epochs = max(1, int(config.get("ppoEpochs", 1)))
    critic_epochs = max(1, int(config.get("ppoCriticEpochs", 8)))
    critic_lr = max(0.0, float(config.get("ppoCriticLr", 0.001)))
    clip = max(0.0, float(config.get("ppoClip", 0.1)))
    target_kl = max(0.0001, float(config.get("ppoTargetKL", 0.02)))
    gamma = min(1.0, max(0.0, float(config.get("ppoGamma", 0.95))))
    gae_lambda = min(1.0, max(0.0, float(config.get("ppoLambda", 0.95))))
    lr = max(0.0, float(config.get("ppoLr", 1e-5)))
    ppo_dir = folder / "PPO"
    train_drills = folder / "ppo-drills.json"
    validation_path = folder / "ppo-validation.json"
    drill_flag = ["--spin-rich-drills"] if spin_rich else []
    mode_name = "spin-rich" if spin_rich else "potting"
    stages += [
        ("Creating the PPO data folder", ["/bin/mkdir", "-p", str(ppo_dir)]),
        (f"Building Shooter {mode_name} PPO drills",
         [engine, "--ai-build-accuracy-drills", str(train_drills),
          "--exact", "--frames", str(drills), "--reds", str(reds),
          "--seed", str(seed), "--drill-split", "train"] + drill_flag),
        (f"Building independent {mode_name} validation drills",
         [engine, "--ai-build-accuracy-drills", str(validation_path),
          "--exact", "--frames", str(validation_drills), "--reds", str(reds),
          "--seed", str(seed + 10007), "--drill-split", "validation"] + drill_flag),
    ]

    for iteration in range(iterations):
        rollout = ppo_dir / f"rollout-{iteration + 1:03d}.bin"
        use_full_frame = (iteration + 1) % full_frame_every == 0
        if use_full_frame:
            stages.append((
                f"Shooter drill PPO {iteration + 1}/{iterations}: full-frame Exact rollout",
                [engine, "--ai-export-ppo", str(rollout), "--exact",
                 "--frames", str(full_frames), "--reds", str(reds),
                 "--seed", str(seed + iteration * 1009),
                 "--selfplay-error", str(aim_sigma),
                 "--decider", str(folder / "Decider.mlmodelc"),
                 "--candidate-policy", str(folder / "Model.mlmodelc"),
                 "--shooter", str(folder / "Shooter.mlmodelc")]))
        else:
            stages.append((
                f"Shooter {mode_name} PPO {iteration + 1}/{iterations}: fixed drills",
                [engine, "--ai-export-ppo-drills", str(rollout),
                 "--ppo-drills", str(train_drills),
                 "--drill-repeats", str(drill_repeats),
                 "--ppo-drill-model-share", str(model_share),
                 "--seed", str(seed + iteration * 1009),
                 "--selfplay-error", str(aim_sigma),
                 "--candidate-policy", str(folder / "Model.mlmodelc"),
                 "--shooter", str(folder / "Shooter.mlmodelc")]))
        stages += [
            (
                f"Shooter {mode_name} PPO {iteration + 1}/{iterations}: updating Shooter",
                [python, str(ROOT / "AI" / "train_ppo_shooter.py"), str(rollout),
                 str(folder / "Shooter.mlpackage"),
                 "--init", str(folder / "Shooter.mlpackage.pt"),
                 "--critic", str(folder / "Shooter-Drill-PPO-Critic.pt"),
                 "--epochs", str(epochs), "--critic-epochs", str(critic_epochs),
                 "--batch", str(batch), "--lr", str(lr), "--critic-lr", str(critic_lr),
                 "--clip", str(clip), "--target-kl", str(target_kl),
                 "--gamma", str(gamma), "--lambda", str(gae_lambda),
                 "--seed", str(seed + iteration)],
            ),
            (
                f"Shooter {mode_name} PPO {iteration + 1}/{iterations}: compiling Shooter",
                ["xcrun", "coremlcompiler", "compile",
                 str(folder / "Shooter.mlpackage"), str(folder)],
            ),
            prune_stage(folder, python, config),
        ]

    stages += [
        ("Measuring the trained Shooter on independent validation drills",
         [engine, "--ai-accuracy", str(validation_path),
          "--shooter", str(folder / "Shooter.mlmodelc"),
          "--accuracy-error", str(aim_sigma),
          "--report", str(ppo_dir / "validation-report.json")]),
        ("Measuring the trained Shooter in full frames against Exact",
         [engine, "--ai-export-ppo", str(ppo_dir / "evaluation.bin"), "--exact",
          "--frames", str(full_frames), "--reds", str(reds), "--seed", str(seed + 7919),
          "--selfplay-error", str(aim_sigma),
          "--decider", str(folder / "Decider.mlmodelc"),
          "--candidate-policy", str(folder / "Model.mlmodelc"),
          "--shooter", str(folder / "Shooter.mlmodelc")]),
    ]
    return stages


def ppo_exact_stages(folder: Path, engine: str, python: str,
                     config: dict) -> list[tuple[str, list[str]]]:
    """Fine-tune a complete Exact network's Model and Shooter with PPO while Exact is the opponent.

    PPO needs a competent starting policy and a complete execution stack. The preset therefore selects the
    latest complete version. Model samples geometry and the cue-ball target; Shooter samples the stroke for
    that request. Decider chooses the rules action but stays fixed. Each iteration collects synchronized
    on-policy trajectories, updates both actors, compiles both, then immediately uses them for the next
    rollout.
    """
    version_id = (config.get("initVersion") or "").strip()
    if not version_id:
        raise SystemExit(
            "PPO boots from a complete architecture-compatible version. Run Full Exact first, "
            "then choose that version under Start from."
        )
    source = VERSIONS / version_id
    if not version_compatible(source):
        raise SystemExit(
            f"{version_id} uses the legacy network architecture and cannot initialize PPO. "
            "Train Full Exact with the current relational/memory architecture first."
        )
    required = []
    for name in ("Decider", "Model", "Shooter"):
        required += [source / f"{name}.mlmodelc", source / f"{name}.mlpackage.pt"]
    missing = [path for path in required if not path.exists()]
    if missing:
        raise SystemExit(
            "PPO needs a complete Decider + Model + Shooter. Choose a complete version under "
            f"“Start from”; missing: {', '.join(path.name for path in missing)}")

    ppo_dir = folder / "PPO"
    stages: list[tuple[str, list[str]]] = [
        ("Creating the PPO session", ["/bin/mkdir", "-p", str(folder)]),
        ("Creating the PPO data folder", ["/bin/mkdir", "-p", str(ppo_dir)]),
    ]
    if source.resolve() != folder.resolve():
        for name in ("Decider", "Model", "Shooter"):
            for suffix in (".mlmodelc", ".mlpackage"):
                stages.append((
                    f"Copying the base {name}",
                    ["/bin/rm", "-rf", str(folder / f"{name}{suffix}")]))
                if (source / f"{name}{suffix}").exists():
                    stages.append((
                        f"Copying the base {name}",
                        ["/bin/cp", "-R", str(source / f"{name}{suffix}"),
                         str(folder / f"{name}{suffix}")]))
            stages += [
                (f"Copying the base {name} weights",
                 ["/bin/cp", str(source / f"{name}.mlpackage.pt"),
                  str(folder / f"{name}.mlpackage.pt")]),
            ]

    iterations = max(1, int(config.get("ppoIterations", 8)))
    frames = max(1, int(config.get("ppoFrames", 12)))
    reds = max(1, min(15, int(config.get("reds", 10))))
    seed = int(config.get("seed", 1))
    aim_sigma = max(0.0, float(config.get("ppoAimSigma", 0.03)))
    batch = max(1, int(config.get("ppoBatch", 64)))
    epochs = max(1, int(config.get("ppoEpochs", 1)))
    critic_epochs = max(1, int(config.get("ppoCriticEpochs", 8)))
    critic_lr = max(0.0, float(config.get("ppoCriticLr", 0.001)))
    clip = max(0.0, float(config.get("ppoClip", 0.1)))
    target_kl = max(0.0001, float(config.get("ppoTargetKL", 0.02)))
    gamma = min(1.0, max(0.0, float(config.get("ppoGamma", 0.95))))
    gae_lambda = min(1.0, max(0.0, float(config.get("ppoLambda", 0.95))))
    lr = max(0.0, float(config.get("ppoLr", 0.00001)))
    for iteration in range(iterations):
        rollout = ppo_dir / f"rollout-{iteration + 1:03d}.bin"
        stages.append((
            f"PPO {iteration + 1}/{iterations}: collecting on-policy transitions against Exact",
            [engine, "--ai-export-ppo", str(rollout), "--exact",
             "--frames", str(frames), "--reds", str(reds),
             "--seed", str(seed + iteration * 1009),
             "--selfplay-error", str(aim_sigma),
             "--decider", str(folder / "Decider.mlmodelc"),
             "--candidate-policy", str(folder / "Model.mlmodelc"),
             "--shooter", str(folder / "Shooter.mlmodelc")]))
        train = [python, str(ROOT / "AI" / "train_ppo_stack.py"), str(rollout),
                 str(folder / "Model.mlpackage"), str(folder / "Shooter.mlpackage"),
                 "--model_init", str(folder / "Model.mlpackage.pt"),
                 "--shooter_init", str(folder / "Shooter.mlpackage.pt"),
                 "--critic", str(folder / "PPO-Critic.pt"),
                 "--epochs", str(epochs), "--critic-epochs", str(critic_epochs),
                 "--batch", str(batch), "--lr", str(lr), "--critic-lr", str(critic_lr),
                 "--clip", str(clip), "--target-kl", str(target_kl), "--gamma", str(gamma),
                 "--lambda", str(gae_lambda), "--seed", str(seed + iteration)]
        stages.append((f"PPO {iteration + 1}/{iterations}: updating Model and Shooter", train))
        stages.append((
            f"PPO {iteration + 1}/{iterations}: compiling the updated Model",
            ["xcrun", "coremlcompiler", "compile",
             str(folder / "Model.mlpackage"), str(folder)]))
        stages.append((
            f"PPO {iteration + 1}/{iterations}: compiling the updated Shooter",
            ["xcrun", "coremlcompiler", "compile",
             str(folder / "Shooter.mlpackage"), str(folder)]))
        stages.append(prune_stage(folder, python, config))

    stages.append((
        "Measuring the PPO policy against Exact",
        [engine, "--ai-export-ppo", str(ppo_dir / "evaluation.bin"), "--exact",
         "--frames", str(frames), "--reds", str(reds), "--seed", str(seed + 7919),
         "--selfplay-error", str(aim_sigma),
         "--decider", str(folder / "Decider.mlmodelc"),
         "--candidate-policy", str(folder / "Model.mlmodelc"),
         "--shooter", str(folder / "Shooter.mlmodelc")]))
    return stages


def deploy_stages(folder: Path) -> list[tuple[str, list[str]]]:
    """Copy a session's compiled models into the project's `AI/Models`, where the app reads them.

    Everything stays inside the SnookerMac folder; the Exact + Deep Learned player picks a newly deployed
    model up at the next new game, with no rebuild.
    """
    models = ROOT / "AI" / "Models"
    stages = [("Creating the models folder", ["/bin/mkdir", "-p", str(models)])]
    for source, name in (("Model.mlmodelc", "Candidate2.mlmodelc"),
                         ("Shooter.mlmodelc", "Shooter2.mlmodelc"),
                         ("Decider.mlmodelc", "Decider2.mlmodelc")):
        if (folder / source).exists():
            stages.append((f"Deploying {name}", ["/bin/rm", "-rf", str(models / name)]))
            stages.append((f"Deploying {name}", ["/bin/cp", "-R", str(folder / source),
                                                 str(models / name)]))
    return stages


# MARK: - Evolution

def evolution_base(folder: Path, config: dict) -> tuple[list[tuple[str, list[str]]], Path, Path | None,
                                                         Path | None, str]:
    """The weights and stroke an evolution run starts from.

    A chosen version is the cleanest base: its decision weights and its candidate stroke were trained
    together. With no version chosen, the session's own decision model is used; a session that only trained
    a stroke borrows the deployed decision model, exactly as the self-play rounds do.
    """
    version_id = (config.get("initVersion") or "").strip()
    if version_id:
        version = VERSIONS / version_id
        stages = [("Creating the session folder", ["/bin/mkdir", "-p", str(folder)])]

        # A candidate-only version is still a useful starting point: its stroke can be evolved with the
        # session's or deployed decision model. The reverse is true for a decider-only version. Only when
        # neither half exists anywhere does the run have no genome to start from.
        weights = version / "Decider.mlpackage.pt"
        compiled = version / "Decider.mlmodelc"
        if not (weights.is_file() and compiled.is_dir()):
            if (folder / "Decider.mlpackage.pt").is_file() and (folder / "Decider.mlmodelc").is_dir():
                weights = folder / "Decider.mlpackage.pt"
                compiled = folder / "Decider.mlmodelc"
            else:
                deployed = read_deployed().get("decider", "")
                donor = VERSIONS / deployed if deployed else None
                if not donor or not (donor / "Decider.mlpackage.pt").is_file() \
                        or not (donor / "Decider.mlmodelc").is_dir():
                    raise SystemExit(
                        f"{version_id} has no decision model, and there is no session or deployed "
                        "decision model to borrow. Choose a version with a Decider, or train one first.")
                stages += [
                    ("Borrowing the deployed decision model for the evolution",
                     ["/bin/cp", "-R", str(donor / "Decider.mlmodelc"),
                      str(folder / "Decider.mlmodelc")]),
                    ("Borrowing the deployed decision model for the evolution",
                     ["/bin/cp", str(donor / "Decider.mlpackage.pt"),
                      str(folder / "Decider.mlpackage.pt")]),
                ]
                weights = folder / "Decider.mlpackage.pt"
                compiled = folder / "Decider.mlmodelc"

        stroke_weights = version / "Model.mlpackage.pt"
        stroke = version / "Model.mlmodelc"
        if stroke.is_dir() and stroke_weights.is_file():
            stages += [
                ("Copying the version's stroke into the session",
                 ["/bin/rm", "-rf", str(folder / "Model.mlmodelc")]),
                ("Copying the version's stroke into the session",
                 ["/bin/rm", "-rf", str(folder / "Model.mlpackage")]),
                ("Copying the version's stroke into the session",
                 ["/bin/cp", "-R", str(stroke), str(folder / "Model.mlmodelc")]),
                ("Copying the version's stroke into the session",
                 ["/bin/cp", str(stroke_weights), str(folder / "Model.mlpackage.pt")]),
            ]
            stroke = folder / "Model.mlmodelc"
            stroke_weights = folder / "Model.mlpackage.pt"
        elif (folder / "Model.mlmodelc").is_dir() and (folder / "Model.mlpackage.pt").is_file():
            stroke = folder / "Model.mlmodelc"
            stroke_weights = folder / "Model.mlpackage.pt"
        else:
            deployed = read_deployed().get("candidate", "")
            donor = VERSIONS / deployed if deployed else None
            if donor and (donor / "Model.mlmodelc").is_dir() \
                    and (donor / "Model.mlpackage.pt").is_file():
                stages += [
                    ("Borrowing the deployed stroke for the evolution",
                     ["/bin/rm", "-rf", str(folder / "Model.mlmodelc")]),
                    ("Borrowing the deployed stroke for the evolution",
                     ["/bin/rm", "-rf", str(folder / "Model.mlpackage")]),
                    ("Borrowing the deployed stroke for the evolution",
                     ["/bin/cp", "-R", str(donor / "Model.mlmodelc"),
                      str(folder / "Model.mlmodelc")]),
                    ("Borrowing the deployed stroke for the evolution",
                     ["/bin/cp", str(donor / "Model.mlpackage.pt"),
                      str(folder / "Model.mlpackage.pt")]),
                ]
                stroke = folder / "Model.mlmodelc"
                stroke_weights = folder / "Model.mlpackage.pt"
            else:
                stroke = None
                stroke_weights = None
        return stages, weights, stroke_weights, stroke, version_id

    weights = folder / "Decider.mlpackage.pt"
    compiled = folder / "Decider.mlmodelc"
    stages: list[tuple[str, list[str]]] = []
    if not (weights.is_file() and compiled.is_dir()):
        deployed = read_deployed().get("decider", "")
        version = VERSIONS / deployed if deployed else None
        if not version or not (version / "Decider.mlpackage.pt").is_file() \
                or not (version / "Decider.mlmodelc").is_dir():
            raise SystemExit(
                f"{folder.name} has no decision model to evolve. Choose a version under “Start from”, "
                "or train Full: exact network in this session first.")
        stages = [("Creating the session folder", ["/bin/mkdir", "-p", str(folder)]),
                  ("Copying the deployed decision model into this session",
                   ["/bin/cp", "-R", str(version / "Decider.mlmodelc"), str(compiled)]),
                  ("Copying the deployed decision model into this session",
                   ["/bin/cp", str(version / "Decider.mlpackage.pt"), str(weights)])]
    stroke = folder / "Model.mlmodelc"
    stroke_weights = folder / "Model.mlpackage.pt"
    if not stroke.is_dir():
        deployed = read_deployed().get("candidate", "")
        version = VERSIONS / deployed if deployed else None
        if version and (version / "Model.mlmodelc").is_dir():
            stages += [("Copying the deployed stroke into this session",
                        ["/bin/rm", "-rf", str(folder / "Model.mlmodelc")]),
                       ("Copying the deployed stroke into this session",
                        ["/bin/rm", "-rf", str(folder / "Model.mlpackage")]),
                       ("Copying the deployed stroke into this session",
                        ["/bin/cp", "-R", str(version / "Model.mlmodelc"),
                         str(folder / "Model.mlmodelc")])]
            if (version / "Model.mlpackage.pt").is_file():
                stages.append(("Copying the deployed stroke into this session",
                               ["/bin/cp", str(version / "Model.mlpackage.pt"),
                                str(folder / "Model.mlpackage.pt")]))
            stroke = folder / "Model.mlmodelc"
            stroke_weights = folder / "Model.mlpackage.pt"
        else:
            stroke = None
            stroke_weights = None
    if stroke and stroke_weights and stroke_weights.is_file():
        return stages, weights, stroke_weights, stroke, "session"
    return stages, weights, None, None, "session"


def evolution_stack_base(folder: Path, config: dict) -> tuple[list[tuple[str, list[str]]],
                                                               Path, Path, Path, str]:
    """Resolve the Decider, Model and Shooter weights used as the GA seed."""
    version_id = (config.get("initVersion") or "").strip()
    source = VERSIONS / version_id if version_id else folder
    if version_id and not version_compatible(source):
        raise SystemExit(
            f"{version_id} uses the legacy network architecture and cannot seed evolution. "
            "Train a complete Full Exact session with the current architecture first.")
    paths = {
        "Decider": source / "Decider.mlpackage.pt",
        "Model": source / "Model.mlpackage.pt",
        "Shooter": source / "Shooter.mlpackage.pt",
    }
    stages: list[tuple[str, list[str]]] = []
    missing = [name for name, path in paths.items() if not path.is_file()]
    if missing:
        deployed = read_deployed()
        replacements = {
            "Decider": VERSIONS / deployed.get("decider", ""),
            "Model": VERSIONS / deployed.get("candidate", ""),
            "Shooter": VERSIONS / deployed.get("shooter", ""),
        }
        for name in missing:
            candidate = replacements[name] / f"{name}.mlpackage.pt"
            if not candidate.is_file():
                raise SystemExit(
                    f"evolution needs {name} weights. Train a complete Exact session first or choose "
                    "a complete version under Start from.")
            if not version_compatible(replacements[name]):
                raise SystemExit(
                    f"the deployed {name} model uses the legacy architecture; "
                    "train and deploy a current Full Exact version first.")
            paths[name] = candidate
    label = version_id or source.name
    return stages, paths["Decider"], paths["Model"], paths["Shooter"], label


def evolution_stages(task: str, config: dict) -> list[tuple[str, list[str]]]:
    """The whole population run: build generation 0, measure it, breed, measure, … and save the champion."""
    folder = session_dir(config)
    engine = str(engine_path(config))
    python = python_path(config)
    evolve = str(ROOT / "AI" / "evolve_stack.py")
    root = folder / "Evolution"
    mode = "win" if task == "evolve_win" else "break" if task == "evolve_break" else "accuracy"
    population = max(2, int(config.get("population", 12)))
    generations = max(1, int(config.get("generations", 8)))
    evaluation_frames = max(1, int(config.get("evalFrames", 3)))
    opponents = max(1, int(config.get("opponents", 2))) if mode == "win" else 0
    opponents = min(opponents, population - 1)
    mutation = max(0.0, float(config.get("mutation", 0.06)))
    self_play_error = max(0.0, float(config.get("selfPlayError", 0.03)))
    elite = max(1, min(int(config.get("elite", 2)), population))
    crossover = max(0.0, min(1.0, float(config.get("crossover", 0.35))))
    seed = int(config.get("seed", 1))
    reds = int(config.get("reds", 10))
    accuracy_drills = max(12, int(config.get("accuracyDrills", 160)))
    validation_drills = max(12, int(config.get("accuracyValidationDrills", 80)))
    accuracy_repeats = max(1, int(config.get("accuracyRepeats", 2)))
    validation_repeats = max(1, int(config.get("accuracyValidationRepeats", 1)))
    accuracy_error = max(0.0, float(config.get("accuracyError", 0.0)))
    accuracy_patience = max(1, int(config.get("accuracyPatience", 20)))
    bootstrap, base, model_weights, shooter_weights, base_label = evolution_stack_base(folder, config)
    drills_path = folder / "accuracy-drills.json"
    validation_path = folder / "accuracy-validation.json"

    build = [python, evolve, "init", "--dir", str(root), "--base", str(base),
             "--model", str(model_weights), "--shooter", str(shooter_weights),
             "--base-label", base_label, "--population", str(population),
             "--generations", str(generations), "--mutation", str(mutation),
             "--elite", str(elite), "--crossover", str(crossover),
             "--seed", str(seed), "--mode", mode, "--fresh",
             "--keep-generations", str(max(1, int(config.get("keepGenerations", 2))))]
    if mode == "accuracy":
        build += ["--stroke-only", "--drills", str(drills_path),
                  "--patience", str(accuracy_patience)]
    if config.get("seedVersions", True):
        for version in list_versions():
            usable = version.get("hasCandidate") if mode == "accuracy" else version.get("hasDecider")
            if usable and version.get("compatible"):
                build += ["--seed-version", str(VERSIONS / version["id"])]

    stages = bootstrap
    if mode == "accuracy":
        stages.append(("Building accuracy drills",
                       [engine, "--ai-build-accuracy-drills", str(drills_path),
                        "--exact", "--frames", str(accuracy_drills),
                        "--reds", str(reds), "--seed", str(seed),
                        "--drill-split", "train"]))
        stages.append(("Building independent validation drills",
                       [engine, "--ai-build-accuracy-drills", str(validation_path),
                        "--exact", "--frames", str(validation_drills),
                        "--reds", str(reds), "--seed", str(seed + 10007),
                        "--drill-split", "validation"]))
    stages.append(("Building the initial population", build))
    for generation in range(generations):
        for index in range(population):
            model = root / "generations" / f"gen-{generation:03d}" \
                    / f"individual-{index:03d}" / "Decider.mlmodelc"
            if mode == "accuracy":
                shooter = model.parent / "Shooter.mlmodelc"
                for repeat in range(accuracy_repeats):
                    report = root / "results" / f"gen-{generation:03d}" \
                             / f"individual-{index:03d}-train-{repeat:02d}.json"
                    command = [engine, "--ai-accuracy", str(drills_path),
                               "--shooter", str(shooter),
                               "--accuracy-error", str(accuracy_error),
                               "--report", str(report)]
                    stages.append((f"Generation {generation + 1}/{generations}: "
                                   f"train accuracy {index + 1}/{population} "
                                   f"repeat {repeat + 1}/{accuracy_repeats}", command))
                for repeat in range(validation_repeats):
                    report = root / "results" / f"gen-{generation:03d}" \
                             / f"individual-{index:03d}-validation-{repeat:02d}.json"
                    command = [engine, "--ai-accuracy", str(validation_path),
                               "--shooter", str(shooter),
                               "--accuracy-error", str(accuracy_error),
                               "--report", str(report)]
                    stages.append((f"Generation {generation + 1}/{generations}: "
                                   f"validation {index + 1}/{population} "
                                   f"repeat {repeat + 1}/{validation_repeats}", command))
            elif mode == "win":
                faced: list[int] = []
                for match in range(opponents):
                    opponent = 0 if match == 0 else (index + match + 1) % population
                    while opponent == index or opponent in faced:
                        opponent = (opponent + 1) % population
                    faced.append(opponent)
                    rival = root / "generations" / f"gen-{generation:03d}" \
                            / f"individual-{opponent:03d}" / "Decider.mlmodelc"
                    report = root / "results" / f"gen-{generation:03d}" \
                             / f"individual-{index:03d}-match-{match:03d}.json"
                    command = [engine, "--ai-match-versions",
                               str(model.parent), str(rival.parent),
                               "--frames", str(evaluation_frames), "--reds", str(reds),
                               "--seed", str(seed + generation * 1000 + match * 17),
                               "--selfplay-error", str(self_play_error),
                               "--report", str(report)]
                    name = (f"Generation {generation + 1}/{generations}: "
                            f"individual {index + 1} vs {opponent + 1}")
                    stages.append((name, command))
            else:
                report = root / "results" / f"gen-{generation:03d}" / f"individual-{index:03d}.json"
                command = [engine, "--ai-selfplay-wins", str(root / "measure.bin"),
                           "--decider", str(model), "--frames", str(evaluation_frames),
                           "--reds", str(reds), "--seed", str(seed + generation * 1000),
                           "--selfplay-error", str(self_play_error),
                           "--measure-only", "--report", str(report)]
                command += ["--candidate-policy", str(model.parent / "Model.mlmodelc"),
                            "--shooter", str(model.parent / "Shooter.mlmodelc")]
                stages.append((f"Generation {generation + 1}/{generations}: "
                               f"individual {index + 1}/{population}", command))
        breed = [python, evolve, "breed", "--dir", str(root), "--generation", str(generation)]
        if generation == generations - 1:
            breed.append("--last")
        stages.append((f"Selecting generation {generation + 1}", breed))
    stages.append(("Saving the evolved champion",
                   [python, evolve, "finish", "--dir", str(root), "--session", str(folder)]))
    return stages


# MARK: - Versions

VERSIONS = ROOT / "AI" / "Models" / "Versions"
DEPLOYED_FILE = ROOT / "AI" / "Models" / "deployed.json"


def version_compatible(folder: Path) -> bool:
    """Whether a saved version declares the architecture expected by the current trainers."""
    try:
        meta = json.loads((folder / "version.json").read_text())
    except Exception:  # noqa: BLE001
        return False
    return meta.get("architecture") == ARCHITECTURE


def read_deployed() -> dict:
    try:
        return json.loads(DEPLOYED_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def list_versions() -> list[dict]:
    found = []
    if VERSIONS.is_dir():
        for folder in sorted(VERSIONS.iterdir()):
            meta = folder / "version.json"
            if not meta.is_file():
                continue
            try:
                data = json.loads(meta.read_text())
            except Exception:  # noqa: BLE001
                continue
            data["id"] = folder.name
            data["hasCandidate"] = (folder / "Model.mlmodelc").is_dir()
            data["hasShooter"] = (folder / "Shooter.mlmodelc").is_dir()
            data["hasDecider"] = (folder / "Decider.mlmodelc").is_dir()
            data["compatible"] = data.get("architecture") == ARCHITECTURE
            found.append(data)
    return found


def next_version_id(label: str) -> str:
    VERSIONS.mkdir(parents=True, exist_ok=True)
    numbers = [int(p.name[1:4]) for p in VERSIONS.iterdir()
               if p.name.startswith("v") and p.name[1:4].isdigit()]
    return f"v{max(numbers, default=0) + 1:03d}-{safe_name(label)}"


def save_version(folder: Path, label: str, parent: str, config: dict) -> dict | None:
    """Copy a session's models into a numbered version, with where it came from and how it was made."""
    if not folder.is_dir():
        return None
    target = VERSIONS / next_version_id(label)
    target.mkdir(parents=True, exist_ok=True)
    evolution = None
    champion = folder / "Evolution" / "champion.json"
    if champion.is_file():
        try:
            evolution = json.loads(champion.read_text())
        except Exception:  # noqa: BLE001
            evolution = None
    # A decider-only evolution was measured without a candidate stroke. Copying an unrelated stroke from
    # the session into its version would make deployment change the player that was actually measured.
    skip_stroke = bool(evolution) and evolution.get("hasStroke") is False
    copied = []
    for name in ("Model.mlmodelc", "Model.mlpackage", "Model.mlpackage.pt",
                 "Shooter.mlmodelc", "Shooter.mlpackage", "Shooter.mlpackage.pt",
                 "Decider.mlmodelc", "Decider.mlpackage", "Decider.mlpackage.pt"):
        if skip_stroke and name.startswith("Model."):
            continue
        # An evolution writes compiled models and torch weights; an old `.mlpackage` left in the session
        # would be a stale source, not the champion.
        if evolution and name in ("Model.mlpackage", "Shooter.mlpackage", "Decider.mlpackage"):
            continue
        source = folder / name
        if source.is_dir():
            shutil.copytree(source, target / name)
            copied.append(name)
        elif source.is_file():
            shutil.copy2(source, target / name)
            copied.append(name)
    if not copied:
        shutil.rmtree(target, ignore_errors=True)
        return None
    meta = {"session": label, "parent": parent or "scratch",
            "created": time.strftime("%Y-%m-%d %H:%M"), "task": config.get("task", ""),
            "architecture": ARCHITECTURE,
            "teacher": config.get("teacher", ""), "frames": config.get("frames"),
            "epochs": config.get("epochs"),
            "hiddenWidths": {
                "decider": config.get("deciderHidden", config.get("hidden", 512)),
                "model": config.get("modelHidden", config.get("hidden", 1024)),
                "shooter": config.get("shooterHidden", config.get("hidden", 512)),
            },
            "seed": config.get("seed"), "models": sorted(copied)}
    if evolution:
        meta["evolution"] = evolution
        if meta["parent"] == "scratch" and evolution.get("base"):
            meta["parent"] = evolution["base"]
    if config.get("task") in EVOLUTION_TASKS:
        meta["evolutionSettings"] = {
            key: config.get(key) for key in
            ("population", "generations", "evalFrames", "opponents", "mutation",
             "selfPlayError", "accuracyDrills", "accuracyValidationDrills",
             "accuracyRepeats", "accuracyValidationRepeats", "accuracyError", "accuracyPatience",
             "elite", "crossover", "seedVersions")
        }
    if config.get("task") in {
        "full_exact_ppo", "shooter_ppo", "shooter_ppo_drills", "shooter_spin_ppo_drills",
    }:
        meta["ppoSettings"] = {
            key: config.get(key) for key in
            ("ppoIterations", "ppoFrames", "ppoEpochs", "ppoCriticEpochs", "ppoBatch",
             "ppoLr", "ppoCriticLr", "ppoClip", "ppoTargetKL", "ppoGamma", "ppoLambda",
             "ppoAimSigma", "ppoDrills", "ppoValidationDrills", "ppoDrillRepeats",
             "ppoDrillModelShare", "ppoFullFrameEvery")
        }
        meta["ppoSettings"]["spinRichDrills"] = config.get("task") == "shooter_spin_ppo_drills"
    if config.get("task") == "seed_shooter_aim":
        meta["shooterInitialization"] = {
            "aimCorrection": 0,
            "aimCorrectionRangeRadians": 0.25,
            "preservedControls": ["power", "sideSpin", "verticalSpin", "lift"],
        }
    (target / "version.json").write_text(json.dumps(meta, indent=2))
    return {"id": target.name, **meta}


def deploy_version(version_id: str) -> bool:
    folder = VERSIONS / version_id
    if not folder.is_dir():
        return False
    try:
        meta = json.loads((folder / "version.json").read_text())
    except Exception:  # noqa: BLE001
        meta = {}
    if meta.get("architecture") != ARCHITECTURE:
        return False
    # The game's Exact network wants a **candidate-conditioned** stroke and an all-decisions model. A
    # shot-policy model answers a different question (six numbers from the position) and must not be
    # dropped into that slot.
    if "shot" in str(meta.get("task", "")):
        return False
    deployed = read_deployed()
    for source, name, key in (("Model.mlmodelc", "Candidate2.mlmodelc", "candidate"),
                              ("Shooter.mlmodelc", "Shooter2.mlmodelc", "shooter"),
                              ("Decider.mlmodelc", "Decider2.mlmodelc", "decider")):
        if (folder / source).is_dir():
            destination = ROOT / "AI" / "Models" / name
            shutil.rmtree(destination, ignore_errors=True)
            shutil.copytree(folder / source, destination)
            deployed[key] = version_id
    deployed["at"] = time.strftime("%Y-%m-%d %H:%M")
    DEPLOYED_FILE.write_text(json.dumps(deployed, indent=2))
    return True


def init_weights(config: dict, kind: str) -> Path | None:
    """The torch weights a run starts from: a version's, when one was chosen."""
    version = (config.get("initVersion") or "").strip()
    if not version:
        return None
    if not version_compatible(VERSIONS / version):
        raise SystemExit(
            f"{version} uses the legacy network architecture. Start from Scratch or choose a "
            "version trained with the current architecture.")
    name = {"decider": "Decider.mlpackage.pt", "model": "Model.mlpackage.pt",
            "candidate": "Model.mlpackage.pt", "shooter": "Shooter.mlpackage.pt",
            # Kept for the hidden legacy command builder only; the current UI does not expose it.
            "shot": "Model.mlpackage.pt"}[kind]
    path = VERSIONS / version / name
    return path if path.is_file() else None


def stroke_training_stages(folder: Path, dataset: Path, flag: str, python: str,
                           training: list[str]) -> list[tuple[str, list[str]]]:
    """Train and compile the **stroke** from a self-play round's candidate rows."""
    model = folder / "Model.mlpackage"
    weights = folder / "Model.mlpackage.pt"
    command = [python, str(ROOT / "AI" / "train_candidate_net.py"), str(dataset),
               str(model), flag] + training
    if weights.is_file():
        command += ["--init", str(weights)]
    return [("Training the stroke on the same frames", command),
            ("Compiling the stroke model", ["xcrun", "coremlcompiler", "compile",
                                            str(model), str(folder)])]


def self_play_decider(folder: Path) -> tuple[list[tuple[str, list[str]]], Path]:
    """The decision model a self-play round starts from.

    A session that only trained a stroke has no decision model, and self-play is about deciding. If one is
    deployed (and its version keeps the torch weights), it is copied into the session as the starting
    point; otherwise the round stops with a clear message rather than starting and failing.
    """
    decider = folder / "Decider.mlmodelc"
    weights = folder / "Decider.mlpackage.pt"
    if decider.is_dir() and weights.is_file():
        return [], decider
    deployed = read_deployed().get("decider", "")
    version = VERSIONS / deployed if deployed else None
    if version and (version / "Decider.mlmodelc").is_dir() and (version / "Decider.mlpackage.pt").is_file():
        stage = "Copying the deployed decision model into this session"
        return ([("Creating the session folder", ["/bin/mkdir", "-p", str(folder)]),
                 (stage, ["/bin/cp", "-R", str(version / "Decider.mlmodelc"), str(decider)]),
                 (stage, ["/bin/cp", str(version / "Decider.mlpackage.pt"), str(weights)])],
                decider)
    raise SystemExit(
        f"{folder.name} has no decision model to continue. Run Full: exact network (or Full: all decisions) "
        "in this session first, or deploy a version that has one.")


def engine_refresh_stage(config: dict) -> tuple[str, list[str]] | None:
    """Rebuild build/Snooker.app when Studio would otherwise use a stale exporter."""
    engine = engine_path(config)
    if not engine.is_file():
        return ("Building the Training Studio engine",
                [str(ROOT / "Scripts" / "build-app.sh"), "Release"])
    sources = list((ROOT / "Sources").rglob("*.swift"))
    newest = max((path.stat().st_mtime for path in sources), default=0.0)
    if newest > engine.stat().st_mtime:
        return ("Rebuilding the Training Studio engine for the current source",
                [str(ROOT / "Scripts" / "build-app.sh"), "Release"])
    return None


def run_stages(stages: list[tuple[str, list[str]]]) -> None:
    if JOB.session:
        keep_ppo, keep_generations, max_log = retention_settings(CURRENT["config"])
        prune_session(JOB.session, keep_ppo, keep_generations, max_log)
    try:
        refresh = engine_refresh_stage(CURRENT["config"])
        if refresh:
            stages = [refresh] + stages
        for name, command in stages:
            if JOB.cancelled:
                return
            with LOCK:
                JOB.stage = name
                JOB.command = command
            say(f"\n=== {name} ===")
            say("$ " + " ".join(command))
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, bufsize=1, cwd=str(ROOT))
            with LOCK:
                JOB.process = process
            assert process.stdout is not None
            for line in process.stdout:
                say(line.rstrip("\n"))
                if JOB.cancelled:
                    process.terminate()
                    break
            code = process.wait()
            with LOCK:
                JOB.process = None
            if code == 77:
                say("\nAccuracy evolution stopped early: the champion has not improved within the "
                    "patience window.")
                with LOCK:
                    JOB.returncode = 0
                break
            if code != 0:
                say(f"\n*** {name} stopped with exit {code} ***")
                with LOCK:
                    JOB.returncode = code
                return
        with LOCK:
            JOB.returncode = 0
        if CURRENT["task"].startswith("full_") or CURRENT["task"] == "save_version" \
                or CURRENT["task"] in {
                    "shooter_ppo", "shooter_ppo_drills", "shooter_spin_ppo_drills",
                    "seed_shooter_aim",
                } \
                or CURRENT["task"] in EVOLUTION_TASKS:
            if JOB.session:
                label = CURRENT["config"].get("session", "session")
                if CURRENT["task"] in EVOLUTION_TASKS:
                    suffix = ("win" if CURRENT["task"] == "evolve_win"
                              else "break" if CURRENT["task"] == "evolve_break" else "accuracy")
                    label += "-ga-" + suffix
                meta = save_version(JOB.session, label,
                                    CURRENT["config"].get("initVersion", ""), CURRENT["config"])
                if meta:
                    say(f"\nVersion {meta['id']} saved — deploy it from the Versions panel.")
                else:
                    say("\nNo compiled models in this session: nothing saved as a version.")
        say("\n*** Done ***")
    except Exception as error:  # noqa: BLE001 - the studio has to survive anything it started
        say(f"\n*** {error} ***")
        with LOCK:
            JOB.returncode = 1
    finally:
        if JOB.session:
            keep_ppo, keep_generations, max_log = retention_settings(CURRENT["config"])
            prune_session(JOB.session, keep_ppo, keep_generations, max_log)
        with LOCK:
            JOB.running = False
            JOB.finished = True
            JOB.process = None


class Handler(BaseHTTPRequestHandler):
    server_version = "SnookerTrainingStudio/1"

    def log_message(self, *args) -> None:  # quiet: the page is the log
        pass

    def reply(self, code: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.reply(200, PAGE.encode(), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/health":
            with LOCK:
                body = json.dumps({
                    "pid": os.getpid(), "running": JOB.running,
                    "task": CURRENT.get("task", ""),
                    "session": str(JOB.session) if JOB.session else "",
                }).encode()
            self.reply(200, body)
            return
        if parsed.path == "/api/status":
            since = int(parse_qs(parsed.query).get("since", ["0"])[0])
            with LOCK:
                body = json.dumps({
                    "running": JOB.running,
                    "finished": JOB.finished,
                    "returncode": JOB.returncode,
                    "stage": JOB.stage,
                    "started": JOB.started,
                    "lines": JOB.lines[since:],
                    "next": min(len(JOB.lines), since + 4000),
                    "session": str(JOB.session) if JOB.session else "",
                    "task": CURRENT.get("task", ""),
                    "config": CURRENT.get("config", {}),
                    "logFile": str(JOB.log_path) if JOB.log_path else "",
                    "artifacts": sorted(p.name for p in JOB.session.iterdir())
                    if JOB.session and JOB.session.is_dir() else [],
                }).encode()
            self.reply(200, body)
            return
        if parsed.path == "/api/config":
            body = json.dumps({
                "root": str(ROOT),
                "engine": str(engine_path({})),
                "python": find_training_python(),
                "sessions": str(ROOT / "AI" / "Sessions"),
            }).encode()
            self.reply(200, body)
            return
        if parsed.path == "/api/versions":
            self.reply(200, json.dumps({"versions": list_versions(),
                                        "deployed": read_deployed()}).encode())
            return
        self.reply(404, b"{}")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self.reply(400, b'{"error":"bad json"}')
            return
        if parsed.path == "/api/check":
            python = python_path(payload)
            code = (
                "import sys;"
                "print('python', sys.version.split()[0]);"
                "import torch, coremltools as ct;"
                "print('torch', torch.__version__, 'coremltools', ct.__version__);"
                "print('mps', torch.backends.mps.is_available());"
                "m = torch.jit.trace(torch.nn.Conv1d(4, 2, 1), torch.zeros(1, 4, 1));"
                "ct.convert(m, inputs=[ct.TensorType(name='x', shape=(1, 4, 1))],"
                " outputs=[ct.TensorType(name='y')], convert_to='mlprogram');"
                "print('coreml conversion ok')"
            )
            try:
                result = subprocess.run([python, "-c", code], capture_output=True, text=True,
                                        timeout=90)
                ok = result.returncode == 0
                self.reply(200, json.dumps({"ok": ok,
                                            "log": (result.stdout + result.stderr).strip()}).encode())
            except Exception as error:  # noqa: BLE001
                self.reply(200, json.dumps({"ok": False, "log": str(error)}).encode())
            return
        if parsed.path == "/api/stop":
            with LOCK:
                JOB.cancelled = True
                process = JOB.process
            if process:
                process.terminate()
            self.reply(200, b'{"stopped":true}')
            return
        if parsed.path == "/api/reveal":
            folder = session_dir(payload)
            folder.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["open", str(folder)])
            self.reply(200, b'{"opened":true}')
            return
        if parsed.path == "/api/deploy":
            ok = deploy_version(str(payload.get("id", "")))
            self.reply(200, json.dumps({"ok": ok, "deployed": read_deployed()}).encode())
            return
        if parsed.path == "/api/delete_version":
            version_id = str(payload.get("id", ""))
            folder = VERSIONS / version_id
            deployed = read_deployed()
            if version_id and version_id in (deployed.get("candidate"), deployed.get("decider")):
                self.reply(200, json.dumps({
                    "ok": False, "error": "that version is deployed — deploy another one first"}).encode())
                return
            if folder.is_dir() and folder.parent == VERSIONS:
                shutil.rmtree(folder)
                self.reply(200, json.dumps({"ok": True}).encode())
            else:
                self.reply(200, json.dumps({"ok": False, "error": "no such version"}).encode())
            return
        if parsed.path == "/api/run":
            task = payload.get("task", "full_candidate")
            if task in TRAINING_TASKS and not has_training_packages(python_path(payload)):
                self.reply(200, json.dumps({
                    "started": False,
                    "error": (f"{python_path(payload)} has no torch/coremltools. "
                              "Put a Python that has them in “Python for training” (Check environment), "
                              "or press “Set up Python” to create AI/.venv."),
                }).encode())
                return
            with LOCK:
                if JOB.running:
                    self.reply(409, b'{"error":"a run is already going"}')
                    return
                JOB.running = True
                JOB.finished = False
                JOB.cancelled = False
                JOB.returncode = None
                JOB.lines = []
                JOB.started = time.time()
                JOB.stage = "Starting"
                JOB.session = session_dir(payload)
                JOB.log_path = JOB.session / "training-studio.log"
            CURRENT["task"] = task
            CURRENT["config"] = dict(payload)
            JOB.session.mkdir(parents=True, exist_ok=True)
            with LOCK:
                try:
                    JOB.log_path.write_text("", encoding="utf-8")
                except OSError:
                    JOB.log_path = None
            try:
                stages = stages_for(task, payload)
            except SystemExit as error:
                message = str(error)
                with LOCK:
                    JOB.running = False
                    JOB.finished = True
                    JOB.returncode = 2
                    JOB.lines = [message]
                self.reply(200, json.dumps({"started": False, "error": message}).encode())
                return
            except Exception as error:  # noqa: BLE001
                message = f"{type(error).__name__}: {error}"
                with LOCK:
                    JOB.running = False
                    JOB.finished = True
                    JOB.returncode = 2
                    JOB.lines = [message]
                self.reply(500, json.dumps({"started": False, "error": message}).encode())
                return
            threading.Thread(target=run_stages, args=(stages,), daemon=True).start()
            self.reply(200, b'{"started":true}')
            return
        self.reply(404, b"{}")


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Snooker · Training Studio</title>
<style>
  :root { color-scheme: dark; --bg:#14171c; --panel:#1c2129; --line:#2c333e; --ink:#e9eef5;
          --muted:#93a0b4; --accent:#4fa3ff; --good:#5fd08a; --bad:#ff7b7b; --felt:#1d6a45; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font: 14px/1.45 -apple-system, BlinkMacSystemFont, "SF Pro Text", Helvetica, sans-serif; }
  header { padding:22px 28px 18px; border-bottom:1px solid var(--line);
           background: linear-gradient(180deg, #182630, var(--bg)); }
  h1 { margin:0; font-size:22px; letter-spacing:.2px; }
  h1 span { color:var(--good); }
  p.sub { margin:6px 0 0; color:var(--muted); }
  main { display:grid; grid-template-columns: 380px 1fr; gap:18px; padding:18px 28px 40px; }
  .panel { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:16px; }
  h2 { margin:0 0 12px; font-size:13px; text-transform:uppercase; letter-spacing:.12em; color:var(--muted); }
  label { display:block; font-size:12px; color:var(--muted); margin:10px 0 4px; }
  input, select { width:100%; padding:8px 10px; border-radius:8px; border:1px solid var(--line);
                  background:#12161b; color:var(--ink); font-size:13px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .presets { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:8px; }
  button { border:1px solid var(--line); background:#243040; color:var(--ink); border-radius:8px;
           padding:9px 12px; font-size:13px; cursor:pointer; }
  button:hover { border-color:#3d4b5e; }
  button.primary { background:var(--felt); border-color:#2c8a5b; font-weight:600; }
  button.stop { background:#5a2626; border-color:#8a3a3a; }
  button.small { padding:6px 9px; font-size:12px; }
  .actions { display:flex; gap:8px; margin-top:14px; flex-wrap:wrap; }
  .logwrap { display:flex; flex-direction:column; min-height:520px; }
  .status { display:flex; gap:14px; align-items:center; color:var(--muted); font-size:12px;
            margin-bottom:10px; flex-wrap:wrap; }
  .dot { width:9px; height:9px; border-radius:50%; background:var(--muted); display:inline-block; }
  .dot.run { background:var(--accent); animation:pulse 1.1s infinite; }
  .dot.ok { background:var(--good); }
  .dot.bad { background:var(--bad); }
  @keyframes pulse { 50% { opacity:.35; } }
  pre { flex:1; margin:0; padding:14px; background:#0e1116; border:1px solid var(--line);
        border-radius:10px; overflow:auto; height:560px; font:12px/1.5 "SF Mono", Menlo, monospace;
        color:#cfd8e3; white-space:pre-wrap; }
  .hint { color:var(--muted); font-size:12px; margin-top:8px; }
  .artifacts { margin-top:10px; color:var(--muted); font-size:12px; word-break:break-word; }
  .versionsbar { border-bottom:1px solid var(--line); padding-bottom:10px; margin-bottom:12px; }
  .versionlist { max-height:none; overflow:visible; font-size:12px; margin-bottom:6px; }
  .versionlist label { display:block; margin:3px 0; color:var(--ink); font-size:12px; }
  .versionlist .live { color:var(--good); }
  .badge { display:inline-block; padding:1px 7px; border-radius:99px; border:1px solid var(--line);
           color:var(--muted); font-size:11px; margin-right:6px; }
  .evolution { border-top:1px solid var(--line); margin-top:14px; padding-top:10px; }
  .evolution.off { opacity:.5; }
  @media (max-width: 1000px) { main { grid-template-columns:1fr; } pre { height:380px; } }
</style>
</head>
<body>
<header>
  <h1>Snooker <span>Training Studio</span></h1>
  <p class="sub">Generate the teacher's data, train a network, convert it, and play a test frame — all on this Mac.</p>
</header>
<main>
  <section class="panel">
    <h2>Session</h2>
    <div class="presets">
      <button class="small" data-preset="exact">Train Exact</button>
      <button class="small" data-preset="shooterPPO">Shooter PPO</button>
      <button class="small" data-preset="shooterDrillPPO">Shooter PPO · drills</button>
      <button class="small" data-preset="shooterSpinDrillPPO">Shooter PPO · spin drills</button>
      <button class="small" data-preset="seedShooterAim">Shooter · geometry aim</button>
      <button class="small" data-preset="exactPPO">Full Exact · PPO</button>
      <button class="small" data-preset="measureVersion">Measure version</button>
      <button class="small" data-preset="evolveAccuracy">Evolve Shooter · accuracy</button>
      <button class="small" data-preset="evolveBreak">Evolve · break</button>
      <button class="small" data-preset="evolveWin">Evolve · win</button>
      <button class="small" data-preset="match">Match versions</button>
    </div>
    <label for="task">What to run</label>
    <select id="task">
      <option value="full_exact">Full: Exact teacher (Decider + Model + Shooter)</option>
      <option value="full_exact_ppo">Full: Exact Model + Shooter through PPO</option>
      <option value="shooter_ppo">Shooter: PPO against Exact (Decider + Model frozen)</option>
      <option value="shooter_ppo_drills">Shooter: PPO on potting drills (Decider + Model frozen)</option>
      <option value="shooter_spin_ppo_drills">Shooter: PPO on spin-rich potting drills (Decider + Model frozen)</option>
      <option value="seed_shooter_aim">Shooter: initialise with zero aim correction</option>
      <option value="measure_version">Measure: potting, fouls and cue-ball position</option>
      <option value="evolve_accuracy">Evolve: Shooter accuracy with cue-ball targets</option>
      <option value="evolve_break">Evolve: break-selected population</option>
      <option value="evolve_win">Evolve: win-selected population</option>
      <option value="match_versions">Play one version against another</option>
      <option value="deploy">Deploy the session's models to the game</option>
      <option value="save_version">Save this session as a version</option>
      <option value="setup_python">Set up the training Python (venv + install)</option>
    </select>
    <label for="session">Session name</label>
    <input id="session" value="session-01">
    <label for="initVersion">Start from</label>
    <select id="initVersion"><option value="">Scratch — a new network</option></select>
    <p class="hint" id="seedAimHint" style="display:none">Copies the complete version, sets
    Shooter's initial geometry correction to zero, preserves power/spin/lift, and saves the result as a
    version for later training. The existing ±0.25-radian correction range remains available.</p>
    <label for="versionA">Versus: version A</label>
    <select id="versionA"><option value="">Choose a complete version</option></select>
    <label for="versionB">Versus: version B</label>
    <select id="versionB"><option value="">Choose a complete version</option></select>
    <div class="evolution off" id="matchPanel">
      <h2>Version match</h2>
      <label for="matchFrames">Frames to play</label>
      <input id="matchFrames" type="number" min="1" value="3">
      <label for="matchAimSigma">Aim fluctuation σ (°)</label>
      <input id="matchAimSigma" type="number" step="0.01" min="0" value="0.03">
      <p class="hint">The two versions alternate seats each frame. The report gives frames won and each
      version's highest break. Aim fluctuation is the normal aiming error applied to every shot.</p>
    </div>
    <label for="teacher">Teacher</label>
    <select id="teacher">
      <option value="hard">Hard (σ 0.03°)</option>
      <option value="exact">Exact (σ 0°)</option>
      <option value="medium">Medium (σ 0.1°)</option>
      <option value="easy">Easy (σ 0.2°)</option>
    </select>
    <div class="row">
      <div><label for="frames">Frames</label><input id="frames" type="number" min="1" value="12"></div>
      <div><label for="reds">Reds</label><input id="reds" type="number" min="1" max="15" value="10"></div>
    </div>
    <div class="row">
      <div><label for="epochs">Epochs</label><input id="epochs" type="number" min="1" value="200"></div>
      <div><label for="batch">Batch</label><input id="batch" type="number" min="1" value="64"></div>
    </div>
    <div class="row">
      <div><label for="deciderHidden">Decider width</label><input id="deciderHidden" type="number" min="16" value="512"></div>
      <div><label for="modelHidden">Model width</label><input id="modelHidden" type="number" min="16" value="1024"></div>
    </div>
    <div class="row">
      <div><label for="shooterHidden">Shooter width</label><input id="shooterHidden" type="number" min="16" value="512"></div>
      <div><label for="lr">Learning rate</label><input id="lr" type="number" step="0.0001" value="0.001"></div>
    </div>
    <label for="seed">Seed</label><input id="seed" type="number" value="1">
    <label><input id="aimSweep" type="checkbox" checked style="width:auto"> Aim sweep (±3/7/15°) for swerve labels</label>
    <label><input id="lineTuning" type="checkbox" checked style="width:auto"> Line-aware tuning</label>
    <div class="evolution">
      <h2>Storage retention</h2>
      <p class="hint">Champions, session models, datasets and saved versions are never pruned. These limits
      apply only to regenerable evolution generations, PPO rollouts and live logs.</p>
      <div class="row">
        <div><label for="keepGenerations">Generations kept</label><input id="keepGenerations" type="number" min="1" value="2"></div>
        <div><label for="keepPpoRollouts">PPO rollouts kept</label><input id="keepPpoRollouts" type="number" min="1" value="2"></div>
      </div>
      <label for="maxLogMB">Live log limit (MB)</label>
      <input id="maxLogMB" type="number" min="1" step="1" value="8">
    </div>
    <div class="evolution off" id="measurementPanel">
      <h2>Version measurement</h2>
      <p class="hint">Measures the Shooter from the version selected under <i>Start from</i>. Each run
      generates a fresh Exact-labelled drill set, then reports target-pot rate, fouls, cue-ball in-offs,
      target-error percentiles and positional success at 26.25, 50, 100, 150 and 250 mm.</p>
      <div class="row">
        <div><label for="measurementDrills">Measurement drills</label><input id="measurementDrills" type="number" min="12" value="120"></div>
        <div><label for="measurementSeed">Measurement seed</label><input id="measurementSeed" type="number" value="1"></div>
      </div>
      <label for="measurementAimSigma">Aim fluctuation σ (°)</label>
      <input id="measurementAimSigma" type="number" step="0.01" min="0" value="0">
    </div>
    <div class="evolution off" id="ppoPanel">
      <h2>PPO fine-tuning</h2>
      <p class="hint">Full-frame PPO optimises Model and Shooter against Exact. Shooter sessions keep
      Decider and Model frozen. The drill session adds fast one-shot potting transitions, a configurable
      share of Model-proposed geometry/targets, and periodic short full frames.</p>
      <div class="row">
        <div><label for="ppoIterations">PPO iterations</label><input id="ppoIterations" type="number" min="1" value="8"></div>
        <div><label for="ppoFrames">Frames / iteration</label><input id="ppoFrames" type="number" min="1" value="12"></div>
      </div>
      <div id="ppoDrillOptions" style="display:none">
        <div class="row">
          <div><label for="ppoDrills">Training drills</label><input id="ppoDrills" type="number" min="12" value="240"></div>
          <div><label for="ppoValidationDrills">Validation drills</label><input id="ppoValidationDrills" type="number" min="12" value="80"></div>
        </div>
        <div class="row">
          <div><label for="ppoDrillModelShare">Model-proposed share (%)</label><input id="ppoDrillModelShare" type="number" min="0" max="100" value="20"></div>
          <div><label for="ppoFullFrameEvery">Full-frame rollout every N iterations</label><input id="ppoFullFrameEvery" type="number" min="1" value="5"></div>
        </div>
        <label for="ppoDrillRepeats">Passes over drill set / rollout</label>
        <input id="ppoDrillRepeats" type="number" min="1" value="1">
        <p class="hint">Drill positions use legal match-like layouts from two balls up to the configured
        number of reds plus the cue ball and six colours. Throat drills keep only the required target in a
        pocket throat; all other balls remain elsewhere on the cloth with a clear cue-ball path to it.</p>
      </div>
      <div class="row">
        <div><label for="ppoEpochs">PPO epochs</label><input id="ppoEpochs" type="number" min="1" value="1"></div>
        <div><label for="ppoCriticEpochs">Critic epochs</label><input id="ppoCriticEpochs" type="number" min="1" value="8"></div>
      </div>
      <div class="row">
        <div><label for="ppoBatch">PPO batch</label><input id="ppoBatch" type="number" min="1" value="64"></div>
        <div><label for="ppoLr">PPO learning rate</label><input id="ppoLr" type="number" step="0.00001" min="0" value="0.00001"></div>
      </div>
      <div class="row">
        <div><label for="ppoCriticLr">Critic learning rate</label><input id="ppoCriticLr" type="number" step="0.0001" min="0" value="0.001"></div>
        <div><label for="ppoClip">Clip ε</label><input id="ppoClip" type="number" step="0.01" min="0" value="0.1"></div>
      </div>
      <div class="row">
        <div><label for="ppoTargetKL">Target KL</label><input id="ppoTargetKL" type="number" step="0.001" min="0.0001" value="0.02"></div>
        <div><label for="ppoGamma">Gamma</label><input id="ppoGamma" type="number" step="0.01" min="0" max="1" value="0.95"></div>
      </div>
      <div class="row">
        <div><label for="ppoLambda">GAE λ</label><input id="ppoLambda" type="number" step="0.01" min="0" max="1" value="0.95"></div>
        <div><label for="ppoAimSigma">Physical aim σ (°)</label><input id="ppoAimSigma" type="number" step="0.01" min="0" value="0.03"></div>
      </div>
      <p class="hint" id="ppoHint">Choose the PPO task to see the rollout budget.</p>
    </div>
    <div class="evolution off" id="evolutionPanel">
      <h2>Evolution</h2>
      <p class="hint">Used by the two <b>Evolve</b> modes. The base is the chosen version under
      <i>Start from</i>, or this session's decision model. A version with only a decider or only a stroke
      borrows the other half from the session or the deployed model. Each generation measures everyone,
      keeps the elite, then breeds the rest by weight crossover and mutation.</p>
      <div class="row">
        <div><label for="population">Population</label><input id="population" type="number" min="2" value="12"></div>
        <div><label for="generations">Generations</label><input id="generations" type="number" min="1" value="8"></div>
      </div>
      <div class="row">
        <div><label for="evalFrames">Frames each</label><input id="evalFrames" type="number" min="1" value="3"></div>
        <div><label for="opponents">Opponents (win)</label><input id="opponents" type="number" min="1" value="2"></div>
      </div>
      <div class="row">
        <div><label for="mutation">Mutation σ</label><input id="mutation" type="number" step="0.01" min="0" value="0.06"></div>
        <div><label for="elite">Elite kept</label><input id="elite" type="number" min="1" value="2"></div>
      </div>
      <div class="row">
        <div><label for="accuracyDrills">Accuracy drills</label><input id="accuracyDrills" type="number" min="12" value="160"></div>
        <div><label for="accuracyValidationDrills">Validation drills</label><input id="accuracyValidationDrills" type="number" min="12" value="80"></div>
      </div>
      <div class="row">
        <div><label for="accuracyRepeats">Drill repeats</label><input id="accuracyRepeats" type="number" min="1" value="2"></div>
        <div><label for="accuracyValidationRepeats">Validation repeats</label><input id="accuracyValidationRepeats" type="number" min="1" value="1"></div>
      </div>
      <div class="row">
        <div><label for="crossover">Crossover rate</label><input id="crossover" type="number" step="0.05" min="0" max="1" value="0.35"></div>
        <div><label>&nbsp;</label><label><input id="seedVersions" type="checkbox" checked style="width:auto"> Seed from saved versions</label></div>
      </div>
      <label for="selfPlayError">Self-play aim σ (°)</label>
      <input id="selfPlayError" type="number" step="0.01" min="0" value="0.03">
      <div class="row">
        <div><label for="accuracyError">Accuracy aim σ (°)</label><input id="accuracyError" type="number" step="0.01" min="0" value="0"></div>
        <div><label for="accuracyPatience">Patience (gens)</label><input id="accuracyPatience" type="number" min="1" value="20"></div>
      </div>
      <p class="hint" id="evolutionHint">Choose an Evolve task to see the size of the run.</p>
    </div>
    <label for="python">Python for training (torch + coremltools)</label>
    <input id="python" placeholder="/path/to/venv/bin/python">
    <label for="engine">Snooker engine</label>
    <input id="engine">
    <div class="actions">
      <button class="small" id="check">Check environment</button>
      <button class="small" id="setup">Set up Python</button>
      <button class="small" id="reveal">Open session folder</button>
      <button class="small" id="deploy">Deploy to game</button>
    </div>
    <div class="actions">
      <button class="primary" id="run">Run</button>
      <button class="stop" id="stop">Stop</button>
    </div>
    <p class="hint">A Shooter-target run exports verified cue-ball destinations as well as candidate
    rankings. A full run on 12 frames is roughly 3–6 minutes of export and 2–8 minutes of training.</p>
  </section>
  <section class="panel logwrap">
    <div class="versionsbar">
      <h2>Versions</h2>
      <div id="versionList" class="versionlist">none yet</div>
      <div class="actions">
        <button class="small" id="saveVersion">Save this session as a version</button>
        <button class="small" id="deployVersion">Deploy the chosen version</button>
        <button class="small" id="deleteVersion">Delete the chosen version</button>
      </div>
    </div>
    <div class="status">
      <span><span id="dot" class="dot"></span> <span id="state">idle</span></span>
      <span id="stage"></span>
      <span id="clock"></span>
    </div>
    <pre id="log">The log will appear here.</pre>
    <div class="artifacts" id="artifacts"></div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
let since = 0, timer = null, polling = false;
const fields = ["task","session","initVersion","versionA","versionB","matchFrames","matchAimSigma","teacher","frames","reds","epochs","batch",
                "deciderHidden","modelHidden","shooterHidden",
                "measurementDrills","measurementSeed","measurementAimSigma",
                "lr","seed","aimSweep","lineTuning","population","generations","evalFrames",
                "opponents","mutation","selfPlayError","elite","crossover","seedVersions",
                "accuracyDrills","accuracyValidationDrills","accuracyRepeats",
                "accuracyValidationRepeats","accuracyError","accuracyPatience",
                "ppoIterations","ppoFrames","ppoEpochs","ppoCriticEpochs","ppoBatch","ppoLr",
                "ppoCriticLr","ppoClip","ppoTargetKL","ppoGamma","ppoLambda","ppoAimSigma",
                "ppoDrills","ppoValidationDrills","ppoDrillRepeats","ppoDrillModelShare",
                "ppoFullFrameEvery",
                "keepGenerations","keepPpoRollouts","maxLogMB",
                "python","engine"];
function config() {
  const c = {};
  for (const f of fields) c[f] = $(f).type === "checkbox" ? $(f).checked : $(f).value;
  c.frames = +c.frames; c.reds = +c.reds; c.epochs = +c.epochs;
  c.deciderHidden = +c.deciderHidden; c.modelHidden = +c.modelHidden;
  c.shooterHidden = +c.shooterHidden;
  c.batch = +c.batch; c.lr = +c.lr; c.seed = +c.seed;
  for (const k of ["population","generations","evalFrames","matchFrames","matchAimSigma","opponents","mutation",
                   "selfPlayError","accuracyDrills","accuracyRepeats","accuracyError",
                   "accuracyValidationDrills","accuracyValidationRepeats","accuracyPatience",
                   "elite","crossover","ppoIterations","ppoFrames","ppoEpochs","ppoCriticEpochs",
                   "ppoBatch","ppoLr","ppoCriticLr","ppoClip","ppoTargetKL","ppoGamma",
                   "ppoLambda","ppoAimSigma","ppoDrills","ppoValidationDrills","ppoDrillRepeats",
                   "ppoDrillModelShare","ppoFullFrameEvery","measurementDrills",
                   "measurementSeed","measurementAimSigma"])
    c[k] = +c[k];
  c.keepGenerations = +c.keepGenerations;
  c.keepPpoRollouts = +c.keepPpoRollouts;
  c.maxLogMB = +c.maxLogMB;
  return c;
}
let root = "";
async function refreshVersions() {
  const d = await (await fetch("/api/versions")).json();
  const box = $("versionList");
  const select = $("initVersion");
  const chosen = select.value;
  const versionA = $("versionA"), versionB = $("versionB");
  const chosenA = versionA.value, chosenB = versionB.value;
  box.innerHTML = "";
  select.innerHTML = '<option value="">Scratch — a new network</option>';
  versionA.innerHTML = '<option value="">Choose a complete version</option>';
  versionB.innerHTML = '<option value="">Choose a complete version</option>';
  const compatible = d.versions.filter(v => v.compatible);
  if (!compatible.length) {
    box.textContent = "none yet — save a session as a version, or run a full training";
    return;
  }
  for (const v of compatible) {
    if (v.hasDecider && v.hasCandidate) {
      for (const target of [versionA, versionB]) {
        const option = document.createElement("option");
        option.value = v.id;
        option.textContent = v.id + (v.hasShooter ? " (Shooter)" : " (legacy)");
        target.appendChild(option);
      }
    }
    const row = document.createElement("label");
    const live = (d.deployed.candidate === v.id || d.deployed.decider === v.id) ? "⚡ " : "";
    row.innerHTML = `<input type="radio" name="version" value="${v.id}" style="width:auto"> ` +
      `${live}${v.id} · ${v.created} · from ${v.parent}`;
    box.appendChild(row);
    const option = document.createElement("option");
    option.value = v.id;
    option.textContent = `${v.id} (from ${v.parent})`;
    option.dataset.hasDecider = String(!!v.hasDecider);
    option.dataset.hasCandidate = String(!!v.hasCandidate);
    option.dataset.hasShooter = String(!!v.hasShooter);
    select.appendChild(option);
  }
  select.value = [...select.options].some(o => o.value === chosen) ? chosen : "";
  versionA.value = [...versionA.options].some(o => o.value === chosenA) ? chosenA : "";
  versionB.value = [...versionB.options].some(o => o.value === chosenB) ? chosenB : "";
  syncEvolution();
}
function restoreActiveConfig(active) {
  if (!active) return;
  for (const field of fields) {
    if (!(field in active) || !$(field)) continue;
    if ($(field).type === "checkbox") $(field).checked = !!active[field];
    else $(field).value = active[field];
  }
  syncEvolution();
}
async function defaults() {
  const d = await (await fetch("/api/config")).json();
  root = d.root; $("python").value = d.python; $("engine").value = d.engine;
  await refreshVersions();
}
const presets = {
  exact:     { task:"full_exact", teacher:"exact", session:"exact-v3-01", frames:14,
               deciderHidden:512, modelHidden:1024, shooterHidden:512 },
  shooterPPO: { task:"shooter_ppo", teacher:"exact", session:"shooter-ppo-v3-01", reds:15,
                ppoIterations:64, ppoFrames:9, ppoEpochs:1, ppoCriticEpochs:8,
                ppoBatch:64, ppoLr:0.00001, ppoCriticLr:0.001, ppoClip:0.1,
                ppoTargetKL:0.02, ppoGamma:0.95, ppoLambda:0.95, ppoAimSigma:0.03 },
  shooterDrillPPO: { task:"shooter_ppo_drills", teacher:"exact",
                     session:"shooter-drill-ppo-v3-01", reds:15,
                     ppoIterations:64, ppoFrames:2, ppoEpochs:1, ppoCriticEpochs:8,
                     ppoBatch:64, ppoLr:0.0000001, ppoCriticLr:0.001, ppoClip:0.1,
                     ppoTargetKL:0.02, ppoGamma:0.95, ppoLambda:0.95, ppoAimSigma:0.03,
                     ppoDrills:240, ppoValidationDrills:80, ppoDrillRepeats:1,
                     ppoDrillModelShare:20, ppoFullFrameEvery:5 },
  shooterSpinDrillPPO: { task:"shooter_spin_ppo_drills", teacher:"exact",
                         session:"shooter-spin-drill-ppo-v3-01", reds:15,
                         ppoIterations:64, ppoFrames:2, ppoEpochs:1, ppoCriticEpochs:8,
                         ppoBatch:64, ppoLr:0.0000001, ppoCriticLr:0.001, ppoClip:0.1,
                         ppoTargetKL:0.02, ppoGamma:0.95, ppoLambda:0.95, ppoAimSigma:0.03,
                         ppoDrills:240, ppoValidationDrills:80, ppoDrillRepeats:1,
                         ppoDrillModelShare:20, ppoFullFrameEvery:5 },
  seedShooterAim: { task:"seed_shooter_aim", session:"shooter-geometry-aim-v3-01" },
  exactPPO:  { task:"full_exact_ppo", teacher:"exact", session:"exact-ppo-v3-01", reds:10,
               ppoIterations:8, ppoFrames:12, ppoEpochs:1, ppoCriticEpochs:8,
               ppoBatch:64, ppoLr:0.00001, ppoCriticLr:0.001, ppoClip:0.1,
               ppoTargetKL:0.02, ppoGamma:0.95, ppoLambda:0.95, ppoAimSigma:0.03 },
  measureVersion: { task:"measure_version", session:"version-measurement",
                    reds:15, measurementDrills:120, measurementSeed:1,
                    measurementAimSigma:0 },
  evolveWin: { task:"evolve_win", session:"evolve-win-v2-01", population:12, generations:8,
               evalFrames:3, opponents:2, mutation:0.06, selfPlayError:0.03, elite:2, crossover:0.35,
               seedVersions:true },
  evolveBreak:{ task:"evolve_break", session:"evolve-break-v2-01", population:12, generations:8,
               evalFrames:3, opponents:2, mutation:0.06, selfPlayError:0.03, elite:2, crossover:0.35,
               seedVersions:true },
  evolveAccuracy:{ task:"evolve_accuracy", session:"evolve-accuracy-v2-01", population:12,
                   generations:20, accuracyDrills:160, accuracyValidationDrills:80,
                   accuracyRepeats:2, accuracyValidationRepeats:1, accuracyError:0,
                   accuracyPatience:20, mutation:0.06, elite:2, crossover:0.35,
                   seedVersions:false },
  match:     { task:"match_versions", session:"version-match-v2-01", reds:10,
               matchFrames:3, matchAimSigma:0.03 },
};
document.querySelectorAll("[data-preset]").forEach(b => b.onclick = () => {
  const p = presets[b.dataset.preset];
  for (const [k,v] of Object.entries(p)) {
    if ($(k).type === "checkbox") $(k).checked = v; else $(k).value = v;
  }
  if (String(p.task).startsWith("evolve_") || p.task === "full_exact_ppo"
      || p.task === "shooter_ppo" || p.task === "shooter_ppo_drills"
      || p.task === "shooter_spin_ppo_drills"
      || p.task === "seed_shooter_aim"
      || p.task === "measure_version") {
    const complete = [...$("initVersion").options].filter(o =>
      o.dataset.hasDecider === "true" && o.dataset.hasCandidate === "true"
      && o.dataset.hasShooter === "true");
    if (complete.length) $("initVersion").value = complete[complete.length - 1].value;
  }
  if (p.task === "match_versions") {
    const complete = [...$("versionA").options].filter(o => o.value);
    if (complete.length) $("versionA").value = complete[complete.length - 1].value;
    if (complete.length > 1) $("versionB").value = complete[complete.length - 2].value;
  }
  syncEvolution();
});
function syncEvolution() {
  const task = $("task").value;
  const on = task.startsWith("evolve_");
  const spinDrillPPO = task === "shooter_spin_ppo_drills";
  const drillPPO = task === "shooter_ppo_drills" || spinDrillPPO;
  const seedsAim = task === "seed_shooter_aim";
  const measuring = task === "measure_version";
  const ppoOn = task === "full_exact_ppo" || task === "shooter_ppo" || drillPPO;
  $("evolutionPanel").classList.toggle("off", !on);
  $("measurementPanel").classList.toggle("off", !measuring);
  $("ppoPanel").classList.toggle("off", !ppoOn);
  $("ppoDrillOptions").style.display = drillPPO ? "block" : "none";
  $("seedAimHint").style.display = seedsAim ? "block" : "none";
  $("matchPanel").classList.toggle("off", task !== "match_versions");
  for (const option of $("initVersion").options) {
    const needsBase = on || ppoOn || seedsAim || measuring;
    const complete = option.dataset.hasDecider === "true"
      && option.dataset.hasCandidate === "true" && option.dataset.hasShooter === "true";
    const usable = !needsBase || !option.value
      || (ppoOn || seedsAim ? complete
          : measuring ? option.dataset.hasShooter === "true"
          : task === "evolve_accuracy" ? option.dataset.hasShooter === "true"
          : option.dataset.hasDecider === "true" || option.dataset.hasCandidate === "true");
    option.disabled = !usable;
    if (!usable && $("initVersion").value === option.value) {
      $("initVersion").value = "";
    }
  }
  if (drillPPO) {
    const iterations = Math.max(1, +$("ppoIterations").value);
    const fullEvery = Math.max(1, +$("ppoFullFrameEvery").value);
    const fullRollouts = Math.floor(iterations / fullEvery);
    const drillRollouts = iterations - fullRollouts;
    const drillSamples = drillRollouts * Math.max(12, +$("ppoDrills").value)
      * Math.max(1, +$("ppoDrillRepeats").value);
    const fullFrames = fullRollouts * Math.max(1, +$("ppoFrames").value);
    $("ppoHint").textContent =
      `This run collects about ${drillSamples} drill transitions and ${fullFrames} full-frame training ` +
      `frames. ${Math.max(0, Math.min(100, +$("ppoDrillModelShare").value))}% of drill requests come ` +
      `from the frozen Model; the rest use Exact's proposed geometry and cue-ball target. PPO updates ` +
      `Shooter only. Validation uses ${Math.max(12, +$("ppoValidationDrills").value)} independent drills, ` +
      `followed by ${Math.max(1, +$("ppoFrames").value)} evaluation frames against Exact. ` +
      (spinDrillPPO
        ? `Every retained drill requires strong side, vertical or combined spin and a verified pot.`
        : ``);
  } else if (ppoOn) {
    const totalFrames = Math.max(1, +$("ppoIterations").value) * Math.max(1, +$("ppoFrames").value);
    $("ppoHint").textContent =
      `This run plays ${totalFrames} training frames plus a final ${Math.max(1, +$("ppoFrames").value)}-frame `
      + (task === "shooter_ppo"
          ? `evaluation. Exact occupies the opposite seat. PPO updates Shooter only; Decider and Model are frozen.`
          : `evaluation. Exact occupies the opposite seat. PPO updates Model and Shooter; Decider is frozen.`);
  } else {
    $("ppoHint").textContent = "Choose the PPO task to see the rollout budget.";
  }
  if (!on) {
    $("evolutionHint").textContent = "Used by the Evolve modes; the other tasks ignore these fields.";
    return;
  }
  if (task === "evolve_accuracy") {
    const perGeneration = Math.max(12, +$("accuracyDrills").value)
      * Math.max(1, +$("accuracyRepeats").value)
      + Math.max(12, +$("accuracyValidationDrills").value)
      * Math.max(1, +$("accuracyValidationRepeats").value);
    const shots = Math.max(1, +$("population").value)
      * Math.max(1, +$("generations").value) * perGeneration;
    $("evolutionHint").textContent =
      `This run plays at most about ${shots} fixed accuracy shots. Only the stroke model evolves; the ` +
      `decider stays fixed. Training and independently seeded validation must both improve before a new ` +
      `champion is accepted.`;
    return;
  }
  const frames = Math.max(1, +$("population").value) * Math.max(1, +$("generations").value)
    * Math.max(1, +$("evalFrames").value)
    * (task === "evolve_win" ? Math.max(1, +$("opponents").value) : 1);
  $("evolutionHint").textContent =
    `This run measures about ${frames} frames. Win-selected means frames won against the current ` +
    `champion and peers; break-selected means the highest break in self-play. Frames run at the same ` +
    `speed as a normal computer game, so budget hours, not minutes. Self-play aim σ is added to every ` +
    `shot; 0.03° is the historical default.`;
}
$("task").addEventListener("change", syncEvolution);
for (const id of ["population","generations","evalFrames","opponents",
                  "accuracyDrills","accuracyValidationDrills","accuracyRepeats",
                  "accuracyValidationRepeats","ppoIterations","ppoFrames","ppoDrills",
                  "ppoValidationDrills","ppoDrillRepeats","ppoDrillModelShare","ppoFullFrameEvery"])
  $(id).addEventListener("input", syncEvolution);
async function poll(replace = false) {
  if (polling) return null;
  polling = true;
  try {
    const r = await (await fetch("/api/status?since=" + since, {cache:"no-store"})).json();
    if (r.lines && r.lines.length) {
      const text = r.lines.join("\n");
      $("log").textContent = replace ? text : $("log").textContent + (since ? "\n" : "") + text;
      $("log").scrollTop = $("log").scrollHeight;
      since = r.next;
    }
    if (r.config && Object.keys(r.config).length) restoreActiveConfig(r.config);
    $("state").textContent = r.running ? "running" : (r.finished ? (r.returncode === 0 ? "done" : "stopped") : "idle");
    $("dot").className = "dot " + (r.running ? "run" : (r.finished && r.returncode === 0 ? "ok" : (r.finished ? "bad" : "")));
    $("stage").textContent = r.stage || "";
    $("artifacts").textContent = r.artifacts && r.artifacts.length ? "Session files: " + r.artifacts.join("  ·  ") : "";
    if (r.started) { const s = Math.max(0, Date.now()/1000 - r.started); $("clock").textContent = s.toFixed(0) + " s"; }
    if (r.running) {
      if (!timer) timer = setInterval(() => poll(false), 700);
    } else {
      clearInterval(timer); timer = null; refreshVersions();
    }
    return r;
  } catch (error) {
    $("state").textContent = "disconnected";
    $("dot").className = "dot bad";
    $("stage").textContent = "The Studio stopped answering; retrying at this URL…";
    if (!timer) timer = setInterval(() => poll(false), 2000);
    return null;
  } finally {
    polling = false;
  }
}
async function start(taskOverride) {
  if (taskOverride) $("task").value = taskOverride;
  $("log").textContent = ""; since = 0;
  try {
    const res = await fetch("/api/run", { method:"POST", headers:{"Content-Type":"application/json"},
                                          body: JSON.stringify(config()) });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      $("log").textContent = body.error || `The studio returned HTTP ${res.status}.`;
      return;
    }
    if (body.started === false) {
      $("log").textContent = body.error || "The run did not start.";
      return;
    }
    await poll(true);
    if (!timer) timer = setInterval(() => poll(false), 700);
  } catch (error) {
    $("log").textContent = `Could not reach the Studio: ${error}`;
  }
}
$("run").onclick = () => start();
$("setup").onclick = () => {
  if (root) $("python").value = root + "/AI/.venv/bin/python";
  start("setup_python");
};
$("stop").onclick = () => fetch("/api/stop", { method:"POST", headers:{"Content-Type":"application/json"}, body:"{}" });
$("reveal").onclick = () => fetch("/api/reveal", { method:"POST", headers:{"Content-Type":"application/json"},
                                                   body: JSON.stringify(config()) });
$("deploy").onclick = () => start("deploy");
$("saveVersion").onclick = () => start("save_version");
$("deployVersion").onclick = async () => {
  const chosen = document.querySelector('input[name="version"]:checked');
  if (!chosen) { $("log").textContent = "Choose a version in the list first."; return; }
  const r = await (await fetch("/api/deploy", { method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({id: chosen.value}) })).json();
  $("log").textContent = r.ok
    ? `Deployed ${chosen.value}. Start a new Exact + Deep Learned game.`
    : "That version could not be deployed.";
  refreshVersions();
};
$("deleteVersion").onclick = async () => {
  const chosen = document.querySelector('input[name="version"]:checked');
  if (!chosen) { $("log").textContent = "Choose a version in the list first."; return; }
  if (!confirm(`Delete ${chosen.value}? The model files in that version are removed.`)) return;
  const r = await (await fetch("/api/delete_version", { method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({id: chosen.value}) })).json();
  $("log").textContent = r.ok ? `Deleted ${chosen.value}.` : (r.error || "Could not delete it.");
  refreshVersions();
};
$("check").onclick = async () => {
  $("log").textContent = "Checking the training environment…\n";
  const r = await (await fetch("/api/check", { method:"POST", headers:{"Content-Type":"application/json"},
                                               body: JSON.stringify(config()) })).json();
  $("log").textContent += r.log + "\n" + (r.ok ? "Ready to train."
    : "The check failed — the log above says why (missing packages, or Core ML conversion unavailable).");
};
defaults().then(async () => {
  syncEvolution();
  const status = await poll(true);
  if (!status || (!status.running && !status.finished)) {
    $("log").textContent = "Ready. Pick a preset, then Run.";
  }
});
</script>
</body>
</html>
"""


def main() -> None:
    existing = []
    for candidate in range(PORT, PORT + 20):
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{candidate}/api/health", timeout=0.25
            ) as response:
                health = json.loads(response.read())
            existing.append((candidate, health))
        except (OSError, ValueError, urllib.error.URLError):
            continue
    if existing:
        port, health = next(
            ((candidate, data) for candidate, data in existing if data.get("running")),
            existing[0])
        print(f"Training Studio is already running at http://127.0.0.1:{port}/")
        threading.Timer(0.4, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
        return

    httpd = None
    port = PORT
    for candidate in range(PORT, PORT + 20):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if httpd is None:
        print(f"No port between {PORT} and {PORT + 19} was free.")
        return
    print(f"Training Studio: http://127.0.0.1:{port}/")
    threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
