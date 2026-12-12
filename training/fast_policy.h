// Copyright 2026 Chromium B.S.U. for RL contributors.
// Clarified Artistic License, see game/COPYING.
#pragma once
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <limits>

// CPU inference for the frozen 80 -> 128 -> 128 -> 3 policy. All matrices are
// input-major so each input scales a contiguous row. No training or game state.
class FastPolicy {
    static constexpr int width = 128;
    alignas(64) float w0[80][width], b0[width], w1[width][width], b1[width];
    float w2[width][3], b2[3];
    bool ready = false;

    template<int N>
#if defined(__GNUC__) && !defined(__clang__) && defined(__x86_64__)
    __attribute__((target_clones("fma", "default"), optimize("O3")))
#endif
    static void layer(const float *input, const float (&weight)[N][width],
                      const float *bias, float *__restrict output) {
        std::copy_n(bias, width, output);
        for (int i = 0; i < N; ++i) {
            for (int j = 0; j < width; ++j) output[j] += input[i] * weight[i][j];
        }
        for (int j = 0; j < width; ++j) output[j] = std::tanh(output[j]);
    }

public:
    bool load(FILE *file, unsigned bytes) {
        auto read = [file](auto &part) {
            return std::fread(&part, sizeof(part), 1, file) == 1;
        };
        ready = bytes == sizeof(w0)+sizeof(b0)+sizeof(w1)+sizeof(b1)+sizeof(w2)+sizeof(b2)
            && read(w0) && read(b0) && read(w1) && read(b1) && read(w2) && read(b2);
        return ready;
    }

    int predict(const float (&obs)[80], const float *risk) const {
        if (!ready) return -1;
        alignas(64) float h0[width], h1[width];
        layer(obs, w0, b0, h0);
        layer(h0, w1, b1, h1);
        float logits[3];
        std::copy_n(b2, 3, logits);
        for (int i = 0; i < width; ++i) {
            for (int j = 0; j < 3; ++j) logits[j] += h1[i] * w2[i][j];
        }
        for (int j = 0; j < 3; ++j) {
            if (risk[j] > 0) logits[j] = -std::numeric_limits<float>::infinity();
        }
        return int(std::max_element(logits, logits + 3) - logits);
    }
};
