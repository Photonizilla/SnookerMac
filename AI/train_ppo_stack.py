#!/usr/bin/env python3
"""PPO training for the Model and Shooter actors against the rule-based Exact player.

The Decider remains fixed. Model samples a candidate and cue-ball target through two PPO factors:

* a categorical choice over the geometry's candidates;
* a two-dimensional target in logit space.

Shooter then samples the five stroke controls for Model's request: aim turn, power logit, side-spin
atanh, vertical-spin atanh and lift logit. Both actors use the same critic and GAE advantages from the
real point-differential/terminal reward supplied by the Exact-opponent environment.

The engine writes two synchronized rollouts with `--ai-export-ppo`:

* `SNOOKERPS2`: one fixed-size row per shot for Shooter;
* `SNOOKERPM2`: one variable-size row per shot for Model, retaining every candidate and old score.
"""

from __future__ import annotations

import argparse
import math
import struct
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

from train_candidate_net import CandidateNet, convert as convert_model
from train_shooter_net import ShooterNet, convert as convert_shooter

SHOOTER_MAGIC = b"SNOOKERPS2"
MODEL_MAGIC = b"SNOOKERPM2"
SHOOTER_INPUTS = 353
CONTROLS = 5
TAIL = 3
MODEL_INPUTS = 351


def read_shooter_dataset(path: str):
    blob = Path(path).read_bytes()
    if blob[:10] != SHOOTER_MAGIC:
        raise SystemExit(f"{path} is not a PPO Shooter rollout (it starts with {blob[:10]!r})")
    count, stride = struct.unpack_from("<II", blob, 10)
    expected = SHOOTER_INPUTS + CONTROLS + CONTROLS + TAIL
    if stride < expected:
        raise SystemExit(f"{path} has stride {stride}; PPO Shooter needs at least {expected}")
    rows = np.frombuffer(blob, dtype="<f4", offset=18, count=count * stride).reshape(count, stride)
    inputs = rows[:, :SHOOTER_INPUTS].copy()
    old_means = rows[:, SHOOTER_INPUTS:SHOOTER_INPUTS + CONTROLS].copy()
    actions = rows[:, SHOOTER_INPUTS + CONTROLS:SHOOTER_INPUTS + 2 * CONTROLS].copy()
    reward = rows[:, SHOOTER_INPUTS + 2 * CONTROLS].copy()
    done = rows[:, SHOOTER_INPUTS + 2 * CONTROLS + 1] > 0.5
    won = rows[:, SHOOTER_INPUTS + 2 * CONTROLS + 2].copy()
    return inputs, old_means, actions, reward, done, won


def read_model_dataset(path: str):
    blob = Path(path).read_bytes()
    if blob[:10] != MODEL_MAGIC:
        raise SystemExit(f"{path} is not a PPO Model rollout (it starts with {blob[:10]!r})")
    count = struct.unpack_from("<I", blob, 10)[0]
    offset = 14
    candidates, old_scores, selected = [], [], []
    old_target_means, target_actions = [], []
    reward, done, won = [], [], []
    for _ in range(count):
        n, chosen = struct.unpack_from("<II", blob, offset)
        offset += 8
        target_mean = np.frombuffer(blob, dtype="<f4", offset=offset, count=2).copy()
        offset += 8
        target_action = np.frombuffer(blob, dtype="<f4", offset=offset, count=2).copy()
        offset += 8
        outcomes = np.frombuffer(blob, dtype="<f4", offset=offset, count=3).copy()
        offset += 12
        candidate = np.frombuffer(
            blob, dtype="<f4", offset=offset, count=n * MODEL_INPUTS
        ).reshape(n, MODEL_INPUTS).copy()
        offset += n * MODEL_INPUTS * 4
        scores = np.frombuffer(blob, dtype="<f4", offset=offset, count=n).copy()
        offset += n * 4
        if n == 0 or chosen >= n:
            raise SystemExit(f"{path} contains an invalid candidate count/index")
        candidates.append(candidate)
        old_scores.append(scores)
        selected.append(chosen)
        old_target_means.append(target_mean)
        target_actions.append(target_action)
        reward.append(outcomes[0])
        done.append(outcomes[1] > 0.5)
        won.append(outcomes[2])
    if offset != len(blob):
        raise SystemExit(f"{path} has {len(blob) - offset} trailing bytes")
    return (candidates, old_scores, np.asarray(selected, dtype=np.int64),
            np.asarray(old_target_means, dtype=np.float32),
            np.asarray(target_actions, dtype=np.float32),
            np.asarray(reward, dtype=np.float32), np.asarray(done, dtype=bool),
            np.asarray(won, dtype=np.float32))


class CriticNet(nn.Module):
    def __init__(self, features: int, hidden: int = 192):
        super().__init__()
        self.layers = nn.Sequential(
            nn.Linear(features, hidden), nn.ReLU(),
            nn.Linear(hidden, hidden), nn.ReLU(),
            nn.Linear(hidden, 1),
        )

    def forward(self, x):
        return self.layers(x).squeeze(-1)


def episode_returns(rewards: np.ndarray, done: np.ndarray, gamma: float) -> np.ndarray:
    returns = np.zeros_like(rewards)
    running = 0.0
    for index in range(len(rewards) - 1, -1, -1):
        if index + 1 == len(rewards) or done[index]:
            running = 0.0
        running = float(rewards[index]) + gamma * running
        returns[index] = running
    return returns


def shooter_means(output: torch.Tensor) -> torch.Tensor:
    """Convert the deployed six outputs into the five unconstrained Shooter control means."""
    aim = torch.atan2(output[:, 0], output[:, 1])
    power = output[:, 2].clamp(1e-5, 1 - 1e-5)
    side = output[:, 3].clamp(-1 + 1e-5, 1 - 1e-5)
    vertical = output[:, 4].clamp(-1 + 1e-5, 1 - 1e-5)
    lift = output[:, 5].clamp(1e-5, 1 - 1e-5)
    return torch.stack([
        aim,
        torch.log(power / (1 - power)),
        torch.atanh(side),
        torch.atanh(vertical),
        torch.log(lift / (1 - lift)),
    ], dim=1)


def target_means(output: torch.Tensor) -> torch.Tensor:
    target = output[:, 1:3].clamp(1e-5, 1 - 1e-5)
    return torch.log(target / (1 - target))


def model_log_probability(
    model: CandidateNet,
    index,
    candidates,
    selected: np.ndarray,
    target_actions: np.ndarray,
    temperature: float,
    target_sigma: float,
) -> torch.Tensor:
    """Score the sampled candidate and target for a batch of variable-size candidate sets."""
    count = len(index)
    width = max(len(candidates[i]) for i in index)
    features = torch.zeros((count, width, MODEL_INPUTS), dtype=torch.float32, device=index.device)
    mask = torch.zeros((count, width), dtype=torch.float32, device=index.device)
    chosen = torch.tensor([selected[i] for i in index], dtype=torch.long, device=index.device)
    action = torch.tensor(
        np.asarray([target_actions[i] for i in index], dtype=np.float32),
        dtype=torch.float32, device=index.device)
    for row, sample_index in enumerate(index.tolist()):
        rows = len(candidates[sample_index])
        features[row, :rows] = torch.tensor(
            candidates[sample_index], dtype=torch.float32, device=index.device)
        mask[row, :rows] = 1
    output = model(features.reshape(count * width, MODEL_INPUTS)).reshape(count, width, 3)
    scores = output[:, :, 0] / max(0.05, temperature)
    scores = scores.masked_fill(mask <= 0, -1e9)
    candidate_logp = torch.log_softmax(scores, dim=1).gather(1, chosen[:, None]).squeeze(1)
    selected_target = output[torch.arange(count, device=index.device), chosen]
    means = target_means(selected_target)
    normalised = (action - means) / target_sigma
    target_logp = (-0.5 * (normalised ** 2 + math.log(2 * math.pi))
                   - math.log(target_sigma)).sum(dim=1)
    return candidate_logp + target_logp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("rollout", help="SNOOKERPS2 Shooter rollout")
    parser.add_argument("model_out", help="output Model .mlpackage")
    parser.add_argument("shooter_out", help="output Shooter .mlpackage")
    parser.add_argument("--model_rollout", default="")
    parser.add_argument("--model_init", required=True)
    parser.add_argument("--shooter_init", required=True)
    parser.add_argument("--critic", default="")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--critic-epochs", type=int, default=8)
    parser.add_argument("--batch", type=int, default=64)
    parser.add_argument("--lr", type=float, default=1e-5)
    parser.add_argument("--critic-lr", type=float, default=1e-3)
    parser.add_argument("--clip", type=float, default=0.1)
    parser.add_argument("--target-kl", type=float, default=0.02)
    parser.add_argument("--gamma", type=float, default=0.95)
    parser.add_argument("--lambda", dest="gae_lambda", type=float, default=0.95)
    parser.add_argument("--aim-sigma", type=float, default=0.5 * math.pi / 180)
    parser.add_argument("--power-sigma", type=float, default=0.4)
    parser.add_argument("--spin-sigma", type=float, default=0.25)
    parser.add_argument("--lift-sigma", type=float, default=0.4)
    parser.add_argument("--model-temperature", type=float, default=2.0)
    parser.add_argument("--target-sigma", type=float, default=0.5)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-coreml", action="store_true")
    args = parser.parse_args()

    torch.manual_seed(args.seed)
    (shooter_inputs, shooter_old_means, shooter_actions, reward, done, won) = \
        read_shooter_dataset(args.rollout)
    model_rollout = args.model_rollout or str(Path(args.rollout).with_name(
        Path(args.rollout).stem + "-model.bin"))
    (candidates, old_scores, selected, model_old_means, model_actions,
     model_reward, model_done, model_won) = read_model_dataset(model_rollout)
    if not (len(shooter_inputs) == len(candidates) == len(reward) == len(model_reward)):
        raise SystemExit("the Model and Shooter rollouts do not contain the same number of shots")
    if not np.allclose(reward, model_reward) or not np.array_equal(done, model_done):
        raise SystemExit("the Model and Shooter rollout outcomes are not synchronized")
    if len(shooter_inputs) < 2:
        raise SystemExit("the PPO rollout has too few joint Model/Shooter actions")

    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    model_state = torch.load(args.model_init, map_location="cpu")
    shooter_state = torch.load(args.shooter_init, map_location="cpu")
    model_conv = "layers.0.weight" if "layers.0.weight" in model_state else "layers.weight"
    model_hidden = int(model_state[model_conv].shape[0])
    shooter_hidden = int(shooter_state["layers.0.weight"].shape[0])
    model = CandidateNet(MODEL_INPUTS, model_hidden).to(device)
    model.load_state_dict(model_state)
    shooter = ShooterNet(SHOOTER_INPUTS, shooter_hidden).to(device)
    shooter.load_state_dict(shooter_state)

    critic_path = Path(args.critic) if args.critic else Path(args.model_out + "-critic.pt")
    critic = CriticNet(SHOOTER_INPUTS).to(device)
    if critic_path.is_file():
        critic.load_state_dict(torch.load(critic_path, map_location=device))

    x = torch.tensor(shooter_inputs, dtype=torch.float32, device=device)
    reward_t = torch.tensor(reward, dtype=torch.float32, device=device)
    done_t = torch.tensor(done, dtype=torch.bool, device=device)
    returns_np = episode_returns(reward, done, args.gamma)
    return_t = torch.tensor(returns_np, dtype=torch.float32, device=device)

    shooter_sigmas = torch.tensor(
        [args.aim_sigma, args.power_sigma, args.spin_sigma, args.spin_sigma, args.lift_sigma],
        dtype=torch.float32, device=device)
    log_two_pi = math.log(2 * math.pi)

    def shooter_log_probability(means: torch.Tensor, action: torch.Tensor) -> torch.Tensor:
        normalised = (action - means) / shooter_sigmas
        return (-0.5 * (normalised ** 2 + log_two_pi) - torch.log(shooter_sigmas)).sum(dim=1)

    shooter_actions_t = torch.tensor(shooter_actions, dtype=torch.float32, device=device)
    shooter_old_means_t = torch.tensor(shooter_old_means, dtype=torch.float32, device=device)
    old_shooter_logp = shooter_log_probability(
        shooter_old_means_t, shooter_actions_t).detach()

    model_actions_t = torch.tensor(model_actions, dtype=torch.float32, device=device)
    model_old_means_t = torch.tensor(model_old_means, dtype=torch.float32, device=device)
    old_candidate_means = [
        torch.tensor(scores, dtype=torch.float32, device=device) for scores in old_scores
    ]
    old_model_logp_parts = []
    for index in range(len(candidates)):
        candidate_logp = torch.log_softmax(old_candidate_means[index], dim=0)[selected[index]]
        normalised = (model_actions_t[index] - model_old_means_t[index]) / args.target_sigma
        target_logp = (-0.5 * (normalised ** 2 + log_two_pi)
                       - math.log(args.target_sigma)).sum()
        old_model_logp_parts.append(candidate_logp + target_logp)
    old_model_logp = torch.stack(old_model_logp_parts).detach()

    print(f"{len(x)} joint Model+Shooter actions, {int(done.sum())} terminal frames, "
          f"{int(won.sum())} learner wins")
    print(f"reward mean {float(reward_t.mean()):.3f}, return mean {float(return_t.mean()):.3f}")

    critic_optimiser = torch.optim.Adam(critic.parameters(), lr=args.critic_lr)
    for epoch in range(max(1, args.critic_epochs)):
        critic.train()
        order = torch.randperm(len(x), device=device)
        total = 0.0
        for start in range(0, len(order), args.batch):
            index = order[start:start + args.batch]
            loss = nn.functional.mse_loss(critic(x[index]), return_t[index])
            critic_optimiser.zero_grad()
            loss.backward()
            critic_optimiser.step()
            total += float(loss.detach()) * len(index)
        if epoch == 0 or epoch + 1 == args.critic_epochs:
            print(f"  critic epoch {epoch + 1:2d}  value loss {total / len(x):.4f}")

    critic.eval()
    with torch.no_grad():
        values = critic(x)
    advantages = np.zeros(len(x), dtype=np.float32)
    running = 0.0
    for index in range(len(x) - 1, -1, -1):
        next_value = 0.0 if index + 1 == len(x) or bool(done[index]) else float(values[index + 1])
        delta = float(reward[index]) + args.gamma * next_value - float(values[index])
        running = 0.0 if bool(done[index]) else args.gae_lambda * args.gamma * running
        running += delta
        advantages[index] = running
    advantage_t = torch.tensor(advantages, dtype=torch.float32, device=device)
    advantage_t = (advantage_t - advantage_t.mean()) / (advantage_t.std() + 1e-8)

    model_optimiser = torch.optim.Adam(model.parameters(), lr=args.lr)
    shooter_optimiser = torch.optim.Adam(shooter.parameters(), lr=args.lr)
    model_before = {key: value.detach().clone() for key, value in model.state_dict().items()}
    shooter_before = {key: value.detach().clone() for key, value in shooter.state_dict().items()}
    started = time.time()
    for epoch in range(max(1, args.epochs)):
        model.train()
        shooter.train()
        order = torch.randperm(len(x), device=device)
        total_model_loss = total_shooter_loss = 0.0
        model_clips = shooter_clips = 0
        for start in range(0, len(order), args.batch):
            index = order[start:start + args.batch]

            current_shooter_logp = shooter_log_probability(
                shooter_means(shooter(x[index])), shooter_actions_t[index])
            shooter_ratio = torch.exp(current_shooter_logp - old_shooter_logp[index])
            shooter_loss = -torch.minimum(
                shooter_ratio * advantage_t[index],
                torch.clamp(shooter_ratio, 1 - args.clip, 1 + args.clip) * advantage_t[index]
            ).mean()
            shooter_optimiser.zero_grad()
            shooter_loss.backward()
            nn.utils.clip_grad_norm_(shooter.parameters(), 0.5)
            shooter_optimiser.step()

            current_model_logp = model_log_probability(
                model, index, candidates, selected, model_actions,
                args.model_temperature, args.target_sigma)
            model_ratio = torch.exp(current_model_logp - old_model_logp[index])
            model_loss = -torch.minimum(
                model_ratio * advantage_t[index],
                torch.clamp(model_ratio, 1 - args.clip, 1 + args.clip) * advantage_t[index]
            ).mean()
            model_optimiser.zero_grad()
            model_loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 0.5)
            model_optimiser.step()

            total_shooter_loss += float(shooter_loss.detach()) * len(index)
            total_model_loss += float(model_loss.detach()) * len(index)
            shooter_clips += int(((shooter_ratio < 1 - args.clip)
                                  | (shooter_ratio > 1 + args.clip)).sum())
            model_clips += int(((model_ratio < 1 - args.clip)
                                | (model_ratio > 1 + args.clip)).sum())

        with torch.no_grad():
            fresh_shooter_logp = shooter_log_probability(
                shooter_means(shooter(x)), shooter_actions_t)
            shooter_ratio = torch.exp(fresh_shooter_logp - old_shooter_logp)
            shooter_kl = ((shooter_ratio - 1) - torch.log(shooter_ratio)).mean()
            all_index = torch.arange(len(x), device=device)
            fresh_model_logp = model_log_probability(
                model, all_index, candidates, selected, model_actions,
                args.model_temperature, args.target_sigma)
            model_ratio = torch.exp(fresh_model_logp - old_model_logp)
            model_kl = ((model_ratio - 1) - torch.log(model_ratio)).mean()
        print(f"  PPO epoch {epoch + 1:2d}  Model {total_model_loss / len(x):.4f} "
              f"(ratio {float(model_ratio.mean()):.3f}, KL {float(model_kl):.4f}, "
              f"clipped {100 * model_clips / len(x):.1f}%)  "
              f"Shooter {total_shooter_loss / len(x):.4f} "
              f"(ratio {float(shooter_ratio.mean()):.3f}, KL {float(shooter_kl):.4f}, "
              f"clipped {100 * shooter_clips / len(x):.1f}%)")
        if float(model_kl) > args.target_kl:
            model.load_state_dict(model_before)
            print(f"  rolling back Model: approximate KL {float(model_kl):.4f} "
                  f"exceeded {args.target_kl}")
        if float(shooter_kl) > args.target_kl:
            shooter.load_state_dict(shooter_before)
            print(f"  rolling back Shooter: approximate KL {float(shooter_kl):.4f} "
                  f"exceeded {args.target_kl}")
        if max(float(model_kl), float(shooter_kl)) > args.target_kl:
            break

    model.eval()
    shooter.eval()
    with torch.no_grad():
        final_shooter_means = shooter_means(shooter(x))
        final_model_logp = model_log_probability(
            model, torch.arange(len(x), device=device), candidates, selected, model_actions,
            args.model_temperature, args.target_sigma)
    print(f"mean |Shooter aim change| "
          f"{float((final_shooter_means[:, 0] - shooter_old_means_t[:, 0]).abs().mean()) * 180 / math.pi:.3f}°")
    print(f"mean Model joint log-probability {float(final_model_logp.mean()):.3f}")
    print(f"PPO update took {time.time() - started:.1f}s")

    torch.save(model.state_dict(), args.model_out + ".pt")
    torch.save(shooter.state_dict(), args.shooter_out + ".pt")
    torch.save(critic.state_dict(), critic_path)
    print(f"wrote {args.model_out}.pt, {args.shooter_out}.pt and {critic_path}")
    if not args.no_coreml:
        convert_model(model.cpu(), MODEL_INPUTS, args.model_out)
        convert_shooter(shooter.cpu(), SHOOTER_INPUTS, args.shooter_out)


if __name__ == "__main__":
    main()
