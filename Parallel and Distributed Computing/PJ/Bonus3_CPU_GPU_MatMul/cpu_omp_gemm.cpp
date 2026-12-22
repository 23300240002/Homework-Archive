#include <omp.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <iomanip>
#include <iostream>
#include <random>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
using Index = std::size_t;

std::vector<float> make_matrix(Index n, std::uint32_t seed) {
    std::mt19937 rng(seed);
    std::uniform_real_distribution<float> dist(-1.0f, 1.0f);
    std::vector<float> m(n * n);
    for (float& v : m) v = dist(rng);
    return m;
}

void gemm_naive_ijk(const std::vector<float>& A, const std::vector<float>& B,
                    std::vector<float>& C, Index n, int threads) {
    std::fill(C.begin(), C.end(), 0.0f);
    #pragma omp parallel for schedule(static) num_threads(threads)
    for (std::int64_t ii = 0; ii < static_cast<std::int64_t>(n); ++ii) {
        const Index i = static_cast<Index>(ii);
        for (Index j = 0; j < n; ++j) {
            float acc = 0.0f;
            for (Index k = 0; k < n; ++k) {
                acc += A[i * n + k] * B[k * n + j];
            }
            C[i * n + j] = acc;
        }
    }
}

void gemm_ikj(const std::vector<float>& A, const std::vector<float>& B,
              std::vector<float>& C, Index n, int threads) {
    std::fill(C.begin(), C.end(), 0.0f);
    #pragma omp parallel for schedule(static) num_threads(threads)
    for (std::int64_t ii = 0; ii < static_cast<std::int64_t>(n); ++ii) {
        const Index i = static_cast<Index>(ii);
        float* c_row = &C[i * n];
        for (Index k = 0; k < n; ++k) {
            const float a_ik = A[i * n + k];
            const float* b_row = &B[k * n];
            for (Index j = 0; j < n; ++j) {
                c_row[j] += a_ik * b_row[j];
            }
        }
    }
}

void gemm_tiled(const std::vector<float>& A, const std::vector<float>& B,
                std::vector<float>& C, Index n, int threads, Index block = 64) {
    std::fill(C.begin(), C.end(), 0.0f);
    const std::int64_t tiles = static_cast<std::int64_t>((n + block - 1) / block);
    #pragma omp parallel for collapse(2) schedule(static) num_threads(threads)
    for (std::int64_t bi = 0; bi < tiles; ++bi) {
        for (std::int64_t bj = 0; bj < tiles; ++bj) {
            const Index i0 = static_cast<Index>(bi) * block;
            const Index j0 = static_cast<Index>(bj) * block;
            const Index i_end = std::min(i0 + block, n);
            const Index j_end = std::min(j0 + block, n);
            for (Index k0 = 0; k0 < n; k0 += block) {
                const Index k_end = std::min(k0 + block, n);
                for (Index i = i0; i < i_end; ++i) {
                    float* c_row = &C[i * n];
                    for (Index k = k0; k < k_end; ++k) {
                        const float a_ik = A[i * n + k];
                        const float* b_row = &B[k * n];
                        for (Index j = j0; j < j_end; ++j) {
                            c_row[j] += a_ik * b_row[j];
                        }
                    }
                }
            }
        }
    }
}

float max_abs_diff(const std::vector<float>& x, const std::vector<float>& y) {
    float worst = 0.0f;
    for (Index i = 0; i < x.size(); ++i) {
        worst = std::max(worst, std::fabs(x[i] - y[i]));
    }
    return worst;
}

double median(std::vector<double> vals) {
    std::sort(vals.begin(), vals.end());
    const Index m = vals.size() / 2;
    return vals.size() % 2 == 0 ? (vals[m - 1] + vals[m]) * 0.5 : vals[m];
}

void self_test() {
    for (Index n : {17u, 64u, 128u, 193u}) {
        auto A = make_matrix(n, 101);
        auto B = make_matrix(n, 202);
        std::vector<float> ref(n * n), c1(n * n), c2(n * n);
        gemm_naive_ijk(A, B, ref, n, 1);
        for (int t : {1, 2, 4, 8}) {
            gemm_ikj(A, B, c1, n, t);
            gemm_tiled(A, B, c2, n, t, 32);
            const float e1 = max_abs_diff(ref, c1);
            const float e2 = max_abs_diff(ref, c2);
            if (e1 > 1e-3f || e2 > 1e-3f) {
                throw std::runtime_error("Numerical mismatch at n=" + std::to_string(n));
            }
        }
    }
    std::cout << "PASS: OpenMP naive/ikj/tiled GEMM verified against reference\n";
}

void benchmark(int repeats) {
    const std::vector<Index> sizes{128, 256, 512, 1024, 2048};
    const std::vector<int> threads_list{1, 2, 4, 8};

    std::cout << "variant,n,threads,repeats,median_ms,gflops,speedup_vs_own_1t,speedup_vs_naive_1t\n";
    std::cout << std::fixed << std::setprecision(4);

    for (Index n : sizes) {
        const auto A = make_matrix(n, 2026);
        const auto B = make_matrix(n, 2027);
        std::vector<float> C(n * n);
        const double flops = 2.0 * static_cast<double>(n) * n * n;

        // Reference naive 1-thread time (for n=2048 run 1 repeat to keep runtime reasonable)
        double naive_1t = 0.0;
        {
            const int nr = (n <= 512) ? repeats : 1;
            std::vector<double> ts;
            for (int r = 0; r < nr; ++r) {
                const auto t0 = std::chrono::steady_clock::now();
                gemm_naive_ijk(A, B, C, n, 1);
                const auto t1 = std::chrono::steady_clock::now();
                ts.push_back(std::chrono::duration<double, std::milli>(t1 - t0).count());
            }
            naive_1t = median(ts);
            const double gf = (flops / (naive_1t * 1e-3)) / 1e9;
            std::cout << "naive_ijk," << n << ",1," << nr << ',' << naive_1t << ','
                      << gf << ",1.0000,1.0000\n";
        }
        std::vector<float> ref_C = C;

        for (const char* raw_variant : {"reorder_ikj", "tiled_blocked"}) {
            const std::string variant(raw_variant);
            double own_1t = 0.0;
            for (int t : threads_list) {
                // Warmup once
                if (variant == "reorder_ikj") gemm_ikj(A, B, C, n, t);
                else gemm_tiled(A, B, C, n, t, 64);

                const float err = max_abs_diff(ref_C, C);
                if (err > 1e-2f) {
                    throw std::runtime_error("Mismatch in benchmark variant " + variant);
                }

                const int reps = (n == 2048 && t == 1) ? std::min(repeats, 2) : repeats;
                std::vector<double> ts;
                for (int r = 0; r < reps; ++r) {
                    const auto t0 = std::chrono::steady_clock::now();
                    if (variant == "reorder_ikj") gemm_ikj(A, B, C, n, t);
                    else gemm_tiled(A, B, C, n, t, 64);
                    const auto t1 = std::chrono::steady_clock::now();
                    ts.push_back(std::chrono::duration<double, std::milli>(t1 - t0).count());
                }
                const double med = median(ts);
                if (t == 1) own_1t = med;
                const double gf = (flops / (med * 1e-3)) / 1e9;
                std::cout << variant << ',' << n << ',' << t << ',' << reps << ','
                          << med << ',' << gf << ',' << (own_1t / med) << ','
                          << (naive_1t / med) << '\n';
                std::cout.flush();
            }
        }
    }
}
}  // namespace

int main(int argc, char** argv) {
    try {
        if (argc == 2 && std::string(argv[1]) == "--test") {
            self_test();
            return 0;
        }
        if ((argc == 2 || argc == 3) && std::string(argv[1]) == "--benchmark") {
            int repeats = (argc == 3) ? std::stoi(argv[2]) : 3;
            benchmark(repeats);
            return 0;
        }
        std::cerr << "Usage: cpu_omp_gemm --test | --benchmark [repeats]\n";
        return 2;
    } catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
}
