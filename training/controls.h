// Copyright 2026 Chromium B.S.U. for RL contributors.
// Clarified Artistic License, see game/COPYING.
#pragma once
#include "Global.h"
#include "EnemyAmmo.h"
#include "EnemyFleet.h"
#include "HeroAircraft.h"
#include <algorithm>
#include <cmath>

namespace Controls {
// Extrapolate only the player's ordinary keyboard input. No game ticks, random
// numbers or mutable entity cursors are involved in these estimates.
inline float move(float x, float &v, int direction, int previous) {
    if (direction && direction != previous) v += direction * 5.f;
    v += direction * (2. + std::abs(v) * .4);
    v *= .7f;
    return std::clamp(x + int(v) * .03f, -10.f, 10.f);
}

// With a limited supply, tap fire only when some target is close to the
// player's firing lane. The two-tick input sequence is logged for exact replay.
inline bool tap(float v, int direction, int previous) {
    auto *hero = Global::hero;
    if (hero->getAmmoStock(0) <= 0 && hero->getAmmoStock(1) <= 0 && hero->getAmmoStock(2) <= 0)
        return true;
    float x = move(hero->pos[0], v, direction, previous);
    for (auto *e = Global::enemyFleet->firstForSnapshot(); e; e = e->nextForSnapshot()) {
        if (e->damage > 0 || e->pos[1] < hero->pos[1]) continue;
        if (e->type >= EnemyBoss00 || std::abs(e->pos[0] - x) < e->size[0] + .8f) return true;
    }
    return false;
}

// For each initial action, consider subsequent two-tick key presses over
// eight ticks. This is an estimate: it ignores impulses and new spawns.
class Exposure {
    static constexpr int decisions = 4;
    static constexpr int capacity = 96;
    struct Shot { float x, y, vx, vy, damage; };
    Shot shots[capacity];
    int count = 0;
    float radius = 0;

    float cost(float x, float v, int previous, int direction, int t, float bound) const {
        float path[2];
        path[0] = move(x, v, direction, previous);
        path[1] = move(path[0], v, direction, direction);
        float damage = 0;
        for (int i = 0; i < count; ++i) {
            const auto &s = shots[i];
            for (int k = 0; k < 2; ++k) {
                float time = 2*t + k + 1;
                float distance = std::abs(s.x + time*s.vx - path[k]) + std::abs(s.y + time*s.vy);
                if (distance < radius) {
                    damage += s.damage;
                    break;
                }
            }
        }
        if (t+1 == decisions || damage >= bound) return damage;
        constexpr float discount = .85f;
        float best = 1e6f;
        for (int next = -1; next <= 1; ++next) {
            float limit = std::min(best, (bound - damage) / discount);
            best = std::min(best, cost(path[1], v, direction, next, t+1, limit));
            if (best == 0) break;
        }
        return damage + discount * best;
    }

public:
    void estimate(float v, int previous, float *risk) {
        auto *hero = Global::hero;
        if (!hero->isVisible()) return;
        float x = hero->pos[0], y = hero->pos[1];
        radius = .5f * (hero->getSize(0) + hero->getSize(1));
        for (int t = 0; t < NUM_ENEMY_AMMO_TYPES; ++t) {
            for (auto *b = Global::enemyAmmo->firstForSnapshot(t); b; b = b->next) {
                float height = b->pos[1] - y;
                if (b->vel[1] >= -.001f || height < -radius || height + 2*decisions*b->vel[1] >= radius)
                    continue;
                if (count < capacity)
                    shots[count++] = {b->pos[0], height, b->vel[0], b->vel[1], b->damage};
            }
        }
        if (!count) return;
        for (int i = 0; i < 3; ++i) risk[i] = cost(x, v, previous, i-1, 0, 1e6f);
        float best = *std::min_element(risk, risk+3);
        for (int i = 0; i < 3; ++i) risk[i] -= best;
    }
};
}
