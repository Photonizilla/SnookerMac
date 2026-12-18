#!/usr/bin/env python3
"""Population evolution for the three-network player.

A genome contains `Decider`, `Model` and `Shooter` weights. Accuracy mode mutates Shooter only against
fixed Model+Decider; win and break modes mutate all three together.

The Studio drives the run:

    evolve_stack.py init   --dir .../Evolution ...
    evolve_stack.py breed  --dir .../Evolution --generation 0 ...
    evolve_stack.py finish --dir .../Evolution --session ...
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evolve_decider import (  # noqa: E402
    accuracy_champion_is_better, accuracy_metrics, break_metrics, crossover_state, describe,
    fingerprint_genome, is_better, load_state, mutate_state, rankings, save_state,
    tournament, win_metrics, write_json,
)
from train_candidate_net import CandidateNet, convert as convert_model  # noqa: E402
from train_decider_net import DeciderNet, convert as convert_decider  # noqa: E402
from train_shooter_net import ShooterNet, convert as convert_shooter  # noqa: E402
from prune_runtime import prune_evolution  # noqa: E402


def state_for(path: Path) -> dict | None:
    return load_state(path) if path.is_file() else None


def genome_from_folder(folder: Path) -> dict:
    return {
        "decider": load_state(folder / "Decider.mlpackage.pt"),
        "model": load_state(folder / "Model.mlpackage.pt"),
        "shooter": load_state(folder / "Shooter.mlpackage.pt"),
    }


def variant(genome: dict, sigma: float, rng: np.random.Generator, mode: str) -> dict:
    if mode == "accuracy":
        return {
            "decider": genome["decider"],
            "model": genome["model"],
            "shooter": mutate_state(genome["shooter"], sigma, rng),
        }
    return {key: mutate_state(value, sigma, rng) for key, value in genome.items()}


def cross(left: dict, right: dict, rng: np.random.Generator, mode: str) -> dict:
    if mode == "accuracy":
        return {
            "decider": left["decider"],
            "model": left["model"],
            "shooter": crossover_state(left["shooter"], right["shooter"], rng),
        }
    return {key: crossover_state(left[key], right[key], rng) for key in left}


def compile_model(package: Path, folder: Path, name: str) -> None:
    result = subprocess.run(["xcrun", "coremlcompiler", "compile", str(package), str(folder)],
                            capture_output=True, text=True)
    if result.returncode != 0 or not (folder / f"{name}.mlmodelc").is_dir():
        raise SystemExit(f"could not compile {name}: {result.stdout}\n{result.stderr}")


def export_one(state: dict, kind: str, folder: Path) -> None:
    conv_key = "layers.0.weight" if "layers.0.weight" in state else "layers.weight"
    features = int(state[conv_key].shape[1])
    hidden = int(state[conv_key].shape[0])
    name = {"decider": "Decider", "model": "Model", "shooter": "Shooter"}[kind]
    save_state(state, folder / f"{name}.mlpackage.pt")
    package = folder / f"{name}.mlpackage"
    shutil.rmtree(package, ignore_errors=True)
    if kind == "decider":
        model, convert = DeciderNet(features, hidden), convert_decider
    elif kind == "model":
        model, convert = CandidateNet(features, hidden), convert_model
    else:
        model, convert = ShooterNet(features, hidden), convert_shooter
    model.load_state_dict(state)
    model.eval()
    convert(model, features, str(package))
    compile_model(package, folder, name)
    shutil.rmtree(package, ignore_errors=True)


def export_genome(genome: dict, folder: Path, record: dict) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    for kind in ("decider", "model", "shooter"):
        export_one(genome[kind], kind, folder)
    return {
        **record,
        "folder": str(folder),
        "deciderWeights": str(folder / "Decider.mlpackage.pt"),
        "modelWeights": str(folder / "Model.mlpackage.pt"),
        "shooterWeights": str(folder / "Shooter.mlpackage.pt"),
    }


def link_shared_networks(folder: Path, shared: Path) -> None:
    """Link the frozen Decider and Model into an accuracy-evolution individual."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("Decider", "Model"):
        for filename in (f"{name}.mlmodelc", f"{name}.mlpackage.pt"):
            destination = folder / filename
            if destination.exists() or destination.is_symlink():
                if destination.is_dir() and not destination.is_symlink():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            os.symlink(shared / filename, destination,
                       target_is_directory=filename.endswith(".mlmodelc"))


def export_accuracy_genome(genome: dict, folder: Path, record: dict, shared: Path) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    export_one(genome["shooter"], "shooter", folder)
    link_shared_networks(folder, shared)
    return {
        **record,
        "folder": str(folder),
        "deciderWeights": str(folder / "Decider.mlpackage.pt"),
        "modelWeights": str(folder / "Model.mlpackage.pt"),
        "shooterWeights": str(folder / "Shooter.mlpackage.pt"),
    }


def resolve_base(arguments) -> tuple[Path, Path, Path, str]:
    base = Path(arguments.base).expanduser().resolve()
    folder = base if base.is_dir() else base.parent
    decider = folder / "Decider.mlpackage.pt"
    model = Path(arguments.model).expanduser().resolve() if arguments.model \
        else folder / "Model.mlpackage.pt"
    shooter = Path(arguments.shooter).expanduser().resolve() if arguments.shooter \
        else folder / "Shooter.mlpackage.pt"
    for path in (decider, model, shooter):
        if not path.is_file():
            raise SystemExit(f"missing genome weights: {path}")
    return decider, model, shooter, arguments.base_label or folder.name


def command_init(arguments) -> int:
    root = Path(arguments.dir).expanduser().resolve()
    if root.exists() and any(root.iterdir()):
        if not arguments.fresh:
            raise SystemExit(f"{root} already exists")
        shutil.rmtree(root)
    for stale in root.parent.glob("Evolution-*"):
        if stale.is_dir():
            shutil.rmtree(stale)
    root.mkdir(parents=True, exist_ok=True)
    decider, model, shooter, label = resolve_base(arguments)
    base = {"decider": load_state(decider), "model": load_state(model),
            "shooter": load_state(shooter)}
    rng = np.random.default_rng(arguments.seed)
    population = max(2, int(arguments.population))
    genomes = [base]
    while len(genomes) < population:
        genomes.append(variant(base, arguments.mutation, rng, arguments.mode))
    records = []
    shared = root / "common"
    if arguments.mode == "accuracy":
        export_one(base["decider"], "decider", shared)
        export_one(base["model"], "model", shared)
    for index, genome in enumerate(genomes):
        folder = root / "generations" / "gen-000" / f"individual-{index:03d}"
        record = {
            "index": index, "id": f"gen-000/individual-{index:03d}",
            "origin": "base" if index == 0 else "mutation of base",
            "parent": label,
        }
        records.append(export_accuracy_genome(genome, folder, record, shared)
                       if arguments.mode == "accuracy"
                       else export_genome(genome, folder, record))
    write_json(root / "generations" / "gen-000" / "generation.json",
               {"index": 0, "individuals": records})
    write_json(root / "population.json", {
        "mode": arguments.mode, "population": population, "generations": arguments.generations,
        "mutation": arguments.mutation, "elite": arguments.elite,
        "crossover": arguments.crossover, "seed": arguments.seed,
        "patience": arguments.patience, "base": label,
        "keepGenerations": arguments.keep_generations,
        "created": time.strftime("%Y-%m-%d %H:%M"), "hasModel": True, "hasShooter": True,
    })
    print(f"created generation 0: {population} {arguments.mode}-selected genomes from {label}")
    return 0


def generation_records(root: Path, generation: int) -> list[dict]:
    path = root / "generations" / f"gen-{generation:03d}" / "generation.json"
    return json.loads(path.read_text()).get("individuals", [])


def command_breed(arguments) -> int:
    root = Path(arguments.dir).expanduser().resolve()
    manifest = json.loads((root / "population.json").read_text())
    generation = int(arguments.generation)
    ranked = rankings(root, generation, manifest)
    mode = manifest["mode"]
    describe(ranked, mode)
    records = generation_records(root, generation)
    by_id = {row["id"]: row for row in records}
    best = ranked[0]
    current = {}
    champion_file = root / "champion.json"
    if champion_file.is_file():
        current = json.loads(champion_file.read_text())
    improved = (accuracy_champion_is_better(best, current) if mode == "accuracy"
                else is_better(best, current))
    if improved:
        current = best
        write_json(champion_file, current)
        champion_folder = root / "champion"
        shutil.rmtree(champion_folder, ignore_errors=True)
        shutil.copytree(Path(best["folder"]), champion_folder)

    population = int(manifest["population"])
    rng = np.random.default_rng(int(manifest["seed"]) + 1009 * (generation + 1))
    elite = max(1, min(int(manifest["elite"]), population))
    next_generation = generation + 1
    genomes: list[tuple[dict, str, str]] = []
    champion_folder = root / "champion"
    champion_genome = genome_from_folder(champion_folder if champion_folder.is_dir()
                                         else Path(best["folder"]))
    genomes.append((champion_genome, "champion", current.get("id", best["id"])))
    for row in ranked:
        if len(genomes) >= elite:
            break
        genomes.append((genome_from_folder(Path(row["folder"])), "elite", row["id"]))
    while len(genomes) < population:
        if rng.random() < float(manifest["crossover"]) and len(ranked) > 1:
            first = tournament(ranked, rng)
            second = tournament(ranked, rng)
            child = cross(genome_from_folder(Path(first["folder"])),
                          genome_from_folder(Path(second["folder"])),
                          rng, mode)
            origin, parent = f"crossover {first['id']} x {second['id']}", f"{first['id']} + {second['id']}"
        else:
            source = tournament(ranked, rng)
            child = variant(genome_from_folder(Path(source["folder"])),
                            float(manifest["mutation"]), rng, mode)
            origin, parent = f"mutation of {source['id']}", source["id"]
        genomes.append((child, origin, parent))

    output = []
    shared = root / "common"
    for index, (genome, origin, parent) in enumerate(genomes):
        folder = root / "generations" / f"gen-{next_generation:03d}" / f"individual-{index:03d}"
        record = {
            "index": index, "id": f"gen-{next_generation:03d}/individual-{index:03d}",
            "origin": origin, "parent": parent,
        }
        output.append(export_accuracy_genome(genome, folder, record, shared)
                      if mode == "accuracy"
                      else export_genome(genome, folder, record))
    write_json(root / "generations" / f"gen-{next_generation:03d}" / "generation.json",
               {"index": next_generation, "individuals": output})
    prune_evolution(root.parent, keep=max(1, int(manifest.get("keepGenerations", 2))))
    print(f"wrote generation {next_generation:03d} with {population} individuals")
    return 0


def command_finish(arguments) -> int:
    root = Path(arguments.dir).expanduser().resolve()
    session = Path(arguments.session).expanduser().resolve()
    champion = root / "champion"
    if not champion.is_dir():
        raise SystemExit("no champion has been selected")
    for name in ("Decider", "Model", "Shooter"):
        shutil.rmtree(session / f"{name}.mlmodelc", ignore_errors=True)
        shutil.copytree(champion / f"{name}.mlmodelc", session / f"{name}.mlmodelc")
        shutil.copy2(champion / f"{name}.mlpackage.pt", session / f"{name}.mlpackage.pt")
    print(f"champion copied to {session}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("--dir", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--model")
    p.add_argument("--shooter")
    p.add_argument("--base-label")
    p.add_argument("--population", type=int, default=12)
    p.add_argument("--generations", type=int, default=8)
    p.add_argument("--mutation", type=float, default=0.06)
    p.add_argument("--elite", type=int, default=2)
    p.add_argument("--crossover", type=float, default=0.35)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--mode", choices=["win", "break", "accuracy"], required=True)
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--stroke-only", action="store_true")
    p.add_argument("--drills")
    p.add_argument("--patience", type=int, default=20)
    p.add_argument("--keep-generations", type=int, default=2)
    p.add_argument("--stroke")
    p.add_argument("--seed-version", action="append", default=[])
    p.set_defaults(fn=command_init)
    p = sub.add_parser("breed")
    p.add_argument("--dir", required=True)
    p.add_argument("--generation", type=int, required=True)
    p.add_argument("--last", action="store_true")
    p.set_defaults(fn=command_breed)
    p = sub.add_parser("finish")
    p.add_argument("--dir", required=True)
    p.add_argument("--session", required=True)
    p.set_defaults(fn=command_finish)
    arguments = parser.parse_args()
    return arguments.fn(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
