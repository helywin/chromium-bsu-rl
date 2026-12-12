"""Exercise the two native executables, including resets and partial final actions."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch

from chromium_rl import GameClient
from training.agents import Model
from training.campaign import play_campaign
from training.env import (Arena, DAMAGE, DESTROYED, ELAPSED, ESCAPED, FRACTION, SCHEMA,
                          KILLS, LIVES, LOST, MODE, OBS, PICKUPS, REPEAT, RISK, SCORE, SHIELD_DAMAGE,
                          TICKS, X, Y, buttons)


class NativeTest(unittest.TestCase):
    def test_game_client_parity(self) -> None:
        rng = np.random.default_rng(123)
        partial = False
        modes = ("game", "menu", "level_over", "hero_dead")
        with Arena(1) as fast, GameClient(synchronous=True, render_each_step=False, headless=True) as game:
            for seed in (7, 912, 0, 2**32 - 1, 1):
                game.reset(seed=seed)
                initial = fast.reset([seed])[0]
                self.assertEqual(initial[ELAPSED], 0)
                self.assertEqual(initial[LOST], 0)
                for _ in range(2000):
                    action = rng.integers(3, size=1)
                    row = fast.step(action)[0]
                    sequence = buttons(int(action[0]))
                    for count, button in enumerate(sequence, 1):
                        result = game.step(button)
                        if result.terminated:
                            break
                    state = result.snapshot
                    events = state.episode_events
                    assert events is not None
                    self.assertEqual(count, row[TICKS])
                    self.assertEqual(result.episode_tick, row[ELAPSED])
                    self.assertEqual(state.mode, modes[int(row[MODE])])
                    self.assertEqual(state.player.position[:2], (row[X], row[Y]))
                    self.assertEqual(state.player.lives_counter, row[LIVES])
                    self.assertEqual(state.player.score, row[SCORE])
                    self.assertEqual(events.enemies_destroyed, row[DESTROYED])
                    self.assertEqual(events.enemies_escaped, row[ESCAPED])
                    self.assertEqual(events.lives_lost, row[LOST])
                    self.assertEqual(events.pickups, row[PICKUPS])
                    self.assertEqual(events.projectile_kills, row[KILLS])
                    self.assertEqual(events.projectile_damage, row[DAMAGE])
                    self.assertEqual(np.float32(events.projectile_damage_fraction), row[FRACTION])
                    self.assertEqual(np.float32(events.shield_damage), row[SHIELD_DAMAGE])
                    if result.terminated:
                        partial |= count < len(sequence)
                        break
                else:
                    self.fail("The random action sequence did not terminate")
        self.assertTrue(partial)

    def test_isolated_resets(self) -> None:
        with Arena(2) as arena:
            initial = arena.reset([47, 47])
            for _ in range(20):
                frame = arena.step(np.array([0, 0]))
                np.testing.assert_array_equal(frame[0], frame[1])
            arena.restart(frame, 0, 47)
            np.testing.assert_array_equal(frame[0], initial[0])
            self.assertEqual(frame[1, ELAPSED], 20 * REPEAT)
            with self.assertRaises(ValueError):
                arena.step(np.array([-1, 0]))

    def test_curriculum_only_starts_before_the_first_tick(self) -> None:
        with Arena(1) as arena:
            frame = arena.reset([1024])
            start = frame.copy()
            arena.training_start(frame, 0, 10)
            self.assertGreater(frame[0, OBS + 11], start[0, OBS + 11])
            np.testing.assert_array_equal(frame[0, :LIVES+1], start[0, :LIVES+1])
            frame = arena.step(np.array([1]))
            with self.assertRaises(ValueError):
                arena.training_start(frame, 0, 12)
            np.testing.assert_array_equal(arena.reset([1024]), start)

    def test_campaign_clock_and_independent_trials(self) -> None:
        # A constant direction loses early. Check both accounting modes with
        # the same native first game, including wraparound of the next seed.
        torch.set_num_threads(1)
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            path = output / "constant.pt"
            policy = Model("dqn")
            for parameter in policy.parameters():
                parameter.detach().zero_()
            torch.save({"algo": "dqn", "schema": SCHEMA, "weights": policy.state_dict()}, path)
            runs = play_campaign(path, output / "trials", 2**32 - 2, 5000, trials=2)
            self.assertEqual(runs["survived"], 0)
            results = runs["results"]
            assert isinstance(results, list)
            self.assertEqual(len(results), 2)
            self.assertTrue(all(r["game_overs"] == 1 for r in results))
            first_ticks = results[1]["ticks"]
            report = play_campaign(path, output / "cumulative", 2**32 - 1, first_ticks + 1)
            self.assertEqual(report["ticks"], first_ticks + REPEAT)
            self.assertEqual(report["game_overs"], 1)
            self.assertEqual(report["longest_game_seconds"], first_ticks / 50)
            native = play_campaign(path, output / "fast", 2**32 - 1, first_ticks + 1, fast=True)
            for key in ("ticks", "decisions", "game_overs", "levels_cleared", "longest_game_seconds"):
                self.assertEqual(report[key], native[key])
            multiple = play_campaign(path, output / "reuse", 10, 7, trials=19, fast=True)
            self.assertEqual(multiple["survived"], 19)
            self.assertEqual(multiple["total_ticks"], 19 * 8)
            self.assertEqual(multiple["last_seed"], 28)

    def test_in_process_actions_against_pytorch(self) -> None:
        torch.set_num_threads(1)
        torch.manual_seed(55)
        for assist in (False, True):
            with self.subTest(assisted=assist):
                self._check_actions(assist)

    def _check_actions(self, assist: bool) -> None:
        with Arena(2, assist=assist) as native, Arena(2, assist=assist) as reference:
            for name in ("dqn", "ppo"):
                model = Model(name).eval()
                state = reference.reset([76, 1234])
                native.reset([76, 1234])
                native.load_policy(model.policy_bytes())
                for _ in range(320):
                    risk = state[:, RISK]
                    self.assertFalse(np.all(risk > 0, axis=1).any())
                    if not assist:
                        self.assertFalse(risk.any())
                    state = reference.step(model.greedy(state[:, OBS:], risk))
                    actual = native.play_chunk([0, 1], REPEAT)
                    np.testing.assert_array_equal(actual, state)
                    if state[:, MODE].any():
                        break
