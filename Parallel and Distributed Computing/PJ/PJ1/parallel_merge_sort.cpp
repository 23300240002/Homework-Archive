#include <algorithm>
#include <chrono>
#include <cstdint>
#include <iomanip>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {
using Index = std::size_t;
using Data = std::vector<int>;

Index boundary(Index length, Index parts, Index idx) {
    return (length / parts) * idx + std::min(idx, length % parts);
}

template <typename Function>
void run_jobs(Index jobs, Index thread_limit, const Function& job) {
    const Index workers = std::min(jobs, thread_limit);
    if (workers == 0) return;
    const auto work = [&](Index id) {
        for (Index k = id; k < jobs; k += workers) job(k);
    };
    std::vector<std::thread> threads;
    threads.reserve(workers - 1);
    try {
        for (Index id = 1; id < workers; ++id) threads.emplace_back(work, id);
        work(0);
    } catch (...) {
        for (auto& t : threads) t.join();
        throw;
    }
    for (auto& t : threads) t.join();
}

void merge_ranges(const Data& src, Data& dst, Index a, Index a_end,
                  Index b, Index b_end, Index out) {
    while (a < a_end && b < b_end) {
        dst[out++] = src[a] <= src[b] ? src[a++] : src[b++];
    }
    while (a < a_end) dst[out++] = src[a++];
    while (b < b_end) dst[out++] = src[b++];
}

void local_sort(Data& values, Data& scratch, Index lo, Index hi) {
    if (hi - lo < 2) return;
    const Index mid = lo + (hi - lo) / 2;
    local_sort(values, scratch, lo, mid);
    local_sort(values, scratch, mid, hi);
    merge_ranges(values, scratch, lo, mid, mid, hi, lo);
    for (Index i = lo; i < hi; ++i) values[i] = scratch[i];
}

// Find how many left-run elements belong to the first k merged positions.
// Equal keys from the left run precede equal keys from the right run.
Index left_count(const Data& src, Index lo, Index mid, Index hi, Index k) {
    const Index m = mid - lo;
    const Index n = hi - mid;
    Index low = k > n ? k - n : 0;
    Index high = std::min(k, m);
    while (low < high) {
        const Index i = low + (high - low) / 2;
        const Index j = k - i;
        if (i < m && j > 0 && src[mid + j - 1] >= src[lo + i]) {
            low = i + 1;
        } else {
            high = i;
        }
    }
    return low;
}

struct MergeJob {
    Index lo, mid, hi;
    Index begin, end;
};

void parallel_merge_sort(Data& values, Index thread_count) {
    const Index n = values.size();
    if (n < 2) return;
    const Index blocks = std::min(n, thread_count);
    Data scratch(n);
    run_jobs(blocks, blocks, [&](Index block) {
        local_sort(values, scratch, boundary(n, blocks, block),
                   boundary(n, blocks, block + 1));
    });

    Data* src = &values;
    Data* dst = &scratch;
    for (Index width = 1; width < blocks; width *= 2) {
        const Index groups = 1 + (blocks - 1) / (2 * width);
        std::vector<MergeJob> jobs;
        jobs.reserve(blocks);
        for (Index group = 0; group < groups; ++group) {
            const Index first_block = group * 2 * width;
            const Index lo = boundary(n, blocks, first_block);
            const Index mid = boundary(n, blocks, std::min(blocks, first_block + width));
            const Index hi = boundary(n, blocks, std::min(blocks, first_block + 2 * width));
            const Index shards = std::min(hi - lo,
                blocks / groups + static_cast<Index>(group < blocks % groups));
            for (Index s = 0; s < shards; ++s) {
                jobs.push_back({lo, mid, hi, boundary(hi - lo, shards, s),
                                boundary(hi - lo, shards, s + 1)});
            }
        }
        run_jobs(jobs.size(), blocks, [&](Index idx) {
            const auto [lo, mid, hi, begin, end] = jobs[idx];
            const Index ai = left_count(*src, lo, mid, hi, begin);
            const Index aj = left_count(*src, lo, mid, hi, end);
            merge_ranges(*src, *dst, lo + ai, lo + aj,
                         mid + begin - ai, mid + end - aj, lo + begin);
        });
        // Joining every worker is the barrier before swapping read/write buffers.
        std::swap(src, dst);
    }
    if (src != &values) values.swap(scratch);
}

Data random_input(Index n, std::uint32_t seed) {
    std::mt19937 rng(seed);
    Data input(n);
    for (int& x : input) x = static_cast<int>(rng() % 2000001u) - 1000000;
    return input;
}

void self_test() {
    const std::vector<Index> counts{1, 2, 3, 4, 5, 7, 8, 16};
    Index cases = 0;
    const auto check = [&](const Data& input) {
        Data expected = input;
        std::sort(expected.begin(), expected.end());
        for (Index t : counts) {
            Data trial = input;
            parallel_merge_sort(trial, t);
            if (trial != expected) {
                throw std::runtime_error("Incorrect sort: n=" + std::to_string(input.size()) +
                                         ", threads=" + std::to_string(t));
            }
            ++cases;
        }
    };
    check({});
    check({42});
    check({std::numeric_limits<int>::max(), 0, std::numeric_limits<int>::min(), 0});
    check(Data(257, -7));
    const Data ordered{-4, -2, 0, 0, 3, 5, 8, 11, 20};
    check(ordered);
    check(Data(ordered.rbegin(), ordered.rend()));
    std::mt19937 rng(12345);
    for (Index n = 2; n <= 60; ++n) {
        Data input(n);
        for (int& x : input) x = static_cast<int>(rng() % 9u) - 4;
        check(input);
    }
    check(random_input(100003, 29));
    std::cout << "PASS: " << cases << " comparisons with std::sort\n";
}

double median(std::vector<double> samples) {
    std::sort(samples.begin(), samples.end());
    const Index mid = samples.size() / 2;
    return samples.size() % 2 == 0 ? (samples[mid - 1] + samples[mid]) / 2 : samples[mid];
}

void benchmark(Index repeats, std::ostream& out) {
    const std::vector<Index> sizes{1000, 10000, 100000, 1000000, 10000000};
    const std::vector<Index> counts{1, 2, 4, 8};
    out << "n,threads,repeats,median_ms,min_ms,max_ms,speedup\n";
    out << std::fixed << std::setprecision(6);
    for (Index n : sizes) {
        const Data input = random_input(n, 2026);
        Data expected = input;
        std::sort(expected.begin(), expected.end());
        std::vector<std::vector<double>> samples(counts.size());
        // Rotate the order to reduce systematic warm-up and timing-order effects.
        for (Index r = 0; r < repeats; ++r) {
            for (Index j = 0; j < counts.size(); ++j) {
                const Index i = (r + j) % counts.size();
                Data trial = input;
                const auto start = std::chrono::steady_clock::now();
                parallel_merge_sort(trial, counts[i]);
                const auto stop = std::chrono::steady_clock::now();
                if (trial != expected) throw std::runtime_error("Incorrect benchmark result");
                samples[i].push_back(std::chrono::duration<double, std::milli>(stop - start).count());
            }
        }
        const double baseline = median(samples[0]);
        for (Index i = 0; i < counts.size(); ++i) {
            const double time = median(samples[i]);
            const auto [min, max] = std::minmax_element(samples[i].begin(), samples[i].end());
            out << n << ',' << counts[i] << ',' << repeats << ',' << time << ',' << *min
                << ',' << *max << ',' << baseline / time << '\n';
        }
        out.flush();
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
            Index repeats = 5;
            if (argc == 3) {
                const std::string text(argv[2]);
                Index parsed = 0;
                const auto value = std::stoull(text, &parsed);
                if (parsed != text.size() || value < 1 || value > 100) {
                    throw std::invalid_argument("repeats must be an integer from 1 to 100");
                }
                repeats = static_cast<Index>(value);
            }
            benchmark(repeats, std::cout);
            return 0;
        }
        std::cerr << "Usage: parallel_merge_sort --test | --benchmark [repeats]\n";
        return 2;
    } catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
}
