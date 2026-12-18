#!/usr/bin/env python3
"""PPO fine-tuning for Shooter only.

Decider and Model are fixed. The engine samples Model's geometry/target and the Shooter stroke against an
Exact opponent; this trainer updates only the Shooter's five continuous controls. The reward is the dense
pot/position/foul/next-opportunity reward written by `--ai-export-ppo`.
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

from train_shooter_net import ShooterNet, convert

MAGIC = b"SNOOKERPS2"
INPUTS = 353
CONTROLS = 5
TAIL = 3


def read_dataset(path: str):
    blob = Path(path).read_bytes()
    if blob[:10] != MAGIC:
        raise SystemExit(f"{path} is not a PPO Shooter rollout (it starts with {blob[:10]!r})")
    count, stride = struct.unpack_from("<II", blob, 10)
    expected = INPUTS + CONTROLS + CONTROLS + TAIL
    if stride < expected:
        raise SystemExit(f"{path} has stride {stride}; PPO Shooter needs at least {expected}")
    rows = np.frombuffer(blob, dtype="<f4", offset=18, count=count * stride).reshape(count, stride)
    inputs = rows[:, :INPUTS].copy()
    old_means = rows[:, INPUTS:INPUTS + CONTROLS].copy()
    actions = rows[:, INPUTS + CONTROLS:INPUTS + 2 * CONTROLS].copy()
    reward = rows[:, INPUTS + 2 * CONTROLS].copy()
    done = rows[:, INPUTS + 2 * CONTROLS + 1] > 0.5
    won = rows[:, INPUTS + 2 * CONTROLS + 2].copy()
    return inputs, old_means, actions, reward, done, won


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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("rollout")
    parser.add_argument("out")
    parser.add_argument("--init", required=True)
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
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-coreml", action="store_true")
    args = parser.parse_args()

    torch.manual_seed(args.seed)
    inputs, old_means, actions, rewards, done, won = read_dataset(args.rollout)
    if len(inputs) < 2:
        raise SystemExit("the PPO rollout has too few Shooter actions")
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    state = torch.load(args.init, map_location="cpu")
    hidden = int(state["layers.0.weight"].shape[0])
    actor = ShooterNet(INPUTS, hidden).to(device)
    actor.load_state_dict(state)
    critic_path = Path(args.critic) if args.critic else Path(args.out + "-critic.pt")
    critic = CriticNet(INPUTS).to(device)
    if critic_path.is_file():
        critic.load_state_dict(torch.load(critic_path, map_location=device))

    x = torch.tensor(inputs, dtype=torch.float32, device=device)
    old_means_t = torch.tensor(old_means, dtype=torch.float32, device=device)
    actions_t = torch.tensor(actions, dtype=torch.float32, device=device)
    reward_t = torch.tensor(rewards, dtype=torch.float32, device=device)
    done_t = torch.tensor(done, dtype=torch.bool, device=device)
    returns_np = episode_returns(rewards, done, args.gamma)
    return_t = torch.tensor(returns_np, dtype=torch.float32, device=device)
    sigmas = torch.tensor(
        [args.aim_sigma, args.power_sigma, args.spin_sigma, args.spin_sigma, args.lift_sigma],
        dtype=torch.float32, device=device)
    log_two_pi = math.log(2 * math.pi)

    def log_probability(means: torch.Tensor, action: torch.Tensor) -> torch.Tensor:
        normalised = (action - means) / sigmas
        return (-0.5 * (normalised ** 2 + log_two_pi) - torch.log(sigmas)).sum(dim=1)

    old_logp = log_probability(old_means_t, actions_t).detach()
    print(f"{len(x)} Shooter actions, {int(won.sum())} learner wins; model and decider frozen")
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
        delta = float(rewards[index]) + args.gamma * next_value - float(values[index])
        running = 0.0 if bool(done[index]) else args.gae_lambda * args.gamma * running
        running += delta
        advantages[index] = running
    advantage_t = torch.tensor(advantages, dtype=torch.float32, device=device)
    advantage_t = (advantage_t - advantage_t.mean()) / (advantage_t.std() + 1e-8)

    optimiser = torch.optim.Adam(actor.parameters(), lr=args.lr)
    actor_before = {key: value.detach().clone() for key, value in actor.state_dict().items()}
    started = time.time()
    for epoch in range(max(1, args.epochs)):
        actor.train()
        order = torch.randperm(len(x), device=device)
        total_loss = clips = 0
        for start in range(0, len(order), args.batch):
            index = order[start:start + args.batch]
            logp = log_probability(shooter_means(actor(x[index])), actions_t[index])
            ratio = torch.exp(logp - old_logp[index])
            loss = -torch.minimum(
                ratio * advantage_t[index],
                torch.clamp(ratio, 1 - args.clip, 1 + args.clip) * advantage_t[index]
            ).mean()
            optimiser.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(actor.parameters(), 0.5)
            optimiser.step()
            total_loss += float(loss.detach()) * len(index)
            clips += int(((ratio < 1 - args.clip) | (ratio > 1 + args.clip)).sum())
        with torch.no_grad():
            final_logp = log_probability(shooter_means(actor(x)), actions_t)
            ratio_all = torch.exp(final_logp - old_logp)
            approximate_kl = ((ratio_all - 1) - torch.log(ratio_all)).mean()
        print(f"  PPO epoch {epoch + 1:2d}  loss {total_loss / len(x):.4f}  "
              f"ratio {float(ratio_all.mean()):.3f}  KL {float(approximate_kl):.4f}  "
              f"clipped {100 * clips / len(x):.1f}%")
        if float(approximate_kl) > args.target_kl:
            actor.load_state_dict(actor_before)
            print(f"  rolling back Shooter: approximate KL {float(approximate_kl):.4f} "
                  f"exceeded {args.target_kl}")
            break
    print(f"PPO update took {time.time() - started:.1f}s")
    torch.save(actor.state_dict(), args.out + ".pt")
    torch.save(critic.state_dict(), critic_path)
    if not args.no_coreml:
        convert(actor.cpu(), INPUTS, args.out)
    print(f"wrote {args.out}.pt and {critic_path}")


if __name__ == "__main__":
    main()
