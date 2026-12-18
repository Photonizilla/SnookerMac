#!/usr/bin/env python3
"""Summarise a Studio accuracy report for version comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

RADII = (26.25, 50.0, 100.0, 150.0, 250.0)


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    at = (len(ordered) - 1) * fraction
    low = int(at)
    high = min(len(ordered) - 1, low + 1)
    weight = at - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("report")
    parser.add_argument("--label", default="")
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    source = json.loads(Path(args.report).read_text())
    drills = source["drills"]
    count = len(drills)
    attempted = sum(bool(row.get("attempted")) for row in drills)
    pots = sum(bool(row.get("targetPotted")) for row in drills)
    first = sum(bool(row.get("targetFirstContact")) for row in drills)
    fouls = sum(bool(row.get("foul")) for row in drills)
    cue_off = sum(bool(row.get("cueBallPotted")) for row in drills)
    distances = [
        float(row["cueBallTargetDistance"]) for row in drills
        if row.get("cueBallTargetDistance") is not None
    ]

    position = {}
    for radius in RADII:
        on_table = sum(
            row["cueBallTargetDistance"] <= radius and not row["cueBallPotted"]
            for row in drills if row.get("cueBallTargetDistance") is not None)
        clean_pots = sum(
            row["cueBallTargetDistance"] <= radius
            and not row["cueBallPotted"] and row["targetPotted"]
            for row in drills if row.get("cueBallTargetDistance") is not None)
        position[f"{radius:g}"] = {
            "radiusMm": radius,
            "onTableCount": on_table,
            "onTableRate": on_table / max(1, count),
            "cleanPotCount": clean_pots,
            "cleanPotRate": clean_pots / max(1, count),
        }

    summary = {
        "label": args.label or source.get("model", ""),
        "report": str(Path(args.report).resolve()),
        "drills": count,
        "attempted": attempted,
        "positional": {
            "cueBallInOffCount": cue_off,
            "cueBallInOffRate": cue_off / max(1, count),
            "medianErrorMm": percentile(distances, 0.50),
            "p75ErrorMm": percentile(distances, 0.75),
            "p90ErrorMm": percentile(distances, 0.90),
            "byRadius": position,
        },
        "potting": {
            "firstContactCount": first,
            "firstContactRate": first / max(1, count),
            "targetPotCount": pots,
            "targetPotRate": pots / max(1, count),
        },
        "rules": {
            "foulCount": fouls,
            "foulRate": fouls / max(1, count),
        },
    }

    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(summary, indent=2))

    print(f"measurement: {summary['label']}")
    print(f"  drills {count}, attempts {attempted}")
    print(f"  target pots {pots}/{count} ({100 * summary['potting']['targetPotRate']:.1f}%)")
    print(f"  fouls       {fouls}/{count} ({100 * summary['rules']['foulRate']:.1f}%)")
    print(f"  cue in-off  {cue_off}/{count} ({100 * summary['positional']['cueBallInOffRate']:.1f}%)")
    print(f"  target error median {summary['positional']['medianErrorMm']:.1f} mm, "
          f"p75 {summary['positional']['p75ErrorMm']:.1f} mm, "
          f"p90 {summary['positional']['p90ErrorMm']:.1f} mm")
    for radius, result in position.items():
        print(f"  within {radius:>6} mm: on table {100 * result['onTableRate']:5.1f}%, "
              f"clean pot {100 * result['cleanPotRate']:5.1f}%")


if __name__ == "__main__":
    main()
