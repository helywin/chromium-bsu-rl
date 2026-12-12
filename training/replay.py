"""Replay compact model traces using the original JSON GameClient, with optional drawing."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import asdict
import json
from pathlib import Path
import time

from chromium_rl import GameClient

from .env import Episode, TICKS_PER_SECOND, buttons


def replay(game: GameClient, expected: Episode, actions: str, render: bool, speed: float,
           *, frame_stride: int = 1, on_frame: Callable[[], None] | None = None) -> Episode:
    game.reset(seed=expected.seed)
    start = time.perf_counter()
    ticks = 0
    for i, char in enumerate(actions):
        for button in buttons(int(char)):
            step = game.step(button)
            ticks += step.actual_ticks
            if render and (ticks % frame_stride == 0 or step.terminated):
                game.render()
                if on_frame is not None:
                    on_frame()
                if speed > 0:
                    wait = start + ticks / (TICKS_PER_SECOND * speed) - time.perf_counter()
                    if wait > 0:
                        time.sleep(wait)
            if step.terminated:
                if i + 1 != len(actions) or ticks != step.episode_tick:
                    raise ValueError("Replay terminated at a different step")
                snapshot = step.snapshot
                events = snapshot.episode_events
                if events is None or events.projectile_kills is None:
                    raise ValueError("Runtime lacks combat event counters")
                observed = Episode(expected.seed, ticks, snapshot.mode, snapshot.player.score,
                                   events.enemies_destroyed, events.enemies_escaped,
                                   events.lives_lost, events.pickups, events.projectile_kills)
                if observed != expected:
                    raise ValueError(f"Replay diverged: {observed!r} != {expected!r}")
                return observed
    raise ValueError("Replay did not reach a terminal state")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="replay.json or episodes.jsonl")
    parser.add_argument("--render", action="store_true", help="Open a native SDL/OpenGL window")
    parser.add_argument("--speed", type=float, default=1, help="Display speed, 0 for unlimited")
    parser.add_argument("--ticks", type=int, help="Stop once at least this many ticks have replayed")
    args = parser.parse_args()
    if args.speed < 0 or args.ticks is not None and args.ticks <= 0:
        parser.error("Invalid replay budget or speed")
    lines = args.trace.read_text()
    records = lines.splitlines() if args.trace.suffix == ".jsonl" else [lines]
    ticks = episodes = clears = 0
    start = time.perf_counter()
    with GameClient(synchronous=True, render_each_step=False, headless=not args.render) as game:
        for line in records:
            trace = json.loads(line)
            actual = replay(game, Episode(**trace["episode"]), trace["actions"], args.render, args.speed)
            ticks += actual.ticks
            episodes += 1
            clears += actual.outcome == "level_over"
            if len(records) == 1:
                print(json.dumps(asdict(actual)))
            if args.ticks and ticks >= args.ticks:
                break
        if not episodes or args.ticks and ticks < args.ticks:
            raise ValueError("Trace does not contain enough gameplay")
        print(json.dumps({"implementation": game.capabilities.implementation, "render": args.render,
                          "episodes": episodes, "clears": clears, "ticks": ticks,
                          "seconds": ticks / TICKS_PER_SECOND, "wall_seconds": time.perf_counter() - start}))


if __name__ == "__main__":
    main()
