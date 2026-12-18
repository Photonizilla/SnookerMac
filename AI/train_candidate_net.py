#!/usr/bin/env python3
"""Trains the relational **candidate model**.

The geometry proposes the shots that are on — as **inputs**, one row per candidate — and a set-attention
network reads ball, pocket, decision-history and candidate tokens. It scores the candidate and gives the
cue ball's desired resting point.

    Snooker --ai-export-candidates /tmp/candidates.bin --frames 10 --hard
    python3 train_candidate_net.py /tmp/candidates.bin /tmp/Candidate1.mlpackage --epochs 200

Each row is position features, the eight-decision history, and the candidate's six numbers and ease, its
intent, cut, pocket and ball: 351 inputs. The label is 1 for the teacher's chosen candidate; the target is
the cue-ball position left by its verified shot.
"""

import argparse
import struct
import time

import numpy as np
import torch
import torch.nn as nn

TARGET = 2
MAGIC = b"SNOOKERST4"
# The format's input width (`PolicySituation.candidateCount`). Whatever the stride leaves past the label and
# the target is the frame's outcomes: a self-play round adds won and highest break there.
POSITION = 152
HISTORY = 160
CANDIDATE = 39
INPUTS = POSITION + HISTORY + CANDIDATE
TARGET_SIDE = 8
TARGET_CELLS = TARGET_SIDE * TARGET_SIDE


def read_dataset(path):
    blob = open(path, "rb").read()
    if blob[:10] != MAGIC:
        raise SystemExit(f"{path} is not a candidate dataset (it starts with {blob[:10]!r})")
    count, stride = struct.unpack_from("<II", blob, 10)
    rows = np.frombuffer(blob, dtype="<f4", offset=18, count=count * stride).reshape(count, stride)
    inputs = rows[:, :INPUTS].copy()
    rest = rows[:, INPUTS:]
    return (inputs, rest[:, 0].copy(), rest[:, 1:1 + TARGET].copy(),
            rest[:, 1 + TARGET + 6:].copy())


class RelationalBlock(nn.Module):
    """Set/relational attention over balls, pockets, recent decisions and the candidate query."""

    def __init__(self, width: int):
        super().__init__()
        self.scale = 1.0 / float(width) ** 0.5
        self.qkv = nn.Linear(width, width * 3)
        self.output = nn.Linear(width, width)
        self.norm1 = nn.LayerNorm(width)
        self.ff = nn.Sequential(nn.Linear(width, width * 2), nn.ReLU(), nn.Linear(width * 2, width))
        self.norm2 = nn.LayerNorm(width)

    def forward(self, tokens):
        residual = tokens
        q, k, v = self.qkv(self.norm1(tokens)).chunk(3, dim=-1)
        weights = torch.softmax(torch.matmul(q, k.transpose(-2, -1)) * self.scale, dim=-1)
        tokens = residual + self.output(torch.matmul(weights, v))
        return tokens + self.ff(self.norm2(tokens))


class CandidateNet(nn.Module):
    def __init__(self, features, hidden):
        super().__init__()
        self.layers = nn.Conv1d(features, hidden, kernel_size=1)
        self.ball_encoder = nn.Linear(6, hidden)
        self.history_encoder = nn.Linear(20, hidden)
        self.global_encoder = nn.Linear(20, hidden)
        self.candidate_encoder = nn.Linear(CANDIDATE, hidden)
        self.batch_zero = nn.Linear(hidden, hidden)
        nn.init.zeros_(self.batch_zero.weight)
        nn.init.zeros_(self.batch_zero.bias)
        self.ball_type = nn.Parameter(torch.zeros(1, 1, hidden))
        self.pocket_type = nn.Parameter(torch.zeros(1, 1, hidden))
        self.history_type = nn.Parameter(torch.zeros(1, 1, hidden))
        self.global_type = nn.Parameter(torch.zeros(1, 1, hidden))
        self.candidate_type = nn.Parameter(torch.zeros(1, 1, hidden))
        self.pockets = nn.Parameter(torch.randn(1, 6, hidden) * 0.02)
        self.graph1 = RelationalBlock(hidden)
        self.graph2 = RelationalBlock(hidden)
        self.projection = nn.Sequential(nn.Linear(hidden, hidden // 2), nn.ReLU())
        self.head = nn.Linear(hidden // 2, 1 + TARGET)
        self.target_heat = nn.Linear(hidden // 2, TARGET_CELLS)
        self.target_offset = nn.Linear(hidden // 2, TARGET)
        self.position_value = nn.Linear(hidden // 2, 1)
        grid = torch.arange(TARGET_SIDE, dtype=torch.float32)
        self.register_buffer("target_grid_x", grid)
        self.register_buffer("target_grid_y", grid.reshape(TARGET_SIDE, 1))

    def features(self, x):
        position = x[:, :POSITION]
        history = x[:, POSITION:POSITION + HISTORY].reshape(-1, 8, 20)
        candidate = x[:, POSITION + HISTORY:]
        balls = self.ball_encoder(position[:, :132].reshape(-1, 22, 6)) + self.ball_type
        globals_token = self.global_encoder(position[:, 132:152]).unsqueeze(1) + self.global_type
        history_tokens = self.history_encoder(history) + self.history_type
        candidate_token = self.candidate_encoder(candidate).unsqueeze(1) + self.candidate_type
        pocket_tokens = self.pockets + self.pocket_type + self.batch_zero(candidate_token[:, :1])
        tokens = torch.cat([
            balls, pocket_tokens, history_tokens, globals_token, candidate_token,
        ], dim=1)
        return self.graph2(self.graph1(tokens))[:, -1]

    def forward(self, x):
        features = self.features(x)
        features = self.projection(features)
        y = self.head(features)
        heat = torch.softmax(self.target_heat(features), dim=1)
        expected_x = (heat.reshape(-1, TARGET_SIDE, TARGET_SIDE)
                      * self.target_grid_x).sum(dim=(1, 2))
        expected_x = (expected_x + 0.5) / TARGET_SIDE
        expected_y = (heat.reshape(-1, TARGET_SIDE, TARGET_SIDE)
                      * self.target_grid_y).sum(dim=(1, 2))
        expected_y = (expected_y + 0.5) / TARGET_SIDE
        offset = torch.tanh(self.target_offset(features)) * (0.5 / TARGET_SIDE)
        target = torch.stack([expected_x, expected_y], dim=1) + offset
        return torch.cat([y[:, 0:1], target.clamp(0, 1)], dim=1)

    def forward_training(self, x):
        features = self.features(x)
        features = self.projection(features)
        y = self.head(features)
        heat_logits = self.target_heat(features)
        heat = torch.softmax(heat_logits, dim=1)
        expected_x = (heat.reshape(-1, TARGET_SIDE, TARGET_SIDE)
                      * self.target_grid_x).sum(dim=(1, 2))
        expected_x = (expected_x + 0.5) / TARGET_SIDE
        expected_y = (heat.reshape(-1, TARGET_SIDE, TARGET_SIDE)
                      * self.target_grid_y).sum(dim=(1, 2))
        expected_y = (expected_y + 0.5) / TARGET_SIDE
        offset = torch.tanh(self.target_offset(features)) * (0.5 / TARGET_SIDE)
        target = torch.stack([expected_x, expected_y], dim=1) + offset
        return (output := torch.cat([y[:, 0:1], target.clamp(0, 1)], dim=1),
                heat_logits, self.position_value(features).squeeze(1))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset")
    parser.add_argument("out")
    parser.add_argument("--validation", help="independent candidate dataset; defaults to a row split")
    parser.add_argument("--epochs", type=int, default=200)
    parser.add_argument("--hidden", type=int, default=256)
    parser.add_argument("--batch", type=int, default=128)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-coreml", action="store_true")
    parser.add_argument("--convert-only", action="store_true",
                        help="skip training: load <out>.pt and write the Core ML package from it")
    parser.add_argument("--init", help="torch weights to start from (an earlier version)")
    parser.add_argument("--win-weighted", action="store_true",
                        help="weight each row by whether its player won the frame (a self-play round)")
    parser.add_argument("--break-weighted", action="store_true",
                        help="weight each row by the highest break its player made in the frame")
    arguments = parser.parse_args()
    torch.manual_seed(arguments.seed)

    if arguments.convert_only:
        # A run can train under one Python and convert under another: the weights are in <out>.pt, and
        # Core ML conversion is the part that needs a Python coremltools actually supports.
        state = torch.load(arguments.out + ".pt", map_location="cpu")
        conv_key = "layers.0.weight" if "layers.0.weight" in state else "layers.weight"
        features = state[conv_key].shape[1]
        hidden = state[conv_key].shape[0]
        model = CandidateNet(features, hidden)
        model.load_state_dict(state)
        print(f"loaded {arguments.out}.pt ({features} inputs, {hidden} wide)")
        convert(model, features, arguments.out)
        return

    features, label, target, outcomes = read_dataset(arguments.dataset)
    if arguments.validation:
        vfeatures, vlabel, vtarget, voutcomes = read_dataset(arguments.validation)
    else:
        vfeatures = vlabel = vtarget = voutcomes = None
    won = outcomes[:, 0] if outcomes.ndim > 1 and outcomes.shape[1] >= 1 else np.zeros(len(features))
    highest = outcomes[:, 1] if outcomes.ndim > 1 and outcomes.shape[1] >= 2 else np.zeros(len(features))
    position_score = (outcomes[:, 2] if outcomes.ndim > 1 and outcomes.shape[1] >= 3
                      else np.zeros(len(features)))
    successful = (outcomes[:, 3] if outcomes.ndim > 1 and outcomes.shape[1] >= 4
                  else np.zeros(len(features)))
    if arguments.break_weighted and not (outcomes.ndim > 1 and outcomes.shape[1] >= 2):
        raise SystemExit("this dataset has no highest-break column: export it from a self-play round")
    if arguments.break_weighted:
        sample_weight = 0.15 + 0.85 * np.minimum(1.0, highest / 50.0)
    elif arguments.win_weighted:
        sample_weight = 0.15 + 0.85 * won
    else:
        sample_weight = np.ones(len(features))
    if np.any(position_score):
        sample_weight *= 0.25 + 0.75 * np.clip((position_score + 1) * 0.5, 0, 1)
    if arguments.win_weighted or arguments.break_weighted:
        print(f"weighted rows: won {100 * won.mean():.0f}%, breaks median {np.median(highest):.0f}, "
              f"max {highest.max():.0f}")
    print(f"{len(features)} candidate rows, {features.shape[1]} inputs, "
          f"{label.mean() * 100:.0f}% chosen; mean target "
          f"({target[:, 0].mean():.2f}, {target[:, 1].mean():.2f})")
    if outcomes.shape[1] >= 5:
        print(f"positional outcomes: {100 * successful.mean():.0f}% successful, "
              f"{100 * (outcomes[:, 4] > 0.5).mean():.0f}% fouled, "
              f"mean next-position value {position_score.mean():.3f}")
    order = np.random.default_rng(arguments.seed).permutation(len(features))
    split = int(len(features) * 0.85)
    train, val = order[:split], order[split:]
    if arguments.validation:
        train = order
    elif label[val].sum() < 5:
        train = val = order

    x_train = torch.tensor(features[train], dtype=torch.float32)
    l_train = torch.tensor(label[train], dtype=torch.float32)
    t_train = torch.tensor(target[train], dtype=torch.float32)
    validation_features = vfeatures if arguments.validation else features[val]
    validation_labels = vlabel if arguments.validation else label[val]
    validation_targets = vtarget if arguments.validation else target[val]
    x_val = torch.tensor(validation_features, dtype=torch.float32)
    l_val = torch.tensor(validation_labels, dtype=torch.float32)
    t_val = torch.tensor(validation_targets, dtype=torch.float32)
    w_train = torch.tensor(sample_weight[train], dtype=torch.float32)
    pos_train = torch.tensor(np.clip(position_score[train], -1, 1), dtype=torch.float32)
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"training on {device}")
    hidden = arguments.hidden
    if arguments.init:
        # The checkpoint's width is the model's shape; the flag is only for a fresh network.
        state = torch.load(arguments.init, map_location="cpu")
        conv_key = "layers.0.weight" if "layers.0.weight" in state else "layers.weight"
        hidden = state[conv_key].shape[0]
    model = CandidateNet(features.shape[1], hidden).to(device)
    if arguments.init:
        model.load_state_dict(torch.load(arguments.init, map_location=device))
        print(f"starting from {arguments.init} ({hidden} wide)")
    print(f"{sum(p.numel() for p in model.parameters())} weights")
    optimiser = torch.optim.Adam(model.parameters(), lr=arguments.lr,
                                 weight_decay=arguments.weight_decay)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimiser, T_max=arguments.epochs)
    positives = float(label.sum())
    negatives = float(len(label) - positives)
    pos_weight = torch.tensor([min(20.0, negatives / max(1.0, positives))], device=device)
    target_weights = torch.tensor([4.0, 4.0], device=device)

    def loss_of(out, heat_logits, predicted_position, chosen, target, position_target, w):
        bce = nn.functional.binary_cross_entropy_with_logits(
            out[:, 0], chosen, pos_weight=pos_weight, reduction="none")
        loss = (bce * w).mean()
        pick = chosen > 0.5
        if pick.any():
            mse = (((out[pick, 1:] - target[pick]) ** 2) * target_weights).mean(dim=1)
            loss = loss + (mse * w[pick]).mean()
            column = torch.clamp((target[pick, 0] * TARGET_SIDE).long(), 0, TARGET_SIDE - 1)
            row = torch.clamp((target[pick, 1] * TARGET_SIDE).long(), 0, TARGET_SIDE - 1)
            cell = row * TARGET_SIDE + column
            heat = nn.functional.cross_entropy(heat_logits[pick], cell, reduction="none")
            loss = loss + 0.35 * (heat * w[pick]).mean()
            loss = loss + 0.2 * ((predicted_position[pick] - position_target[pick]) ** 2).mean()
        return loss

    def target_error(out, chosen, target):
        pick = (chosen > 0.5)
        if not pick.any():
            return 0.0
        p = out[pick, 1:3].detach().cpu().numpy()
        t = target[pick].cpu().numpy()
        return float(np.linalg.norm((p - t) * np.array((3569.0, 1778.0)), axis=1).mean())

    def ranking(out, chosen):
        scores = out[:, 0].detach().cpu().numpy()
        positive = scores[chosen.numpy() > 0.5]
        negative = scores[chosen.numpy() <= 0.5]
        if len(positive) == 0 or len(negative) == 0:
            return 0.0
        sample = min(len(positive), len(negative), 4000)
        rng = np.random.default_rng(1)
        p = positive[rng.integers(0, len(positive), sample)]
        n = negative[rng.integers(0, len(negative), sample)]
        return float((p[:, None] > n[None, :]).mean())

    best, best_state, best_epoch = float("inf"), None, 0
    started = time.time()
    for epoch in range(arguments.epochs):
        model.train()
        shuffle = torch.randperm(len(x_train))
        total = 0.0
        for start in range(0, len(shuffle), arguments.batch):
            index = shuffle[start:start + arguments.batch]
            bx, bl, bt = x_train[index].to(device), l_train[index].to(device), t_train[index].to(device)
            optimiser.zero_grad()
            out, heat_logits, predicted_position = model.forward_training(bx)
            loss = loss_of(out, heat_logits, predicted_position, bl, bt,
                           pos_train[index].to(device), w_train[index].to(device))
            loss.backward()
            optimiser.step()
            total += float(loss.detach()) * len(index)
        schedule.step()
        model.eval()
        with torch.no_grad():
            out = model(x_val.to(device)).cpu()
        error = target_error(out, l_val, t_val)
        if error < best:
            best, best_epoch = error, epoch + 1
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        if (epoch + 1) % 20 == 0 or epoch == arguments.epochs - 1:
            print(f"  epoch {epoch + 1:4d}  loss {total / len(shuffle):6.4f}  "
                  f"ranking {100 * ranking(out, l_val):4.0f}%  target error {error:5.1f} mm")
    if best_state:
        model.load_state_dict(best_state)
        print(f"keeping epoch {best_epoch} (target error {best:.1f} mm)")
    print(f"trained in {time.time() - started:.1f} s")
    model.eval()
    with torch.no_grad():
        out = model(x_val.to(device)).cpu()
    print(f"held out: ranking {100 * ranking(out, l_val):.0f}%, "
          f"target error {target_error(out, l_val, t_val):.1f} mm")
    torch.save(model.state_dict(), arguments.out + ".pt")
    print(f"wrote {arguments.out}.pt")

    if arguments.no_coreml:
        return
    convert(model, features.shape[1], arguments.out)


def convert(model, feature_count, out):
    """The torch model to an `.mlpackage`, with the output named `decision`."""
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
    mlmodel.short_description = "A score for this proposed shot and the desired final cue-ball X/Y"
    mlmodel.save(out)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
