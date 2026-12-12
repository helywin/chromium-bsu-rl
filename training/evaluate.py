"""Reopen a frozen policy and log complete, independently seeded native episodes."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean, median
from time import perf_counter

import numpy as np
import torch

from .agents import Model, N_ACTIONS, load_model
from .env import Arena, Episode, ELAPSED, HOUR, MODE, OBS, RISK, TAPPED, TICKS, TICKS_PER_SECOND, WORKER

VALIDATION_SEED = 1_000_000_000
TEST_SEED = 2_000_000_000


@dataclass
class Trace:
    episode: Episode
    actions: str


def summarize(episodes: list[Episode]) -> dict[str, int | float]:
    ticks = sum(e.ticks for e in episodes)
    return {
        "episodes": len(episodes), "ticks": ticks, "seconds": ticks / TICKS_PER_SECOND,
        "mean_seconds": ticks / len(episodes) / TICKS_PER_SECOND,
        "median_seconds": median(e.ticks for e in episodes) / TICKS_PER_SECOND,
        "longest_seconds": max(e.ticks for e in episodes) / TICKS_PER_SECOND,
        "clears": sum(e.outcome == "level_over" for e in episodes),
        "mean_score": mean(e.score for e in episodes),
        "mean_destroyed": mean(e.destroyed for e in episodes),
        "mean_escaped": mean(e.escaped for e in episodes),
        "mean_lives_lost": mean(e.lives_lost for e in episodes),
        "mean_pickups": mean(e.pickups for e in episodes),
        "mean_projectile_kills": mean(e.projectile_kills for e in episodes),
    }


def play(arena: Arena, model: Model | None, first_seed: int, episodes: int,
         *, baseline: str = "random") -> list[Trace]:
    """Only advance live slots. No spare steps or reset frames enter the results."""
    count = arena.count
    if episodes < count:
        raise ValueError("Need at least one episode per game")
    if first_seed < 0 or first_seed + episodes > 2**32:
        raise ValueError("Evaluation needs a distinct unsigned 32-bit seed per episode")
    rng = np.random.default_rng(first_seed)
    seeds = list(range(first_seed, first_seed + count))
    frame = arena.reset(seeds)
    next_seed = first_seed + count
    active = list(range(count))
    traces: list[Trace] = []
    history: list[list[str]] = [[] for _ in seeds]
    total = 0
    while active:
        if model is not None:
            actions = model.greedy(frame[:, OBS:], frame[:, RISK] if arena.assist else None)
        elif baseline == "center":
            actions = np.ones(count, np.int64)
        else:
            actions = rng.integers(N_ACTIONS, size=count)
        frame = arena.step(actions, active if len(active) != count else None)
        for i in active:
            history[i].append(str(actions[i] + (0 if frame[i, TAPPED] else N_ACTIONS)))
        total += int(frame[:, TICKS].sum())
        for slot in np.flatnonzero(frame[:, MODE]):
            i = int(slot)
            episode = Episode.read(seeds[i], frame[i])
            traces.append(Trace(episode, "".join(history[i])))
            if next_seed >= first_seed + episodes:
                active.remove(i)
            else:
                seeds[i] = next_seed
                next_seed += 1
                history[i] = []
                arena.restart(frame, i, seeds[i])
        if frame[:, ELAPSED].max() > HOUR:
            raise RuntimeError("A single game exceeded one hour without a terminal state")
    if total != sum(t.episode.ticks for t in traces):
        raise RuntimeError("Native ticks do not add up")
    return sorted(traces, key=lambda trace: trace.episode.seed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--model", type=Path)
    policy.add_argument("--baseline", choices=("random", "center"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=TEST_SEED)
    parser.add_argument("--episodes", type=int, default=32, help="Minimum complete episodes")
    parser.add_argument("--ticks", type=int, default=HOUR, help="Minimum cumulative actual ticks")
    parser.add_argument("--games", type=int, default=32)
    parser.add_argument("--basic-controls", action="store_true", help="Disable the risk mask and automatic fire conservation")
    args = parser.parse_args()
    if args.episodes < 1 or args.games < 1 or args.ticks < 0 or not 0 <= args.seed <= 2**32 - args.episodes:
        parser.error("Invalid evaluation budget or seed range")
    torch.set_num_threads(1)
    model = load_model(args.model) if args.model else None
    args.output.mkdir(parents=True, exist_ok=True)
    start = perf_counter()
    traces: list[Trace] = []
    with Arena(min(args.games, args.episodes), assist=not args.basic_controls) as arena:
        while not traces or sum(t.episode.ticks for t in traces) < args.ticks:
            count = args.episodes if not traces else arena.count
            traces.extend(play(arena, model, args.seed + len(traces), count, baseline=args.baseline))
    wall = perf_counter() - start
    summary = summarize([trace.episode for trace in traces])
    result = {**summary, "policy": model.algo if model else args.baseline,
              "model_sha256": sha256(args.model.read_bytes()).hexdigest() if args.model else None,
              "worker_sha256": sha256(WORKER.read_bytes()).hexdigest(), "assisted": not args.basic_controls,
              "first_seed": args.seed, "last_seed": traces[-1].episode.seed, "games": arena.count,
              "wall_seconds": wall, "ticks_per_second": summary["ticks"] / wall,
              "decisions": sum(len(trace.actions) for trace in traces)}
    with (args.output / "episodes.jsonl").open("w") as f:
        for trace in traces:
            print(json.dumps(asdict(trace)), file=f)
    best = max(traces, key=lambda t: (t.episode.outcome == "level_over", t.episode.ticks))
    (args.output / "replay.json").write_text(json.dumps(asdict(best), indent=2) + "\n")
    report = json.dumps(result, indent=2)
    (args.output / "summary.json").write_text(report + "\n")
    print(report)


if __name__ == "__main__":
    main()
