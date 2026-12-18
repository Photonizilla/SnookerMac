#!/usr/bin/env python3
"""Trains the neural Shooter.

Model supplies a winning geometric candidate and a desired final cue-ball position. Shooter reads the
full position, decision history, candidate and target, then predicts bounded residual corrections to the
candidate's aim, power, side spin, vertical spin and lift. Starting from a valid candidate keeps the
initial policy physically meaningful as well as giving PPO a useful exploration centre.

    Snooker --ai-export-candidates /tmp/shooter.bin --frames 30 --exact --throat-positions
    python3 train_shooter_net.py /tmp/shooter.bin /tmp/Shooter.mlpackage

The dataset is `SNOOKERST4`. Only rows where Model's candidate matches the teacher's choice are used for
the stroke regression.
"""

import argparse
import struct
import time

import numpy as np
import torch
import torch.nn as nn

MAGIC = b"SNOOKERST4"
STATE_INPUTS = 152
HISTORY_INPUTS = 160
CANDIDATE_FIELDS = 39
INPUTS = STATE_INPUTS + HISTORY_INPUTS + CANDIDATE_FIELDS
TARGET = 2
SHOT = 6


def read_dataset(path):
    blob = open(path, "rb").read()
    if blob[:10] != MAGIC:
        raise SystemExit(f"{path} is not a Shooter dataset (it starts with {blob[:10]!r})")
    count, stride = struct.unpack_from("<II", blob, 10)
    rows = np.frombuffer(blob, dtype="<f4", offset=18, count=count * stride).reshape(count, stride)
    inputs = rows[:, :INPUTS].copy()
    rest = rows[:, INPUTS:]
    label = rest[:, 0].copy()
    target = rest[:, 1:1 + TARGET].copy()
    shot = rest[:, 1 + TARGET:1 + TARGET + SHOT].copy()
    outcomes = rest[:, 1 + TARGET + SHOT:].copy()
    return inputs, label, target, shot, outcomes


class ShooterNet(nn.Module):
    def __init__(self, features, hidden):
        super().__init__()
        self.layers = nn.Sequential(
            nn.Conv1d(features, hidden, kernel_size=1), nn.ReLU(),
            nn.Conv1d(hidden, hidden, kernel_size=1), nn.ReLU(),
            nn.Conv1d(hidden, hidden // 2, kernel_size=1), nn.ReLU(),
        )
        self.head = nn.Conv1d(hidden // 2, SHOT, kernel_size=1)
        self.cue_target_head = nn.Conv1d(hidden // 2, 2, kernel_size=1)
        self.pot_head = nn.Conv1d(hidden // 2, 1, kernel_size=1)
        self.foul_head = nn.Conv1d(hidden // 2, 1, kernel_size=1)
        nn.init.zeros_(self.head.weight)
        nn.init.zeros_(self.head.bias)

    def features(self, x):
        return self.layers(x.unsqueeze(-1))

    def outputs(self, x, include_aux=False):
        features = self.features(x)
        candidate = x[:, STATE_INPUTS + HISTORY_INPUTS:
                     STATE_INPUTS + HISTORY_INPUTS + CANDIDATE_FIELDS]
        base_power = candidate[:, 2:3].clamp(1e-5, 1 - 1e-5)
        base_side = candidate[:, 3:4].clamp(-1 + 1e-5, 1 - 1e-5)
        base_vertical = candidate[:, 4:5].clamp(-1 + 1e-5, 1 - 1e-5)
        base_lift = candidate[:, 5:6].clamp(1e-5, 1 - 1e-5)
        base_power_logit = torch.log(base_power) - torch.log(1 - base_power)
        base_side_atanh = torch.log(1 + base_side) - torch.log(1 - base_side)
        base_vertical_atanh = torch.log(1 + base_vertical) - torch.log(1 - base_vertical)
        base_lift_logit = torch.log(base_lift) - torch.log(1 - base_lift)
        residual = torch.tanh(self.head(features).squeeze(-1))
        # The deployed Shooter interface defines output 0/1 as a turn relative to the candidate line.
        # A zero residual therefore starts at turn zero instead of reproducing the absolute line.
        zero = residual[:, 0:1] * 0
        base_aim = torch.cat([zero, zero + 1], dim=1)
        aim = base_aim + 0.25 * residual[:, 0:2]
        aim = aim / (aim.norm(dim=1, keepdim=True) + 1e-6)
        shot = torch.cat([
            aim,
            torch.sigmoid(base_power_logit + 0.5 * residual[:, 2:3]),
            torch.tanh(base_side_atanh + 0.5 * residual[:, 3:4]),
            torch.tanh(base_vertical_atanh + 0.5 * residual[:, 4:5]),
            torch.sigmoid(base_lift_logit + 0.5 * residual[:, 5:6]),
        ], dim=1)
        if not include_aux:
            return shot
        cue_target = torch.sigmoid(self.cue_target_head(features).squeeze(-1))
        pot_logit = self.pot_head(features).squeeze(-1).squeeze(-1)
        foul_logit = self.foul_head(features).squeeze(-1).squeeze(-1)
        return shot, cue_target, pot_logit, foul_logit

    def forward(self, x):
        return self.outputs(x, include_aux=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset")
    parser.add_argument("out")
    parser.add_argument("--validation", help="independent positional dataset; defaults to a row split")
    parser.add_argument("--epochs", type=int, default=240)
    parser.add_argument("--hidden", type=int, default=192)
    parser.add_argument("--batch", type=int, default=64)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--init")
    parser.add_argument("--no-coreml", action="store_true")
    args = parser.parse_args()
    torch.manual_seed(args.seed)

    features, label, target, shot, outcomes = read_dataset(args.dataset)
    if args.validation:
        vfeatures, vlabel, vtarget, vshot, voutcomes = read_dataset(args.validation)
    else:
        vfeatures = vlabel = vtarget = vshot = voutcomes = None
    chosen = label > 0.5
    if chosen.sum() < 2:
        raise SystemExit("the dataset has fewer than two teacher-chosen candidates")
    # Train on every candidate/target pairing, not only the teacher's winner. At inference Model may
    # score a different geometry first, and Shooter still has to turn that geometry into the stroke that
    # reaches the same target. Positive teacher rows carry full weight; alternatives provide coverage.
    x = np.concatenate([features, target], axis=1)
    y = shot.copy()

    candidate_offset = STATE_INPUTS + HISTORY_INPUTS
    candidate_angle = np.arctan2(features[:, candidate_offset], features[:, candidate_offset + 1])
    target_angle = np.arctan2(y[:, 0], y[:, 1])
    turn = (target_angle - candidate_angle + np.pi) % (2 * np.pi) - np.pi
    y[:, 0] = np.sin(turn)
    y[:, 1] = np.cos(turn)

    won = outcomes[:, 0] if outcomes.shape[1] >= 1 else np.zeros(len(x))
    highest = outcomes[:, 1] if outcomes.shape[1] >= 2 else np.zeros(len(x))
    position_score = outcomes[:, 2] if outcomes.shape[1] >= 3 else np.zeros(len(x))
    successful = outcomes[:, 3] if outcomes.shape[1] >= 4 else np.zeros(len(x))
    fouled = outcomes[:, 4] if outcomes.shape[1] >= 5 else np.zeros(len(x))
    result_weight = 0.15 + 0.85 * np.maximum(won, np.minimum(1.0, highest / 50.0))
    sample_weight = (0.2 + 0.8 * chosen.astype(np.float32)) * result_weight
    if np.any(position_score):
        sample_weight *= 0.25 + 0.75 * np.clip((position_score + 1) * 0.5, 0, 1)

    print(f"{len(x)} candidate rows ({chosen.sum()} teacher-chosen), {x.shape[1]} inputs; "
          f"turn median {np.degrees(np.median(np.abs(turn))):.2f}°")
    if outcomes.shape[1] >= 5:
        print(f"positional outcomes: {100 * successful.mean():.0f}% successful, "
              f"{100 * (fouled > 0.5).mean():.0f}% fouled, "
              f"mean next-position value {position_score.mean():.3f}")
    order = np.random.default_rng(args.seed).permutation(len(x))
    split = max(1, int(len(x) * 0.85))
    train, val = order[:split], order[split:]
    if args.validation:
        train = order
    elif len(val) < 2:
        train = val = order

    xt = torch.tensor(x[train], dtype=torch.float32)
    yt = torch.tensor(y[train], dtype=torch.float32)
    wt = torch.tensor(sample_weight[train], dtype=torch.float32)
    bt = torch.tensor(target[train], dtype=torch.float32)
    success_train = torch.tensor(successful[train], dtype=torch.float32)
    foul_train = torch.tensor(fouled[train], dtype=torch.float32)
    has_outcome_targets = outcomes.shape[1] >= 5 and (
        np.any(successful != 0) or np.any(fouled != 0))
    if args.validation:
        validation_x = np.concatenate([vfeatures, vtarget], axis=1)
        validation_angle = np.arctan2(
            vfeatures[:, candidate_offset], vfeatures[:, candidate_offset + 1])
        validation_target_angle = np.arctan2(vshot[:, 0], vshot[:, 1])
        validation_turn = (
            validation_target_angle - validation_angle + np.pi) % (2 * np.pi) - np.pi
        validation_y = vshot.copy()
        validation_y[:, 0] = np.sin(validation_turn)
        validation_y[:, 1] = np.cos(validation_turn)
    else:
        validation_x = x[val]
        validation_y = y[val]
    xv = torch.tensor(validation_x, dtype=torch.float32)
    yv = torch.tensor(validation_y, dtype=torch.float32)
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    state = torch.load(args.init, map_location="cpu") if args.init else None
    hidden = state["layers.0.weight"].shape[0] if state else args.hidden
    model = ShooterNet(x.shape[1], hidden).to(device)
    if state:
        model.load_state_dict(state)
    print(f"training on {device}; {sum(p.numel() for p in model.parameters())} weights")
    optimiser = torch.optim.Adam(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimiser, T_max=args.epochs)
    weights = torch.tensor([6.0, 6.0, 3.0, 2.0, 2.0, 2.0], device=device)

    def aim_error(out, truth):
        pa = np.degrees(np.arctan2(out[:, 0].detach().cpu().numpy(),
                                   out[:, 1].detach().cpu().numpy()))
        ta = np.degrees(np.arctan2(truth[:, 0].numpy(), truth[:, 1].numpy()))
        return float(np.abs((pa - ta + 180) % 360 - 180).mean())

    best = float("inf")
    best_state = None
    started = time.time()
    for epoch in range(args.epochs):
        model.train()
        order = torch.randperm(len(xt))
        total = 0.0
        for start in range(0, len(order), args.batch):
            index = order[start:start + args.batch]
            bx, by, bw = xt[index].to(device), yt[index].to(device), wt[index].to(device)
            optimiser.zero_grad()
            out, cue_target, pot_logit, foul_logit = model.outputs(bx, include_aux=True)
            loss = (((out - by) ** 2) * weights).mean(dim=1)
            loss = (loss * bw).mean()
            if has_outcome_targets:
                loss = loss + 0.5 * nn.functional.mse_loss(cue_target, bt[index].to(device))
                loss = loss + 0.3 * nn.functional.binary_cross_entropy_with_logits(
                    pot_logit, success_train[index].to(device))
                loss = loss + 0.2 * nn.functional.binary_cross_entropy_with_logits(
                    foul_logit, foul_train[index].to(device))
            loss.backward()
            optimiser.step()
            total += float(loss.detach()) * len(index)
        schedule.step()
        model.eval()
        with torch.no_grad():
            out = model(xv.to(device)).cpu()
        error = aim_error(out, yv)
        if error < best:
            best = error
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        if (epoch + 1) % 20 == 0 or epoch == args.epochs - 1:
            print(f"  epoch {epoch + 1:4d}  loss {total / len(order):.5f}  aim {error:5.2f}°")
    if best_state:
        model.load_state_dict(best_state)
    print(f"trained in {time.time() - started:.1f} s; kept aim error {best:.2f}°")

    torch.save(model.state_dict(), args.out + ".pt")
    if not args.no_coreml:
        convert(model, x.shape[1], args.out)


def convert(model, feature_count, out):
    import coremltools as ct
    model = model.cpu().eval()
    example = torch.zeros(1, feature_count, dtype=torch.float32)
    traced = torch.jit.trace(model, example)
    mlmodel = ct.convert(
        traced,
        inputs=[ct.TensorType(name="position", shape=example.shape, dtype=np.float32)],
        outputs=[ct.TensorType(name="decision")],
        compute_precision=ct.precision.FLOAT16,
        minimum_deployment_target=ct.target.macOS13,
        convert_to="mlprogram",
    )
    mlmodel.short_description = "Neural Shooter: aim turn, power, side, vertical and lift"
    mlmodel.save(out)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
