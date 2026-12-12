// Copyright 2026 Chromium B.S.U. for RL contributors.
// Clarified Artistic License, see game/COPYING.
// Headless transport linked against the same game objects as the JSON client.
#include "rl/SnapshotBridge.h"
#include "Global.h"
#include "Audio.h"
#include "HeroAircraft.h"
#include "EnemyFleet.h"
#include "EnemyAmmo.h"
#include "PowerUps.h"
#include "controls.h"
#include "fast_policy.h"
#include <algorithm>
#include <cmath>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unistd.h>

namespace {
int channel = -1;
bool display = false;
bool assist = false;
bool tapped = false;
int elapsed = 0;
int lastDirection = 0;
FastPolicy policy;
constexpr int repeat = 2;
constexpr int horizon = 4;
constexpr int dimensions = 80;
// Keep only recent fire origins. The ordinary projectiles travel vertically
// at 0.5 units/tick. Their eventual hits are estimates, never simulation edits.
struct Volley {
    float x, y;
    int tick;
    bool extra, beam, heavy;
};
constexpr int volleyCount = 24;
Volley volleys[volleyCount];
int fired = 0;

float incomingDamage(const EnemyAircraft &e) {
    float total = 0;
    for (int i = 0; i < std::min(fired, volleyCount); ++i) {
        const auto &v = volleys[i];
        float age = elapsed - v.tick;
        float dy = e.pos[1] - (v.y + age * 0.5f);
        float dx = e.pos[0] - v.x;
        // A beam can overlap the same target for several ticks. The heavier
        // shot alternates sides, so only give it partial expected credit.
        if (v.beam && e.pos[1] > v.y + 0.3f + age * .2f + e.size[1]
                && std::abs(dx) < e.size[0] - .1f) total += e.size[1] * 30;
        if (v.heavy && e.pos[1] > v.y - .4f + age * .3f + e.size[1]
                && std::abs(dx) < e.size[0] + .6f) total += 15.f;
        if (dy < e.size[1] || dy > 22.f) continue;
        for (float offset : {-0.3f, 0.3f}) {
            if (std::abs(dx - offset) < e.size[0]) total += 3.5f;
            if (v.extra && std::abs(dx - offset*1.5f) < e.size[0]) total += 3.5f;
        }
    }
    return total;
}
struct Frame {
    float stats[20]; // 16 game statistics, tap flag, 3 optional excess-risk estimates
    float obs[dimensions];
};
static_assert(sizeof(Frame) == 400);

float clip(float x) { return std::clamp(x, -1.f, 1.f); }

// Keep a small ordered set without walking or modifying the game's own cursors.
template<class T, int N> struct Nearest {
    const T *items[N] = {};
    float costs[N] = {};
    void add(const T *item, float cost) {
        for (int i = 0; i < N; ++i) {
            if (!items[i] || cost < costs[i]) {
                std::swap(item, items[i]);
                std::swap(cost, costs[i]);
                if (!item) return;
            }
        }
    }
};

Frame encode(float keyboardX, int ticks) {
    Global *g = Global::getInstance();
    const auto &events = g->episodeEvents;
    auto *h = g->hero;
    float x = h->pos[0], y = h->pos[1];
    Frame frame{{31006.f, float(ticks), float(elapsed), float(g->gameMode),
        h->getScore(), float(events.enemiesDestroyed), float(events.enemiesEscaped),
        float(events.livesLost), float(events.pickups), float(events.projectileKills),
        float(events.projectileDamage), float(events.projectileDamageFraction),
        float(events.shieldDamage), float(h->getLives()), x, y, float(tapped)}, {}};
    float *o = frame.obs;
    o[0] = x / 10;
    o[1] = y / 7.5f;
    o[2] = clip(keyboardX / 30);
    o[3] = float(lastDirection);
    o[4] = h->getShields() / 500;
    o[5] = -h->getDamage() / 500;
    o[6] = h->getLives() / 5.f;
    o[7] = h->isVisible();
    for (int i = 0; i < 3; ++i) o[8+i] = clip(h->getAmmoStock(i) / AMMO_REFILL);
    o[11] = clip(2.f * (g->gameSkill - 1.f));

    Nearest<EnemyAircraft, 4> enemies;
    bool intercept = false;
    for (auto *e = g->enemyFleet->firstForSnapshot(); e; e = e->nextForSnapshot()) {
        float dy = e->pos[1] - y;
        if (dy < -e->size[1] || e->damage > 0) continue;
        // Time to cross the player row is only an estimate for moving enemies.
        float eta = dy / std::max(0.025f, -e->vel[1] * g->gameSkill);
        if (e->type == EnemyStraight || e->type == EnemyOmni) {
            float incoming = incomingDamage(*e);
            float left = -e->damage - incoming;
            // Once shots in flight cover at least half the remaining health,
            // the risk mask can resume while the network finishes the target.
            if (dy <= 1.f || 2 * incoming <= -e->damage) intercept = true;
            if (dy > 1.f && left < 0.f) eta += 600;
            else eta -= std::max(0.f, left) * .055f;
        }
        // Gnats circle and cannot escape through the bottom of the screen.
        if (e->type == EnemyGnat) eta += 1000;
        enemies.add(e, eta + (assist ? 6.f : 2.75f) * std::abs(e->pos[0] - x));
    }
    for (int i = 0; i < 4 && enemies.items[i]; ++i) {
        auto *e = enemies.items[i];
        float *f = o + 12 + 8*i;
        float dx = e->pos[0] - x;
        // Either wing is inside a boss hit box. Report the nearer wing when
        // reachable and the inner wing near the wall, away from the centre gun.
        // This changes a distance feature, never the model's movement command.
        if (e->type == EnemyBoss00 || e->type == EnemyBoss01) {
            float wing = e->size[0] - 0.25f;
            bool left = e->pos[0] > 6.f || (e->pos[0] >= -6.f && dx >= 0);
            dx += left ? -wing : wing;
        }
        f[0] = 1;
        f[1] = dx / 20;
        f[2] = clip(dx / 3);
        f[3] = clip(dx);
        f[4] = (e->pos[1] - y) / 20;
        f[5] = clip(-e->vel[1] * g->gameSkill * 7);
        f[6] = clip(-e->damage / (e->type >= EnemyBoss00 ? 15000.f : 160.f));
        f[7] = e->size[0] / 3.5f;
    }
    Nearest<PowerUp, 2> drops;
    for (auto *p = g->powerUps->firstForSnapshot(); p; p = p->next) {
        if (p->pos[1] >= y - 0.85f) drops.add(p, p->pos[1] - y);
    }
    for (int i = 0; i < 2 && drops.items[i]; ++i) {
        auto *p = drops.items[i];
        float *f = o + 44 + 6*i;
        f[0] = 1;
        f[1] = (p->pos[0] - x) / 20;
        f[2] = clip((p->pos[0] - x) / 3);
        f[3] = clip((p->pos[1] - y) / 5);
        f[4] = p->type >= PowerUps::HeroAmmo00;
        f[5] = p->type / 5.f;
    }
    // A separate point of interest preserves the actual enemy features when
    // a falling pickup is about to cross the player row. This is an estimate
    // of urgency, not a test for a successful pickup.
    float target = o[13] * 20;
    bool urgent = false;
    if (auto *p = drops.items[0]) {
        float dx = p->pos[0] - x, dy = p->pos[1] - y;
        bool useful = p->type >= PowerUps::HeroAmmo00
            || (p->type == PowerUps::SuperShields && o[4] < 1.2f)
            || (p->type == PowerUps::Repair && o[5] < 0.6f)
            || (p->type == PowerUps::Shields && o[4] < 0.35f);
        bool pressure = o[12] > 0 && o[16] < (assist ? .10f : .20f)
            && o[17] > .02f && std::abs(dx - target) > 2;
        if (useful && !pressure && dy < std::abs(dx) * (assist ? .08f : .055f) + .2f) {
            target = dx;
            urgent = true;
        }
    }
    o[64] = urgent ? 1.f : o[12];
    o[65] = target / 20;
    o[66] = clip(target / 3);
    o[67] = urgent;

    // Compare nearby hazards for the three horizontal inputs. Extrapolate
    // key inertia for four ticks and coasting for eight more. This estimate
    // omits collision impulses and does not advance the game or read its RNG.
    float path[3][3*horizon];
    for (int action = 0; action < 3; ++action) {
        int dx = action - 1;
        float v = keyboardX, px = x;
        if (dx && dx != lastDirection) v += dx * 5.f;
        for (int k = 0; k < 3*horizon; ++k) {
            if (k < horizon) v += dx * (2.f + std::abs(v) * 0.4f);
            v *= 0.7f;
            px = std::clamp(px + int(v) * 0.03f, -10.f, 10.f);
            path[action][k] = px;
        }
        // Endpoint and coasting alignment with the point of interest. The
        // learner can compare steering, braking and preserving its momentum.
        float after = std::abs(x + target - path[action][horizon-1]);
        float coast = std::abs(x + target - path[action][2*horizon-1]);
        o[68+action] = o[64] * clip((std::abs(target) - after) / 3);
        o[71+action] = o[64] * std::max(0.f, 1.f - after);
        o[74+action] = o[64] * clip((std::abs(target) - coast) / 3);
        o[77+action] = o[64] * std::max(0.f, 1.f - coast);
    }
    for (int t = 0; t < NUM_ENEMY_AMMO_TYPES; ++t) {
        for (auto *b = g->enemyAmmo->firstForSnapshot(t); b; b = b->next) {
            if (b->vel[1] >= -0.001f) continue;
            float eta = (y - b->pos[1]) / b->vel[1];
            if (eta < -4 || eta > 24) continue;
            float offset = b->pos[0] + eta*b->vel[0] - x;
            if (std::abs(offset) < 1.f) o[eta < 9 ? 62 : 63] += b->damage / 75;
            float risk[6] = {};
            for (int k = 0; k < 3*horizon; ++k) {
                float dy = std::abs(b->pos[1] + (k+1)*b->vel[1] - y);
                if (dy > 0.95f) continue;
                float bx = b->pos[0] + (k+1)*b->vel[0];
                for (int a = 0; a < 3; ++a) {
                    float dist = std::abs(bx - path[a][k]) + dy;
                    int j = a + (k < horizon ? 0 : 3);
                    risk[j] = std::max(risk[j], clip((0.95f - dist) * 5.f));
                }
            }
            for (int j = 0; j < 6; ++j) o[56+j] += risk[j] * b->damage / 75;
        }
    }
    for (int i = 56; i < 64; ++i) o[i] = clip(o[i]);
    // Escapes directly cost a life. Leave every direction available when
    // fast descending enemies still need intercepting.
    if (assist && !intercept) Controls::Exposure().estimate(keyboardX, lastDirection, frame.stats + 17);
    return frame;
}
}

namespace SnapshotBridge {
bool initialize() {
    const char *state = std::getenv("CHROMIUM_BSU_RL_STATE_DIR");
    if (!state || !*state || std::strlen(state) >= 180) return false;
    const char *mode = std::getenv("CHROMIUM_BSU_RL_HEADLESS");
    display = mode && !std::strcmp(mode, "0");
    const char *controls = std::getenv("BSU_TRAINING_ASSIST");
    assist = controls && !std::strcmp(controls, "1");
    std::signal(SIGPIPE, SIG_IGN);
    channel = dup(STDOUT_FILENO);
    return channel >= 0 && dup2(STDERR_FILENO, STDOUT_FILENO) >= 0;
}
bool synchronous() { return true; }
bool headless() { return !display; }
bool automaticRendering() { return false; }
void waitForInput() {}  // pump blocks until the next command or EOF

bool pump(float &kx, float &, TickFunction tick, void *context, RenderFunction render,
          ResetFunction reset) {
    // Each header and reply fits in an atomic pipe write. Only policy loading
    // has an additional payload, read in full before acknowledging the request.
    struct { int32_t action; uint32_t argument; } cmd;
    if (std::fread(&cmd, sizeof(cmd), 1, stdin) != 1) return true;
    int actual = 0;
    if (cmd.action == -6) {
        if (!display || !render(context)) return true;
    } else if (cmd.action == -4) {
        if (!policy.load(stdin, cmd.argument)) return true;
    } else if (cmd.action == -1) {
        reset(cmd.argument, context);
        tapped = false;
        elapsed = fired = lastDirection = 0;
    } else if (cmd.action == -3) {
        // Curriculum starts are permitted only before the first action of a
        // fresh training game. Do not award ticks, score, or level clears.
        auto *g = Global::getInstance();
        if (elapsed || g->gameLevel != 1 || g->gameMode != Global::Game
                || cmd.argument < 2 || cmd.argument > 32) return true;
        while (uint32_t(g->gameLevel) < cmd.argument) g->gotoNextLevel();
        if (g->gameFrame != 0) return true;
    } else if (cmd.action == -2) {
        // Same transition as pressing a key on the desktop level-over screen.
        // Neither the intermission nor the command advances a gameplay tick.
        auto *g = Global::getInstance();
        if (g->gameMode != Global::LevelOver) return true;
        g->gotoNextLevel();
        g->gameMode = Global::Game;
        g->audio->setMusicMode(Audio::MusicGame);
        if (uint32_t(g->gameLevel) != cmd.argument || g->gameFrame != 0) return true;
        fired = 0;
    } else {
        bool local = cmd.action == -5;
        if (Global::gameMode != Global::Game || (local && (cmd.argument < 1 || cmd.argument > 4096)))
            return true;
        do {
            int choice = cmd.action;
            if (local) {
                Frame state = encode(kx, 0);
                choice = policy.predict(state.obs, state.stats + 17);
            }
            if (choice < 0 || choice > 2) return true;
            tapped = !assist || Controls::tap(kx, choice-1, lastDirection);
            lastDirection = choice - 1;
            // One decision holds a direction and optionally taps fire once.
            for (int i = 0; i < repeat && Global::gameMode == Global::Game; ++i) {
                auto *h = Global::hero;
                float beam = h->getAmmoStock(1), heavy = h->getAmmoStock(2);
                if (!tick(lastDirection, 1, tapped && i == 0, context)) return true;
                ++actual;
                ++elapsed;
                if (tapped && i == 0 && h->isVisible()) {
                    volleys[fired++ % volleyCount] = {h->pos[0], h->pos[1]+0.8f,
                                                       elapsed, h->getAmmoStock(0) > 0,
                                                       h->getAmmoStock(1) < beam, h->getAmmoStock(2) < heavy};
                }
            }
        } while (local && uint32_t(actual) < cmd.argument && Global::gameMode == Global::Game);
    }
    Frame result = encode(kx, actual);
    return write(channel, &result, sizeof(result)) != sizeof(result);
}
}
