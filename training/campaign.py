"""Advance after each boss. Run for a time budget or measure survival without resets."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean, median
from time import perf_counter

import torch

from .agents import load_model
from .env import (Arena, ELAPSED, ESCAPED, FloatArray, HERO_DEAD, HOUR, LEVEL_OVER, LIVES,
                  LOST, MODE, OBS, REPEAT, RISK, SCORE, TICKS, TICKS_PER_SECOND, WORKER)


@dataclass
class Campaign:
    seed: int
    total: int = 0
    previous: int = 0
    level: int = 1
    highest: int = 1
    clears: int = 0
    deaths: int = 0
    longest: int = 0
    decisions: int = 0

    def record(self, row: FloatArray, budget: int) -> dict[str, object] | None:
        self.decisions += (int(row[TICKS]) + REPEAT - 1) // REPEAT
        self.total += int(row[TICKS])
        elapsed = int(row[ELAPSED])
        if elapsed != self.total - self.previous:
            raise RuntimeError("Native game clock disagrees with the action log")
        mode = int(row[MODE])
        if mode == 0 and self.total < budget:
            return None
        self.highest = max(self.highest, self.level)
        self.longest = max(self.longest, elapsed)
        outcome = {0: "budget", LEVEL_OVER: "level_over", HERO_DEAD: "hero_dead"}[mode]
        result = {"seed": self.seed, "level": self.level, "outcome": outcome,
                  "game_ticks": elapsed, "total_ticks": self.total, "score": float(row[SCORE]),
                  "lives": int(row[LIVES]), "lives_lost": int(row[LOST]), "escaped": int(row[ESCAPED])}
        if mode == LEVEL_OVER:
            self.clears += 1
            self.level += 1
        elif mode == HERO_DEAD:
            self.deaths += 1
            self.previous = self.total
            self.level = 1
            self.seed = (self.seed + 1) % 2**32
        return result

    def summary(self) -> dict[str, int | float]:
        return {"ticks": self.total, "seconds": self.total / TICKS_PER_SECOND,
                "decisions": self.decisions, "game_overs": self.deaths, "levels_cleared": self.clears,
                "highest_level": self.highest, "longest_game_seconds": self.longest / TICKS_PER_SECOND}


def play_campaign(path: Path, output: Path, seed: int, budget: int, trials: int = 0,
                  fast: bool = False, capture: Callable[[], None] | None = None,
                  assist: bool = True) -> dict[str, object]:
    if capture and (trials != 1 or not fast):
        raise ValueError("Campaign recording requires a single native trial")
    recorded = 0
    torch.set_num_threads(1)
    model = load_model(path)
    output.mkdir(parents=True, exist_ok=True)
    start = perf_counter()
    runs = [Campaign(seed + i) for i in range(trials or 1)]
    # Reuse a bounded number of isolated game processes for large test sets.
    slots = runs[:16 if fast else 32]
    pending = iter(runs[len(slots):])
    active = list(range(len(slots)))
    with Arena(len(slots), render=capture is not None, assist=assist) as arena, (output / "levels.jsonl").open("w") as log:
        frame = arena.reset([run.seed for run in slots])
        if fast:
            arena.load_policy(model.policy_bytes())
        while active:
            if fast:
                remaining = budget - max(slots[i].total for i in active)
                if capture:
                    remaining = min(remaining, 10 * (recorded + 1) - slots[0].total)
                frame = arena.play_chunk(active, remaining)
            else:
                action = model.greedy(frame[:, OBS:], frame[:, RISK] if assist else None)
                frame = arena.step(action, active if len(active) != arena.count else None)
            for i in active.copy():
                run = slots[i]
                result = run.record(frame[i], budget)
                if capture and (run.total >= 10 * (recorded + 1) or run.total >= budget or run.deaths):
                    arena.render(frame)
                    capture()
                    recorded += 1
                if result is None:
                    continue
                print(json.dumps(result), file=log, flush=True)
                if run.total >= budget or (trials and run.deaths):
                    following = next(pending, None)
                    if following is None:
                        active.remove(i)
                    else:
                        slots[i] = following
                        arena.restart(frame, i, following.seed)
                elif frame[i, MODE] == LEVEL_OVER:
                    arena.advance(frame, i, run.level)
                else:
                    arena.restart(frame, i, run.seed)
    wall = perf_counter() - start
    report: dict[str, object] = {
        "policy": model.algo, "model_sha256": sha256(path.read_bytes()).hexdigest(),
        "worker_sha256": sha256(WORKER.read_bytes()).hexdigest(), "first_seed": seed,
        "budget_ticks": budget, "wall_seconds": wall, "restart_on_game_over": not trials,
        "inference": "native" if fast else "pytorch",
        "assisted": assist,
    }
    if capture:
        report.update(rendered_frames=recorded, video_speed=10)
    if trials:
        times = [run.total / TICKS_PER_SECOND for run in runs]
        report.update(trials=trials, last_seed=seed + trials - 1, total_ticks=sum(run.total for run in runs),
                      survived=sum(run.deaths == 0 for run in runs),
                      mean_seconds=mean(times), median_seconds=median(times), longest_seconds=max(times),
                      mean_levels_cleared=mean(run.clears for run in runs),
                      results=[{"seed": seed + i, **run.summary()} for i, run in enumerate(runs)])
    else:
        report.update(runs[0].summary(), speedup=runs[0].total / TICKS_PER_SECOND / wall)
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=3_000_000_000)
    parser.add_argument("--ticks", type=int, default=HOUR)
    parser.add_argument("--trials", type=int, default=0,
                        help="N independent games, each stops at game over or the tick budget. No restarts.")
    parser.add_argument("--fast", action="store_true", help="Run frozen network in the game process")
    parser.add_argument("--basic-controls", action="store_true", help="Disable the risk mask and automatic fire conservation")
    args = parser.parse_args()
    if args.ticks < 1 or args.trials < 0 or not 0 <= args.seed <= 2**32 - (args.trials or 1):
        parser.error("Need positive ticks, non-negative trials and unsigned 32-bit seeds")
    report = play_campaign(args.model, args.output, args.seed, args.ticks, args.trials, args.fast,
                           assist=not args.basic_controls)
    if args.trials > 8:
        del report["results"]  # Full detail is available in summary.json.
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
