"""Train from scratch in independent headless games and select on held-out seeds."""
from __future__ import annotations

import argparse
from collections import deque
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

import numpy as np
import torch

from .agents import Learner, Model, N_ACTIONS, Rollout, load_model
from .env import (Arena, Episode, FloatArray, HOUR, LEVEL_OVER, MODE, OBS, SCHEMA,
                  TICKS, TICKS_PER_SECOND, WORKER, reward)
from .evaluate import VALIDATION_SEED, play, summarize


class Collector:
    def __init__(self, arena: Arena, seed: int, levels: int, starts: tuple[int, ...]):
        self.arena = arena
        self.rng = np.random.default_rng(seed)
        self.seeds = list(range(seed, seed + arena.count))
        self.frame = arena.reset(self.seeds)
        self.next_seed = seed + arena.count
        self.levels = levels
        self.starts = starts
        self.level = [self.start_level(self.frame, i) for i in range(arena.count)]
        self.completions = [0] * levels
        self.ticks = self.samples = self.episodes = self.clears = 0
        self.recent: deque[Episode] = deque(maxlen=100)

    def start_level(self, frame: FloatArray, i: int) -> int:
        level = self.starts[self.seeds[i] % len(self.starts)]
        if level > 1:
            self.arena.training_start(frame, i, level)
        return level

    @torch.no_grad()
    def collect(self, policy: Model, batch: Rollout, epsilon: float) -> None:
        batch.obs[0] = self.frame[:, OBS:]
        for t, actions in enumerate(batch.actions):
            if policy.algo == "ppo":
                logits, values = policy(torch.from_numpy(batch.obs[t]))
                logp = logits.log_softmax(dim=1)
                sampled = torch.multinomial(logp.exp(), 1)
                actions[:] = sampled[:, 0].numpy()
                batch.log_probs[t] = logp.gather(1, sampled)[:, 0].numpy()
                batch.values[t] = values.numpy()
            else:
                greedy = policy.greedy(batch.obs[t])
                actions[:] = np.where(self.rng.random(self.arena.count) < epsilon,
                                      self.rng.integers(N_ACTIONS, size=self.arena.count), greedy)
            new_frame = self.arena.step(actions)
            self.ticks += int(new_frame[:, TICKS].sum())
            self.samples += self.arena.count
            # Compute all transition statistics before replacing a terminal observation.
            batch.rewards[t] = reward(self.frame, new_frame)
            batch.continuation[t] = new_frame[:, MODE] == 0
            for index in np.flatnonzero(new_frame[:, MODE]):
                i = int(index)
                if new_frame[i, MODE] == LEVEL_OVER:
                    self.clears += 1
                    self.completions[self.level[i] - 1] += 1
                    if self.level[i] < self.levels:
                        self.level[i] += 1
                        self.arena.advance(new_frame, i, self.level[i])
                        batch.continuation[t, i] = 1
                        continue
                end = Episode.read(self.seeds[i], new_frame[i])
                self.recent.append(end)
                self.episodes += 1
                if self.next_seed >= VALIDATION_SEED:
                    raise ValueError("Training exhausted the seed range below validation")
                self.seeds[i] = self.next_seed
                self.next_seed += 1
                self.arena.restart(new_frame, i, self.seeds[i])
                self.level[i] = self.start_level(new_frame, i)
            self.frame = new_frame
            batch.obs[t+1] = self.frame[:, OBS:]
        if policy.algo == "ppo":
            batch.values[-1] = policy(torch.from_numpy(batch.obs[-1]))[1].numpy()


def train(algo: str, output: Path, ticks: int, games: int, seed: int,
          device: torch.device, validations: int, levels: int,
          starts: tuple[int, ...] = (1,), initial: Path | None = None) -> None:
    output.mkdir(parents=True, exist_ok=True)
    checkpoints = output / "checkpoints"
    checkpoints.mkdir(exist_ok=True)
    torch.set_num_threads(1)
    torch.manual_seed(seed)
    model = load_model(initial).train() if initial else Model(algo)
    if model.algo != algo:
        raise ValueError("The initial weights must match the training algorithm")
    learner = Learner(model, device)
    if initial:
        learner.lr *= 0.2
    policy = deepcopy(learner.model).cpu().eval()
    batch = Rollout.empty(128 if algo == "ppo" else 64, games)
    info = {"algo": algo, "device": str(device), "torch": str(torch.__version__),
            "gpu": torch.cuda.get_device_name(device) if device.type == "cuda" else None,
            "seed": seed, "games": games, "levels": levels, "schema": SCHEMA, "requested_ticks": ticks,
            "start_levels": starts, "initial_sha256": sha256(initial.read_bytes()).hexdigest() if initial else None,
            "worker_sha256": sha256(WORKER.read_bytes()).hexdigest()}
    print(json.dumps(info), flush=True)
    start = perf_counter()
    best = (-1, -float("inf"), -float("inf"))
    best_at = 0
    validation_id = 1
    with Arena(games) as arena, Arena(32) as validation, (output / "training.jsonl").open("w") as log:
        collector = Collector(arena, seed, levels, starts)
        while collector.ticks < ticks:
            progress = collector.ticks / ticks
            exploration = collector.ticks / min(ticks, 8_000_000)
            epsilon = max(0.008, 0.75 - 2.6 * exploration) if algo == "dqn" else 0.0
            if initial:
                epsilon = min(epsilon, 0.035)
            collector.collect(policy, batch, epsilon)
            loss = learner.update(batch, progress)
            policy.load_state_dict(learner.model.state_dict())
            stats: dict[str, object] = {
                "ticks": collector.ticks, "seconds": collector.ticks / TICKS_PER_SECOND,
                "samples": collector.samples, "updates": learner.updates,
                "episodes": collector.episodes, "clears": collector.clears,
                "clears_by_level": collector.completions,
                "seed_stop_exclusive": collector.next_seed, "epsilon": epsilon, "loss": loss,
                "recent_mean_seconds": sum(e.ticks for e in collector.recent)
                / max(1, len(collector.recent)) / TICKS_PER_SECOND,
            }
            validate = collector.ticks >= ticks * validation_id / validations or collector.ticks >= ticks
            if validate and learner.updates > 0:
                traces = play(validation, policy, VALIDATION_SEED, validation.count)
                valid = summarize([trace.episode for trace in traces])
                stats["validation"] = valid
                rank = (int(valid["clears"]), -float(valid["mean_lives_lost"]), float(valid["mean_destroyed"]))
                checkpoint = {**info, **stats, "weights": policy.state_dict()}
                torch.save(checkpoint, checkpoints / f"{collector.ticks}.pt")
                if rank > best:
                    best, best_at = rank, collector.ticks
                    torch.save(checkpoint, output / "best.pt")
                validation_id = int(collector.ticks * validations / ticks) + 1
            stats["wall_seconds"] = perf_counter() - start
            stats["best_at"] = best_at
            line = json.dumps(stats, allow_nan=False)
            print(line, file=log, flush=True)
            if validate:
                print(line, flush=True)
        if not best_at:
            raise RuntimeError("No optimization completed")
        torch.save({**info, **stats, "weights": policy.state_dict()}, output / "last.pt")
        (output / "summary.json").write_text(json.dumps({**info, **stats}, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("algo", choices=("dqn", "ppo"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--ticks", type=int, help="Default 10M for DQN, 14M for PPO")
    parser.add_argument("--games", type=int, default=32)
    parser.add_argument("--seed", type=int, default=71807)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cuda")
    parser.add_argument("--validations", type=int, help="By default validate about once per million ticks")
    parser.add_argument("--levels", type=int, default=16, help="Last level of each training game")
    parser.add_argument("--start-levels", nargs="+", type=int, default=[1],
                        help="Cycle through these starting levels for training only")
    parser.add_argument("--initial", type=Path, help="Fine-tune same-algorithm weights with a new optimizer")
    args = parser.parse_args()
    if args.ticks is None:
        args.ticks = 10_000_000 if args.algo == "dqn" else 14_000_000
    if args.validations is None:
        args.validations = 6 if args.initial else max(1, args.ticks // 1_000_000)
    if args.ticks < HOUR or not 1 <= args.games <= 128 or args.validations < 1 or not 1 <= args.levels <= 32:
        parser.error("Use at least 180000 ticks, 1..128 games and a positive validation count")
    if not 0 <= args.seed <= VALIDATION_SEED - args.games:
        parser.error("Training seeds must stay below the validation split")
    if not all(1 <= level <= args.levels for level in args.start_levels):
        parser.error("Start levels must be between 1 and --levels")
    output = args.output or Path("artifacts/training") / args.algo
    if any((output / name).exists() for name in ("best.pt", "last.pt", "training.jsonl")):
        parser.error("Existing run found. Choose a fresh --output directory.")
    train(args.algo, output, args.ticks, args.games, args.seed, torch.device(args.device),
          args.validations, args.levels, tuple(args.start_levels), args.initial)


if __name__ == "__main__":
    main()
