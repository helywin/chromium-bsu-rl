import unittest

import numpy as np
import torch

from .agents import DQN_GAMMA, GAMMA, Learner, Model, Rollout, gae, n_step
from .env import (ELAPSED, FEATURES, HERO_DEAD, LEVEL_OVER, MODE, OBS, SCORE, buttons, reward)


class TargetsTest(unittest.TestCase):
    def setUp(self) -> None:
        torch.set_num_threads(1)
        self.batch = Rollout.empty(4, 1)
        self.batch.rewards[:, 0] = [1, 2, 50, 6]
        self.batch.continuation[:, 0] = [1, 0, 1, 1]
        self.batch.values[:, 0] = [2, 4, 0, 3, 7]
        self.batch.obs[:, 0, 0] = [0, 1, 2, 3, 4]

    def test_replay_targets_stop_at_terminal_and_bootstrap_at_boundary(self) -> None:
        r, discount, obs = n_step(self.batch, 3)
        np.testing.assert_allclose(r[:, 0], [1 + DQN_GAMMA*2, 2, 50 + DQN_GAMMA*6, 6])
        np.testing.assert_allclose(discount[:, 0], [0, 0, DQN_GAMMA**2, DQN_GAMMA])
        np.testing.assert_array_equal(obs[2:, 0, 0], [4, 4])

    def test_gae_does_not_mix_episodes(self) -> None:
        adv = gae(self.batch, lam=1.0)
        np.testing.assert_allclose(adv[:, 0], [1 + GAMMA*2 - 2, 2 - 4,
                                             50 + GAMMA*6 + GAMMA**2*7, 6 + GAMMA*7 - 3],
                                   atol=1e-6)

    def test_missed_powerup_score_does_not_drive_reward(self) -> None:
        before = np.zeros((3, OBS + FEATURES), dtype=np.float32)
        after = before.copy()
        after[:, SCORE] = 10_000
        after[:, ELAPSED] = 2
        after[:, MODE] = [0, HERO_DEAD, LEVEL_OVER]
        np.testing.assert_allclose(reward(before, after), [0.008, -1.492, 10.008])

    def test_recorded_press_and_release(self) -> None:
        for i in range(3):
            fire, direction = buttons(i)
            self.assertNotEqual(fire, direction)
            self.assertEqual(buttons(i+3), (direction, direction))
        with self.assertRaises(ValueError):
            buttons(6)

    def test_optional_mask_preserves_choice_among_safe_moves(self) -> None:
        states = np.zeros((3, FEATURES), dtype=np.float32)
        risk = np.array([[0, 0, 0], [75, 0, 0], [10, 20, 0]], np.float32)
        for algo in ("dqn", "ppo"):
            policy = Model(algo).eval()
            # Equal network scores make the first available direction deterministic.
            np.testing.assert_array_equal(policy.greedy(states), [0, 0, 0])
            np.testing.assert_array_equal(policy.greedy(states, risk), [0, 1, 2])

    def test_real_parameter_updates(self) -> None:
        torch.manual_seed(21)
        rng = np.random.default_rng(21)
        batch = Rollout.empty(128, 8)
        batch.obs[:] = rng.standard_normal(batch.obs.shape)
        batch.actions[:] = rng.integers(3, size=batch.actions.shape)
        batch.rewards[:] = rng.standard_normal(batch.rewards.shape)
        batch.values.fill(0)
        batch.log_probs.fill(-np.log(3))
        batch.continuation.fill(1)
        for algo in ("dqn", "ppo"):
            learner = Learner(Model(algo), torch.device("cpu"))
            initial = [p.detach().clone() for p in learner.model.parameters()]
            for _ in range(8 if algo == "dqn" else 1):
                learner.update(batch, 0.5)
            self.assertGreater(learner.updates, 0)
            self.assertTrue(any(not torch.equal(p, q) for p, q in zip(learner.model.parameters(), initial)))
