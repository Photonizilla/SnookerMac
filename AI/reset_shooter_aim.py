#!/usr/bin/env python3
"""Initialise a Shooter to follow the selected geometry with zero aim correction.

Only the two final output channels for the relative aim vector are reset. The learned power, side spin,
vertical spin and lift channels keep their existing weights, and the architecture's existing 0.25-radian
correction range is unchanged.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import torch

from train_shooter_net import ShooterNet, convert


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("init", help="input Shooter torch checkpoint")
    parser.add_argument("out", help="output .mlpackage path; torch weights are written beside it")
    parser.add_argument("--no-coreml", action="store_true")
    args = parser.parse_args()

    state = torch.load(args.init, map_location="cpu")
    hidden = int(state["layers.0.weight"].shape[0])
    features = int(state["layers.0.weight"].shape[1])
    model = ShooterNet(features, hidden)
    model.load_state_dict(state)

    probe = torch.zeros(1, features, dtype=torch.float32)
    with torch.no_grad():
        before = model(probe).clone()
        # ShooterNet's first two outputs are [sin(turn), cos(turn)]. Zeroing their final
        # convolution rows makes that vector exactly [0, 1], hence a zero angular correction.
        model.head.weight[0:2].zero_()
        model.head.bias[0:2].zero_()
        after = model(probe)

    if float(after[:, 0].abs().max()) > 1e-6 or float(after[:, 1].min()) < 1 - 1e-5:
        raise SystemExit("failed to reset the Shooter aim residual to zero")
    retained = (before[:, 2:] - after[:, 2:]).abs().max()
    if float(retained) > 1e-7:
        raise SystemExit("resetting the aim residual changed another Shooter control")

    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), str(output) + ".pt")
    if not args.no_coreml:
        convert(model, features, str(output))
    print("Shooter aim correction reset to zero; power, spin and lift were preserved")
    print("the existing 0.25 radian aim-correction range is unchanged")


if __name__ == "__main__":
    main()
