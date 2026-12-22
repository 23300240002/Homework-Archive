#include <omp.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <functional>
#include <iomanip>
#include <iostream>
#include <limits>
#include <memory>
#include <mutex>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {
using Index = std::size_t;
using Data = std::vector<int>;

constexpr Index kInsertionThreshold = 32;
constexpr Index kSerialCutoff = 16384;

Index boundary(Index length, Index parts, Index idx) {
    return (length / parts) * idx + std::min(idx, length % parts);
}

void insertion_sort(Data& a, Index lo, Index hi) {
    for (Index i = lo + 1; i < hi; ++i) {
        const int key = a[i];
        Index j = i;
        while (j > lo && a[j - 1] > key) {
            a[j] = a[j - 1];
            --j;
        }
        a[j] = key;
    }
}

void merge_ranges(const Data& src, Data& dst, Index a, Index a_end,
                  Index b, Index b_end, Index out) {
    while (a < a_end && b < b_end) {
        dst[out++] = src[a] <= src[b] ? src[a++] : src[b++];
    }
    while (a < a_end) dst[out++] = src[a++];
    while (b < b_end) dst[out++] = src[b++];
}

void local_sort_naive(Data& values, Data& scratch, Index lo, Index hi) {
    if (hi - lo < 2) return;
    const Index mid = lo + (hi - lo) / 2;
    local_sort_naive(values, scratch, lo, mid);
    local_sort_naive(values, scratch, mid, hi);
    merge_ranges(values, scratch, lo, mid, mid, hi, lo);
    for (Index i = lo; i < hi; ++i) values[i] = scratch[i];
}

// Ping-pong merge sort with insertion sort base case: avoids copying back after every merge.
void local_sort_pingpong(Data& src, Data& dst, Index lo, Index hi, bool result_in_dst) {
    if (hi - lo <= kInsertionThreshold) {
        if (result_in_dst) {
            for (Index i = lo; i < hi; ++i) dst[i] = src[i];
            insertion_sort(dst, lo, hi);
        } else {
            insertion_sort(src, lo, hi);
        }
        return;
    }
    const Index mid = lo + (hi - lo) / 2;
    local_sort_pingpong(src, dst, lo, mid, !result_in_dst);
    local_sort_pingpong(src, dst, mid, hi, !result_in_dst);
    if (result_in_dst) {
        merge_ranges(src, dst, lo, mid, mid, hi, lo);
    } else {
        merge_ranges(dst, src, lo, mid, mid, hi, lo);
    }
}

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

// 1. Baseline: PJ1 per-stage std::thread spawn + naive local merge sort
template <typename Function>
void run_jobs_spawn(Index jobs, Index thread_limit, const Function& job) {
    const Index workers = std::min(jobs, thread_limit);
    if (workers == 0) return;
    const auto work = [&](Index id) {
        for (Index k = id; k < jobs; k += workers) job(k);
    };
    std::vector<std::thread> threads;
    threads.reserve(workers - 1);
    for (Index id = 1; id < workers; ++id) threads.emplace_back(work, id);
    work(0);
    for (auto& t : threads) t.join();
}

void sort_baseline(Data& values, Index thread_count) {
    const Index n = values.size();
    if (n < 2) return;
    const Index blocks = std::min(n, thread_count);
    Data scratch(n);
    run_jobs_spawn(blocks, blocks, [&](Index block) {
        local_sort_naive(values, scratch, boundary(n, blocks, block),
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
        run_jobs_spawn(jobs.size(), blocks, [&](Index idx) {
            const auto [lo, mid, hi, begin, end] = jobs[idx];
            const Index ai = left_count(*src, lo, mid, hi, begin);
            const Index aj = left_count(*src, lo, mid, hi, end);
            merge_ranges(*src, *dst, lo + ai, lo + aj,
                         mid + begin - ai, mid + end - aj, lo + begin);
        });
        std::swap(src, dst);
    }
    if (src != &values) values.swap(scratch);
}

// 2. Persistent Thread Pool + Hybrid Insertion/Ping-Pong + Serial Cutoff
class ThreadPool {
public:
    explicit ThreadPool(Index total_threads)
        : total_(std::max<Index>(1, total_threads)) {
        workers_.reserve(total_ - 1);
        for (Index id = 1; id < total_; ++id) {
            workers_.emplace_back([this, id]() { worker_loop(id); });
        }
    }

    ~ThreadPool() {
        {
            std::lock_guard<std::mutex> lk(mu_);
            stop_ = true;
            ++generation_;
        }
        cv_start_.notify_all();
        for (auto& t : workers_) t.join();
    }

    Index size() const { return total_; }

    void parallel_for(Index jobs, const std::function<void(Index)>& fn) {
        if (jobs == 0) return;
        const Index active = std::min(jobs, total_);
        if (active == 1) {
            for (Index k = 0; k < jobs; ++k) fn(k);
            return;
        }
        {
            std::lock_guard<std::mutex> lk(mu_);
            current_fn_ = &fn;
            current_jobs_ = jobs;
            active_workers_ = active;
            remaining_ = active - 1;
            ++generation_;
        }
        cv_start_.notify_all();
        for (Index k = 0; k < jobs; k += active) fn(k);
        std::unique_lock<std::mutex> lk(mu_);
        cv_done_.wait(lk, [&]() { return remaining_ == 0; });
    }

private:
    void worker_loop(Index id) {
        std::uint64_t seen = 0;
        for (;;) {
            const std::function<void(Index)>* fn = nullptr;
            Index jobs = 0;
            Index active = 0;
            {
                std::unique_lock<std::mutex> lk(mu_);
                cv_start_.wait(lk, [&]() { return generation_ != seen; });
                seen = generation_;
                if (stop_) return;
                fn = current_fn_;
                jobs = current_jobs_;
                active = active_workers_;
            }
            if (id < active) {
                for (Index k = id; k < jobs; k += active) (*fn)(k);
                std::lock_guard<std::mutex> lk(mu_);
                if (--remaining_ == 0) cv_done_.notify_one();
            }
        }
    }

    Index total_;
    std::vector<std::thread> workers_;
    std::mutex mu_;
    std::condition_variable cv_start_;
    std::condition_variable cv_done_;
    bool stop_ = false;
    std::uint64_t generation_ = 0;
    const std::function<void(Index)>* current_fn_ = nullptr;
    Index current_jobs_ = 0;
    Index active_workers_ = 0;
    Index remaining_ = 0;
};

void sort_pool_hybrid(Data& values, Data& scratch, ThreadPool& pool) {
    const Index n = values.size();
    if (n < 2) return;
    if (scratch.size() < n) scratch.resize(n);
    const Index threads = pool.size();
    if (threads <= 1 || n <= kSerialCutoff) {
        local_sort_pingpong(values, scratch, 0, n, false);
        return;
    }
    const Index blocks = std::min(n, threads);
    pool.parallel_for(blocks, [&](Index block) {
        local_sort_pingpong(values, scratch, boundary(n, blocks, block),
                            boundary(n, blocks, block + 1), false);
    });
    Data* src = &values;
    Data* dst = &scratch;
    std::vector<MergeJob> jobs;
    jobs.reserve(blocks);
    for (Index width = 1; width < blocks; width *= 2) {
        const Index groups = 1 + (blocks - 1) / (2 * width);
        jobs.clear();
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
        pool.parallel_for(jobs.size(), [&](Index idx) {
            const auto [lo, mid, hi, begin, end] = jobs[idx];
            const Index ai = left_count(*src, lo, mid, hi, begin);
            const Index aj = left_count(*src, lo, mid, hi, end);
            merge_ranges(*src, *dst, lo + ai, lo + aj,
                         mid + begin - ai, mid + end - aj, lo + begin);
        });
        std::swap(src, dst);
    }
    if (src != &values) values.swap(scratch);
}

// 3. OpenMP parallel-for with single team & explicit barrier per merge round
void sort_openmp_for(Data& values, Data& scratch, Index thread_count) {
    const Index n = values.size();
    if (n < 2) return;
    if (scratch.size() < n) scratch.resize(n);
    if (thread_count <= 1 || n <= kSerialCutoff) {
        local_sort_pingpong(values, scratch, 0, n, false);
        return;
    }
    const Index blocks = std::min(n, thread_count);
    Data* src = &values;
    Data* dst = &scratch;
    std::vector<MergeJob> jobs;
    jobs.reserve(blocks);

    #pragma omp parallel num_threads(static_cast<int>(blocks))
    {
        #pragma omp for schedule(static)
        for (std::int64_t block = 0; block < static_cast<std::int64_t>(blocks); ++block) {
            const Index b = static_cast<Index>(block);
            local_sort_pingpong(values, scratch, boundary(n, blocks, b),
                                boundary(n, blocks, b + 1), false);
        }

        for (Index width = 1; width < blocks; width *= 2) {
            #pragma omp single
            {
                const Index groups = 1 + (blocks - 1) / (2 * width);
                jobs.clear();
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
            }
            #pragma omp for schedule(static)
            for (std::int64_t idx = 0; idx < static_cast<std::int64_t>(jobs.size()); ++idx) {
                const auto [lo, mid, hi, begin, end] = jobs[static_cast<Index>(idx)];
                const Index ai = left_count(*src, lo, mid, hi, begin);
                const Index aj = left_count(*src, lo, mid, hi, end);
                merge_ranges(*src, *dst, lo + ai, lo + aj,
                             mid + begin - ai, mid + end - aj, lo + begin);
            }
            #pragma omp single
            {
                std::swap(src, dst);
            }
        }
    }
    if (src != &values) values.swap(scratch);
}

// 4. OpenMP recursive divide-and-conquer tasks with parallel binary-search merge
void omp_parallel_merge_task(const Data& src, Data& dst,
                             Index a, Index a_end, Index b, Index b_end,
                             Index out, Index cutoff) {
    const Index len_a = a_end - a;
    const Index len_b = b_end - b;
    if (len_a + len_b <= cutoff || len_a == 0 || len_b == 0) {
        merge_ranges(src, dst, a, a_end, b, b_end, out);
        return;
    }
    if (len_a < len_b) {
        omp_parallel_merge_task(src, dst, b, b_end, a, a_end, out, cutoff);
        return;
    }
    const Index mid_a = a + len_a / 2;
    const int pivot = src[mid_a];
    // Lower bound in [b, b_end)
    Index lo = b, hi = b_end;
    while (lo < hi) {
        const Index m = lo + (hi - lo) / 2;
        if (src[m] < pivot) lo = m + 1;
        else hi = m;
    }
    const Index mid_b = lo;
    const Index mid_out = out + (mid_a - a) + (mid_b - b);
    dst[mid_out] = pivot;
    #pragma omp task shared(src, dst)
    omp_parallel_merge_task(src, dst, a, mid_a, b, mid_b, out, cutoff);
    omp_parallel_merge_task(src, dst, mid_a + 1, a_end, mid_b, b_end, mid_out + 1, cutoff);
    #pragma omp taskwait
}

void omp_task_sort_rec(Data& src, Data& dst, Index lo, Index hi,
                       bool result_in_dst, Index cutoff) {
    if (hi - lo <= cutoff) {
        local_sort_pingpong(src, dst, lo, hi, result_in_dst);
        return;
    }
    const Index mid = lo + (hi - lo) / 2;
    #pragma omp task shared(src, dst)
    omp_task_sort_rec(src, dst, lo, mid, !result_in_dst, cutoff);
    omp_task_sort_rec(src, dst, mid, hi, !result_in_dst, cutoff);
    #pragma omp taskwait
    if (result_in_dst) {
        omp_parallel_merge_task(src, dst, lo, mid, mid, hi, lo, cutoff);
    } else {
        omp_parallel_merge_task(dst, src, lo, mid, mid, hi, lo, cutoff);
    }
}

void sort_openmp_task(Data& values, Data& scratch, Index thread_count) {
    const Index n = values.size();
    if (n < 2) return;
    if (scratch.size() < n) scratch.resize(n);
    if (thread_count <= 1 || n <= kSerialCutoff) {
        local_sort_pingpong(values, scratch, 0, n, false);
        return;
    }
    const Index cutoff = std::max<Index>(kSerialCutoff, n / (thread_count * 4));
    #pragma omp parallel num_threads(static_cast<int>(thread_count))
    {
        #pragma omp single nowait
        {
            omp_task_sort_rec(values, scratch, 0, n, false, cutoff);
        }
    }
}

Data random_input(Index n, std::uint32_t seed) {
    std::mt19937 rng(seed);
    Data input(n);
    for (int& x : input) x = static_cast<int>(rng() % 2000001u) - 1000000;
    return input;
}

void self_test() {
    const std::vector<Index> counts{1, 2, 4, 8};
    Index cases = 0;
    const auto check = [&](const Data& input) {
        Data expected = input;
        std::sort(expected.begin(), expected.end());
        for (Index t : counts) {
            ThreadPool pool(t);
            Data scratch(input.size());

            Data t1 = input;
            sort_baseline(t1, t);
            if (t1 != expected) throw std::runtime_error("baseline failed");

            Data t2 = input;
            sort_pool_hybrid(t2, scratch, pool);
            if (t2 != expected) throw std::runtime_error("pool_hybrid failed");

            Data t3 = input;
            sort_openmp_for(t3, scratch, t);
            if (t3 != expected) throw std::runtime_error("openmp_for failed");

            Data t4 = input;
            sort_openmp_task(t4, scratch, t);
            if (t4 != expected) throw std::runtime_error("openmp_task failed");

            cases += 4;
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
    for (Index n = 2; n <= 40; ++n) {
        Data input(n);
        for (int& x : input) x = static_cast<int>(rng() % 9u) - 4;
        check(input);
    }
    check(random_input(50003, 29));
    check(random_input(120007, 99));
    std::cout << "PASS: " << cases << " comparisons across all 4 variants\n";
}

double median(std::vector<double> samples) {
    std::sort(samples.begin(), samples.end());
    const Index mid = samples.size() / 2;
    return samples.size() % 2 == 0 ? (samples[mid - 1] + samples[mid]) / 2 : samples[mid];
}

void benchmark(Index repeats, std::ostream& out) {
    const std::vector<Index> sizes{1000, 10000, 100000, 1000000, 10000000};
    const std::vector<Index> counts{1, 2, 4, 8};
    const std::vector<std::string> variants{"baseline_thread", "pool_hybrid", "openmp_for", "openmp_task"};

    out << "variant,n,threads,repeats,median_ms,min_ms,max_ms,speedup_vs_own_1t,speedup_vs_baseline_1t\n";
    out << std::fixed << std::setprecision(6);

    for (Index n : sizes) {
        const Data input = random_input(n, 2026);
        Data expected = input;
        std::sort(expected.begin(), expected.end());

        // Pre-allocate reusable pools and scratch buffers for persistent-pool/OpenMP variants
        std::vector<std::unique_ptr<ThreadPool>> pools;
        for (Index t : counts) pools.push_back(std::make_unique<ThreadPool>(t));
        Data scratch(n);

        // Warm-up OpenMP & pools once per size
        {
            Data w = input;
            sort_openmp_for(w, scratch, 4);
            w = input;
            sort_pool_hybrid(w, scratch, *pools[2]);
        }

        // samples[variant_idx][thread_idx]
        std::vector<std::vector<std::vector<double>>> samples(
            variants.size(), std::vector<std::vector<double>>(counts.size()));

        for (Index r = 0; r < repeats; ++r) {
            for (Index v = 0; v < variants.size(); ++v) {
                for (Index j = 0; j < counts.size(); ++j) {
                    const Index ti = (r + j) % counts.size();
                    const Index t = counts[ti];
                    Data trial = input;
                    const auto start = std::chrono::steady_clock::now();
                    if (v == 0) {
                        sort_baseline(trial, t);
                    } else if (v == 1) {
                        sort_pool_hybrid(trial, scratch, *pools[ti]);
                    } else if (v == 2) {
                        sort_openmp_for(trial, scratch, t);
                    } else {
                        sort_openmp_task(trial, scratch, t);
                    }
                    const auto stop = std::chrono::steady_clock::now();
                    if (trial != expected) {
                        throw std::runtime_error("Incorrect result in variant " + variants[v]);
                    }
                    samples[v][ti].push_back(
                        std::chrono::duration<double, std::milli>(stop - start).count());
                }
            }
        }

        const double baseline_1t = median(samples[0][0]);
        for (Index v = 0; v < variants.size(); ++v) {
            const double own_1t = median(samples[v][0]);
            for (Index ti = 0; ti < counts.size(); ++ti) {
                const double med = median(samples[v][ti]);
                const auto [mn, mx] = std::minmax_element(samples[v][ti].begin(), samples[v][ti].end());
                out << variants[v] << ',' << n << ',' << counts[ti] << ',' << repeats << ','
                    << med << ',' << *mn << ',' << *mx << ','
                    << (own_1t / med) << ',' << (baseline_1t / med) << '\n';
            }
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
            if (argc == 3) repeats = std::stoull(argv[2]);
            benchmark(repeats, std::cout);
            return 0;
        }
        std::cerr << "Usage: parallel_merge_sort_opt --test | --benchmark [repeats]\n";
        return 2;
    } catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
}
