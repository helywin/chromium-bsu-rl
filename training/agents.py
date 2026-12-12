"""Dueling Double DQN with n-step replay, and discrete clipped PPO with GAE."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from torch import Tensor, nn
import torch.nn.functional as F

from .env import BUTTONS, FEATURES, SCHEMA, FloatArray, IntArray

GAMMA = 0.985
DQN_GAMMA = 0.955
N_ACTIONS = len(BUTTONS)


def mlp(outputs: int, *, actor: bool = False) -> nn.Sequential:
    net = nn.Sequential(nn.Linear(FEATURES, 128), nn.Tanh(), nn.Linear(128, 128),
                        nn.Tanh(), nn.Linear(128, outputs))
    for layer in net:
        if isinstance(layer, nn.Linear):
            nn.init.orthogonal_(layer.weight, gain=1.414)
            nn.init.zeros_(layer.bias)
    output = net[-1]
    assert isinstance(output, nn.Linear)
    nn.init.orthogonal_(output.weight, gain=0.01 if actor else 1.0)
    return net


class Model(nn.Module):
    def __init__(self, algo: str):
        super().__init__()
        self.algo = algo
        if algo == "dqn":
            # One shared feature extractor with a state-value and three advantage outputs.
            self.dueling = mlp(N_ACTIONS + 1)
        elif algo == "ppo":
            self.actor = mlp(N_ACTIONS, actor=True)
            self.critic = mlp(1)
        else:
            raise ValueError(algo)

    def forward(self, obs: Tensor) -> tuple[Tensor, Tensor]:
        if self.algo == "dqn":
            out = self.dueling(obs)
            value, advantage = out[:, :1], out[:, 1:]
            return value + advantage - advantage.mean(dim=1, keepdim=True), value[:, 0]
        return self.actor(obs), self.critic(obs)[:, 0]

    @torch.no_grad()
    def greedy(self, obs: FloatArray, risk: FloatArray | None = None) -> IntArray:
        x = torch.from_numpy(obs)
        logits = self.actor(x) if self.algo == "ppo" else self(x)[0]
        if risk is not None:
            logits.masked_fill_(torch.from_numpy(risk) > 0, -torch.inf)
        return np.asarray(logits.argmax(dim=1).numpy(), dtype=np.int64)

    @torch.no_grad()
    def policy_bytes(self) -> bytes:
        """Pack the actor or advantage head for the local C++ inference loop."""
        network = self.actor if self.algo == "ppo" else self.dueling
        parts: list[bytes] = []
        for i in (0, 2, 4):
            layer = network[i]
            assert isinstance(layer, nn.Linear)
            # The state value and mean advantage add the same offset to all actions.
            start = int(i == 4 and self.algo == "dqn")
            parts.append(layer.weight[start:].T.contiguous().cpu().numpy().tobytes())
            parts.append(layer.bias[start:].cpu().numpy().tobytes())
        return b"".join(parts)


def load_model(path: Path) -> Model:
    data = torch.load(path, map_location="cpu", weights_only=True)
    if data["schema"] != SCHEMA:
        raise ValueError(f"Incompatible observation schema in {path}")
    model = Model(data["algo"])
    model.load_state_dict(data["weights"])
    model.eval()
    return model


@dataclass
class Rollout:
    # The final observation is only for bootstrapping at a non-terminal boundary.
    obs: FloatArray
    actions: IntArray
    rewards: FloatArray
    continuation: FloatArray
    log_probs: FloatArray
    values: FloatArray

    @classmethod
    def empty(cls, steps: int, games: int) -> Rollout:
        shape = (steps, games)
        return cls(np.empty((steps+1, games, FEATURES), np.float32),
                   np.empty(shape, np.int64), np.empty(shape, np.float32),
                   np.empty(shape, np.float32), np.empty(shape, np.float32),
                   np.empty((steps+1, games), np.float32))


def gae(batch: Rollout, lam: float = 0.94) -> FloatArray:
    deltas = batch.rewards + GAMMA * batch.continuation * batch.values[1:] - batch.values[:-1]
    advantage = deltas.copy()
    for t in range(len(deltas) - 2, -1, -1):
        advantage[t] += (GAMMA * lam) * batch.continuation[t] * advantage[t+1]
    return advantage


def n_step(batch: Rollout, length: int = 5) -> tuple[FloatArray, FloatArray, FloatArray]:
    """Shorten at rollout edges. Only terminal transitions stop bootstrapping."""
    returns = batch.rewards.copy()
    discount = DQN_GAMMA * batch.continuation
    for k in range(1, length):
        returns[:-k] += discount[:-k] * batch.rewards[k:]
        discount[:-k] *= DQN_GAMMA * batch.continuation[k:]
    horizon = len(returns)
    bootstrap = batch.obs[np.minimum(np.arange(horizon) + length, horizon)]
    return returns, discount, bootstrap


class Learner:
    def __init__(self, model: Model, device: torch.device):
        self.device = device
        self.model = model.to(device)
        self.updates = 0
        self.lr = 0.0006 if model.algo == "ppo" else 0.00035
        self.optimizer = torch.optim.Adam(model.parameters(), lr=self.lr, eps=1e-5,
                                          fused=device.type == "cuda")
        if model.algo == "dqn":
            self.target = deepcopy(model).requires_grad_(False)
            self.memory = torch.empty((131072, 2 * FEATURES + 3), device=device)
            self.inserted = 0

    def _optimize(self, loss: Tensor, clip: float) -> None:
        self.optimizer.zero_grad(set_to_none=True)
        loss.backward()  # type: ignore[no-untyped-call]
        nn.utils.clip_grad_norm_(self.model.parameters(), clip)
        self.optimizer.step()
        self.updates += 1

    def update(self, batch: Rollout, progress: float) -> float:
        for group in self.optimizer.param_groups:
            group["lr"] = self.lr * (1 - 0.8 * progress)
        if self.model.algo == "ppo":
            loss = self._ppo(batch, progress)
        else:
            loss = self._dqn(batch)
        if not np.isfinite(loss):
            raise FloatingPointError("Non-finite training loss")
        return loss

    def _ppo(self, batch: Rollout, progress: float) -> float:
        advantage = gae(batch)
        obs = torch.as_tensor(batch.obs[:-1].reshape(-1, FEATURES), device=self.device)
        actions = torch.as_tensor(batch.actions.reshape(-1, 1), device=self.device)
        old_logp = torch.as_tensor(batch.log_probs.ravel(), device=self.device)
        targets = torch.as_tensor((advantage + batch.values[:-1]).ravel(), device=self.device)
        adv = torch.as_tensor(advantage.ravel(), device=self.device)
        adv = (adv - adv.mean()) / (adv.std(unbiased=False) + 1e-8)
        losses: list[Tensor] = []
        for _ in range(5):
            permutation = torch.randperm(len(obs), device=self.device)
            for start in range(0, len(obs), 512):
                ids = permutation[start:start+512]
                logits, value = self.model(obs[ids])
                logp = logits.log_softmax(dim=1)
                ratio = (logp.gather(1, actions[ids])[:, 0] - old_logp[ids]).exp()
                surrogate = torch.minimum(ratio * adv[ids], ratio.clamp(0.8, 1.2) * adv[ids])
                entropy = -(logp.exp() * logp).sum(dim=1).mean()
                loss = (0.5 * F.mse_loss(value, targets[ids]) - surrogate.mean()
                        - (0.015 - 0.013 * progress) * entropy)
                self._optimize(loss, 0.5)
                losses.append(loss.detach())
        return float(torch.stack(losses).mean())

    def _dqn(self, batch: Rollout) -> float:
        returns, discount, bootstrap = n_step(batch)
        data = np.concatenate([batch.obs[:-1], bootstrap, batch.actions[..., None].astype(np.float32),
                               returns[..., None], discount[..., None]], axis=-1)
        data = data.reshape(-1, self.memory.size(1))
        start = self.inserted % len(self.memory)
        n = min(len(self.memory) - start, len(data))
        self.memory[start:start+n].copy_(torch.from_numpy(data[:n]))
        if n < len(data):
            self.memory[:len(data)-n].copy_(torch.from_numpy(data[n:]))
        self.inserted += len(data)
        if self.inserted < 8192:
            return 0.0
        losses: list[Tensor] = []
        for _ in range(max(1, len(data) // 32)):
            index = torch.randint(min(self.inserted, len(self.memory)), (512,), device=self.device)
            rows = self.memory[index]
            states, following = rows[:, :FEATURES], rows[:, FEATURES:2*FEATURES]
            actions = rows[:, -3:-2].long()
            estimates = self.model(states)[0].gather(1, actions)[:, 0]
            with torch.no_grad():
                choice = self.model(following)[0].argmax(dim=1, keepdim=True)
                future = self.target(following)[0].gather(1, choice)[:, 0]
                targets = rows[:, -2] + rows[:, -1] * future
            loss = F.smooth_l1_loss(estimates, targets)
            self._optimize(loss, 5.0)
            losses.append(loss.detach())
            if self.updates % 250 == 0:
                self.target.load_state_dict(self.model.state_dict())
        return float(torch.stack(losses).mean())
