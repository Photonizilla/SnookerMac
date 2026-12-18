#!/usr/bin/env python3
"""Bounded retention for repeatable training-runtime artifacts.

This deliberately never removes deployable session models, datasets or saved versions. It prunes files that
can be regenerated: evolution generations/results, PPO rollout pairs, stale ``Evolution-*`` scratch runs,
and oversized live logs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
from pathlib import Path


def _numbered(paths: list[Path], pattern: str) -> list[tuple[int, Path]]:
    found = []
    for path in paths:
        match = re.fullmatch(pattern, path.name)
        if match:
            found.append((int(match.group(1)), path))
    return sorted(found)


def prune_ppo(folder: Path, keep: int) -> list[Path]:
    ppo = folder / "PPO"
    if not ppo.is_dir():
        return []
    groups: dict[int, list[Path]] = {}
    for path in ppo.iterdir():
        match = re.fullmatch(r"rollout-(\d+)(?:-model)?\.(?:bin|json)", path.name)
        if match:
            groups.setdefault(int(match.group(1)), []).append(path)
    removed = []
    for _, paths in sorted(groups.items())[:-max(1, keep)]:
        for path in paths:
            if path.is_file():
                path.unlink()
                removed.append(path)
    return removed


def prune_evolution(folder: Path, keep: int) -> list[Path]:
    root = folder / "Evolution"
    removed: list[Path] = []
    generations = root / "generations"
    results = root / "results"
    if generations.is_dir():
        numbered = _numbered([p for p in generations.iterdir() if p.is_dir()],
                             r"gen-(\d+)")
        for _, path in numbered[:-max(1, keep)]:
            shutil.rmtree(path)
            removed.append(path)
            result = results / path.name
            if result.is_dir():
                shutil.rmtree(result)
                removed.append(result)
    removed += deduplicate_accuracy_networks(folder)
    # A previous `--fresh` implementation renamed runs to Evolution-*; once an active Evolution exists these
    # are stale scratch trees and can be reclaimed.
    if root.is_dir():
        for stale in folder.glob("Evolution-*"):
            if stale.is_dir():
                shutil.rmtree(stale)
                removed.append(stale)
    return removed


def deduplicate_accuracy_networks(folder: Path) -> list[Path]:
    """Share frozen Decider/Model files from every accuracy-evolution individual."""
    root = folder / "Evolution"
    try:
        manifest = json.loads((root / "population.json").read_text())
    except Exception:  # noqa: BLE001
        return []
    if manifest.get("mode") != "accuracy":
        return []
    common = root / "common"
    removed: list[Path] = []
    expected = [common / f"{name}{suffix}" for name in ("Decider", "Model")
                for suffix in (".mlmodelc", ".mlpackage.pt")]
    if not all(path.exists() for path in expected):
        if common.exists():
            shutil.rmtree(common)
        common.mkdir(parents=True)
        for name in ("Decider", "Model"):
            source_model = folder / f"{name}.mlmodelc"
            source_weights = folder / f"{name}.mlpackage.pt"
            if not source_model.is_dir() or not source_weights.is_file():
                shutil.rmtree(common)
                return []
            shutil.copytree(source_model, common / f"{name}.mlmodelc")
            shutil.copy2(source_weights, common / f"{name}.mlpackage.pt")
    targets = [root / "champion"]
    if (root / "generations").is_dir():
        targets += [p for p in (root / "generations").iterdir() if p.is_dir()]
        targets = [p for target in targets
                   for p in ([target] if target.name == "champion"
                             else [child for child in target.iterdir() if child.is_dir()])]
    for individual in targets:
        if not individual.is_dir():
            continue
        for name in ("Decider", "Model"):
            for filename in (f"{name}.mlmodelc", f"{name}.mlpackage.pt"):
                destination = individual / filename
                source = common / filename
                if destination.is_symlink():
                    continue
                if destination.is_dir():
                    shutil.rmtree(destination)
                    removed.append(destination)
                elif destination.is_file():
                    destination.unlink()
                    removed.append(destination)
                os.symlink(source, destination,
                           target_is_directory=filename.endswith(".mlmodelc"))
    return removed


def trim_log(path: Path, max_bytes: int) -> list[Path]:
    if not path.is_file() or path.stat().st_size <= max_bytes:
        return []
    retained = path.read_bytes()[-max_bytes:]
    # Begin on a line boundary where possible.
    newline = retained.find(b"\n")
    if newline >= 0:
        retained = retained[newline + 1:]
    path.write_bytes(b"[older log output removed by runtime retention]\n" + retained)
    return [path]


def prune_session(folder: Path, keep_ppo: int = 2, keep_generations: int = 2,
                  max_log_bytes: int = 8 * 1024 * 1024) -> list[Path]:
    if not folder.is_dir():
        return []
    removed: list[Path] = []
    removed += prune_ppo(folder, keep_ppo)
    removed += prune_evolution(folder, keep_generations)
    removed += trim_log(folder / "training-studio.log", max_log_bytes)
    # Finder metadata is never part of training.
    for path in folder.rglob(".DS_Store"):
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", required=True)
    parser.add_argument("--keep-ppo", type=int, default=2)
    parser.add_argument("--keep-generations", type=int, default=2)
    parser.add_argument("--max-log-mib", type=float, default=8)
    args = parser.parse_args()
    removed = prune_session(
        Path(args.session).expanduser().resolve(),
        keep_ppo=max(1, args.keep_ppo),
        keep_generations=max(1, args.keep_generations),
        max_log_bytes=max(64 * 1024, int(args.max_log_mib * 1024 * 1024)),
    )
    print(f"runtime retention removed {len(removed)} item(s)")


if __name__ == "__main__":
    main()
