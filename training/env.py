"""Batched, independent native games. Rows contain diagnostics then policy input."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import select
import struct
import subprocess
from tempfile import TemporaryDirectory
from typing import Sequence

import numpy as np
from numpy.typing import NDArray

from chromium_rl import Action

FloatArray = NDArray[np.float32]
IntArray = NDArray[np.int64]
ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "build/training/worker"
TICKS_PER_SECOND = 50
HOUR = 3600 * TICKS_PER_SECOND
REPEAT = 2
FEATURES = 80
TAPPED = 16
RISK = slice(17, 20)
OBS = 20
SCHEMA = 31006
LEVEL_OVER, HERO_DEAD = 2, 3
TAG, TICKS, ELAPSED, MODE, SCORE, DESTROYED, ESCAPED, LOST, PICKUPS, KILLS, DAMAGE, FRACTION, SHIELD_DAMAGE, LIVES, X, Y = range(TAPPED)
BUTTONS = (Action.DOWN_LEFT, Action.DOWN, Action.DOWN_RIGHT)
COMMANDS = tuple(struct.pack("=iI", index, 0) for index in range(len(BUTTONS)))


def buttons(index: int) -> tuple[Action, ...]:
    """Expand one decision into original, one-tick GameClient inputs."""
    if not 0 <= index < 2 * len(BUTTONS):
        raise ValueError("Unknown recorded action")
    direction = BUTTONS[index % len(BUTTONS)]
    return Action(direction + 9) if index < len(BUTTONS) else direction, direction


@dataclass(frozen=True)
class Episode:
    seed: int
    ticks: int
    outcome: str
    score: float
    destroyed: int
    escaped: int
    lives_lost: int
    pickups: int
    projectile_kills: int

    @classmethod
    def read(cls, seed: int, row: FloatArray) -> Episode:
        outcome = {LEVEL_OVER: "level_over", HERO_DEAD: "hero_dead"}[int(row[MODE])]
        return cls(seed, int(row[ELAPSED]), outcome, float(row[SCORE]), int(row[DESTROYED]),
                   int(row[ESCAPED]), int(row[LOST]), int(row[PICKUPS]), int(row[KILLS]))


class Arena:
    """One short request per game, all sent before waiting for the replies."""

    def __init__(self, count: int, *, render: bool = False, assist: bool = False):
        if count < 1:
            raise ValueError("Need at least one game")
        if render and count != 1:
            raise ValueError("Only one game can use the recording display")
        self._render = render
        self.assist = assist
        self.count = count
        self._stack = ExitStack()
        self._inputs: list[int] = []
        self._outputs: list[int] = []

    def __enter__(self) -> Arena:
        with self._stack as stack:
            for _ in range(self.count):
                state = stack.enter_context(TemporaryDirectory(prefix="bsu-"))
                env = os.environ.copy()
                if not self._render:
                    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
                        env.pop(name, None)
                env.update(CHROMIUM_BSU_RL_STATE_DIR=state, CHROMIUM_BSU_DATA=str(ROOT / "game/data"),
                           CHROMIUM_BSU_SCORE=state + "/scores", CHROMIUM_BSU_RL_PROTOCOL="1",
                           CHROMIUM_BSU_RL_SYNCHRONOUS="1", CHROMIUM_BSU_RL_HEADLESS=str(int(not self._render)),
                           CHROMIUM_BSU_RL_RENDER="0", BSU_TRAINING_ASSIST=str(int(self.assist)))
                proc = subprocess.Popen([str(WORKER), "--window", "--vidmode", "1", "--noaudio"],
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
                stack.callback(self._close, proc)
                assert proc.stdin is not None and proc.stdout is not None
                self._inputs.append(proc.stdin.fileno())
                self._outputs.append(proc.stdout.fileno())
            self._stack = stack.pop_all()
        return self

    @staticmethod
    def _close(proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def __exit__(self, *args: object) -> None:
        self._stack.close()
        self._inputs.clear()
        self._outputs.clear()

    def _receive(self, i: int, row: FloatArray) -> None:
        fd = self._outputs[i]
        if not select.select([fd], [], [], 15)[0]:
            raise TimeoutError(f"Native worker {i} timed out")
        if os.readv(fd, [row]) != row.nbytes or row[TAG] != SCHEMA:
            raise RuntimeError(f"Worker {i} exited or has a different schema. Rebuild training/build.sh")

    def restart(self, frame: FloatArray, i: int, seed: int) -> None:
        os.write(self._inputs[i], struct.pack("=iI", -1, seed))
        self._receive(i, frame[i])
        if frame[i, ELAPSED] != 0 or frame[i, MODE] != 0:
            raise RuntimeError("Invalid reset state")

    def reset(self, seeds: Sequence[int]) -> FloatArray:
        if len(seeds) != self.count:
            raise ValueError("Need one seed for each game")
        frame = np.empty((self.count, OBS + FEATURES), dtype=np.float32)
        for i, seed in enumerate(seeds):
            self.restart(frame, i, seed)
        return frame

    def advance(self, frame: FloatArray, i: int, level: int) -> None:
        """Accept level completion without resetting the game or its counters."""
        if frame[i, MODE] != LEVEL_OVER:
            raise ValueError("Only a completed level can advance")
        before = frame[i, :OBS].copy()
        os.write(self._inputs[i], struct.pack("=iI", -2, level))
        self._receive(i, frame[i])
        if (frame[i, MODE] != 0 or frame[i, TICKS] != 0 or frame[i, ELAPSED] != before[ELAPSED]
                or not np.array_equal(frame[i, SCORE:LIVES+1], before[SCORE:LIVES+1])):
            raise RuntimeError("The game did not preserve the campaign state")

    def training_start(self, frame: FloatArray, i: int, level: int) -> None:
        """Practise later levels from a clean reset. Never used for evaluation."""
        if not 2 <= level <= 32 or frame[i, ELAPSED] != 0 or frame[i, MODE] != 0:
            raise ValueError("Training start requires a fresh reset and level 2..32")
        before = frame[i, :OBS].copy()
        os.write(self._inputs[i], struct.pack("=iI", -3, level))
        self._receive(i, frame[i])
        if not np.array_equal(frame[i, :LIVES+1], before[:LIVES+1]):
            raise RuntimeError("Training start altered the clock or initial counters")

    def load_policy(self, weights: bytes) -> None:
        """Send a frozen policy once. Only the campaign fast path uses it."""
        request = struct.pack("=iI", -4, len(weights)) + weights
        response = np.empty(OBS + FEATURES, dtype=np.float32)
        for i, fd in enumerate(self._inputs):
            sent = 0
            while sent < len(request):
                sent += os.write(fd, request[sent:])
            self._receive(i, response)

    def render(self, frame: FloatArray) -> None:
        """Draw the current frame and check that rendering left gameplay untouched."""
        if not self._render:
            raise ValueError("Rendering requires a display")
        os.write(self._inputs[0], struct.pack("=iI", -6, 0))
        after = np.empty(OBS + FEATURES, dtype=np.float32)
        self._receive(0, after)
        if after[TICKS] != 0 or not np.array_equal(frame[0, ELAPSED:], after[ELAPSED:]):
            raise RuntimeError("Rendering changed the recorded game state")

    def play_chunk(self, active: Sequence[int], remaining: int) -> FloatArray:
        """Run locally until a terminal state, the requested budget or 4096 ticks."""
        limit = min(4096, remaining)
        command = struct.pack("=iI", -5, limit)
        frame = np.zeros((self.count, OBS + FEATURES), dtype=np.float32)
        for i in active:
            os.write(self._inputs[i], command)
        for i in active:
            self._receive(i, frame[i])
            ticks = int(frame[i, TICKS])
            if not 0 < ticks < limit + REPEAT or (ticks < limit and not frame[i, MODE]):
                raise RuntimeError("Invalid native inference clock")
        if not np.isfinite(frame).all():
            raise RuntimeError("Non-finite native state")
        return frame

    def step(self, actions: IntArray, active: Sequence[int] | None = None) -> FloatArray:
        if actions.shape != (self.count,) or (actions < 0).any() or (actions >= len(BUTTONS)).any():
            raise ValueError("Need one valid action per game")
        frame = np.zeros((self.count, OBS + FEATURES), dtype=np.float32)
        ids = range(self.count) if active is None else active
        choices = actions.tolist()
        for i in ids:
            os.write(self._inputs[i], COMMANDS[choices[i]])
        for i in ids:
            self._receive(i, frame[i])
        ticks = frame[:, TICKS] if active is None else frame[active, TICKS]
        if not np.isfinite(frame).all() or (ticks < 1).any() or (ticks > REPEAT).any():
            raise RuntimeError("Invalid native step")
        return frame


def reward(previous: FloatArray, current: FloatArray) -> FloatArray:
    """Shape the sparse end result without paying for missed power-up score."""
    d = current - previous
    result = (0.004 * d[:, ELAPSED] + 0.38 * d[:, DESTROYED] + 0.5 * d[:, FRACTION]
              + 0.002 * d[:, DAMAGE] + 0.5 * d[:, PICKUPS] - 0.7 * d[:, ESCAPED]
              - 1.2 * d[:, LOST] - 0.005 * d[:, SHIELD_DAMAGE]
              - 2.5 * np.maximum(0, -d[:, OBS + 5]))
    result += 0.85 * (d[:, LIVES] + d[:, LOST])
    result += 1.05 * np.maximum(0, d[:, OBS + 8:OBS + 11]).sum(axis=1)
    # Measure alignment against the same target even when the ordered set changes.
    target = previous[:, OBS + 65] * 20
    distance = np.abs(target - d[:, X])
    approach = np.abs(target) - distance
    result += previous[:, OBS + 64] * previous[:, OBS + 7] * (
        0.095 * approach + 0.04 * np.maximum(0, 1 - distance))
    # One boss has much more health than a wave. Credit incremental hits during
    # the encounter so going out of range to wait for survival points loses out.
    result += (previous[:, OBS + 19] > 0.70) * (0.006 * d[:, DAMAGE] - 0.01)
    result += 10 * (current[:, MODE] == LEVEL_OVER) - 1.5 * (current[:, MODE] == HERO_DEAD)
    return np.asarray(result, dtype=np.float32)
