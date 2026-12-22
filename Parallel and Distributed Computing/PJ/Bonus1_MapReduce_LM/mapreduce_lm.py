"""MapReduce N-gram Language Model (MLE, Laplace Smoothing & Stupid Backoff) on PySpark RDD.

Implements the multi-stage MapReduce language model pipeline:
  Step 0   [MR]: Parallel sentence tokenization and unigram word count.
  Step 0.5     : Frequency-ordered vocabulary ID assignment (frequent -> smaller ID) + <UNK>.
  Step 1   [MR]: Parallel 1-gram / 2-gram / 3-gram counting with in-mapper combining.
  Step 2   [MR]: Context-grouped conditional probability / Stupid Backoff score table construction.

Also includes:
  - Exact correctness verification against a single-node reference implementation.
  - Qualitative evaluation: MLE sparsity vs Laplace perplexity vs Stupid Backoff sentence scoring.
  - Key-encoding ablation: raw string n-gram keys vs compact integer-ID n-gram keys.
  - Scalability benchmark across 10K, 50K, 200K, 500K sentences on 1, 2, 4 Spark Workers.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
BOS = "<s>"
EOS = "</s>"
UNK = "<unk>"

# Structured domain templates so synthetic corpora exhibit realistic n-gram statistics
# (Zipfian vocabulary skew, strong bigram/trigram collocations, and unseen combinations).
SUBJECTS = (
    "the parallel system",
    "each worker node",
    "a distributed cluster",
    "the mapreduce framework",
    "every processor core",
    "the shared memory",
    "a modern gpu",
    "the network router",
    "the synchronization barrier",
    "the scheduler process",
)
VERBS = (
    "partitions",
    "computes",
    "merges",
    "aggregates",
    "synchronizes",
    "transfers",
    "caches",
    "balances",
    "evaluates",
    "optimizes",
)
OBJECTS = (
    "large matrix blocks",
    "sorted data chunks",
    "intermediate key pairs",
    "local prefix sums",
    "inverted index postings",
    "distributed language models",
    "high bandwidth messages",
    "shared cache lines",
    "concurrent thread tasks",
    "global reduction values",
)
TAIL_CLAUSES = (
    "with low latency",
    "across multiple nodes",
    "during each superstep",
    "before barrier completion",
    "inside fast local memory",
    "using point to point messages",
    "under heavy workload",
    "without lock contention",
    "for scalable throughput",
    "at fixed batch granularity",
)


_SUBJ_LUT = tuple(
    SUBJECTS[min(len(SUBJECTS) - 1, int(((k / 100.0) ** 1.6) * len(SUBJECTS)))]
    for k in range(100)
)
_VERB_LUT = tuple(
    VERBS[min(len(VERBS) - 1, int(((k / 100.0) ** 1.4) * len(VERBS)))]
    for k in range(100)
)
_OBJ_LUT = tuple(
    OBJECTS[min(len(OBJECTS) - 1, int(((k / 100.0) ** 1.5) * len(OBJECTS)))]
    for k in range(100)
)
_TAIL_LUT = tuple(
    TAIL_CLAUSES[min(len(TAIL_CLAUSES) - 1, int(((k / 100.0) ** 1.3) * len(TAIL_CLAUSES)))]
    for k in range(100)
)


def tokenize_sentence(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower().replace("\u2019", "'"))


def generate_sentence(idx: int) -> str:
    x = (idx * 1103515245 + 12345) & 0x7FFFFFFF
    return f"{_SUBJ_LUT[x % 100]} {_VERB_LUT[(x >> 7) % 100]} {_OBJ_LUT[(x >> 14) % 100]} {_TAIL_LUT[(x >> 21) % 100]}"


def make_sentences_partition(
    partition_index: int, total_sentences: int, num_partitions: int
) -> Iterator[str]:
    base = total_sentences // num_partitions
    rem = total_sentences % num_partitions
    start = partition_index * base + min(partition_index, rem)
    end = start + base + (1 if partition_index < rem else 0)
    for idx in range(start, end):
        yield generate_sentence(idx)


def map_word_counts_partition(lines: Iterable[str]) -> Iterator[tuple[str, int]]:
    local: Counter[str] = Counter()
    for line in lines:
        toks = tokenize_sentence(line)
        if not toks:
            continue
        local[BOS] += 1
        local[EOS] += 1
        local.update(toks)
    return iter(local.items())


def build_vocab_ids(
    word_counts: list[tuple[str, int]], min_freq: int = 1
) -> tuple[dict[str, int], dict[int, str], int]:
    """Step 0.5: assign smaller integer IDs to more frequent words."""
    kept = [(w, c) for w, c in word_counts if c >= min_freq or w in (BOS, EOS)]
    kept.sort(key=lambda wc: (-wc[1], wc[0]))
    word_to_id: dict[str, int] = {UNK: 0}
    for idx, (word, _) in enumerate(kept, start=1):
        word_to_id[word] = idx
    id_to_word = {i: w for w, i in word_to_id.items()}
    total_tokens = sum(c for _, c in word_counts)
    return word_to_id, id_to_word, total_tokens


def map_ngrams_partition(
    lines: Iterable[str],
    word_to_id: dict[str, int] | None,
    max_order: int = 3,
) -> Iterator[tuple[tuple, int]]:
    """Step 1 Mapper with in-mapper combining: emit 1..max_order n-gram counts."""
    local: Counter[tuple] = Counter()
    unk_id = 0
    for line in lines:
        toks = tokenize_sentence(line)
        if not toks:
            continue
        seq_str = [BOS] + toks + [EOS]
        if word_to_id is not None:
            seq: list = [word_to_id.get(w, unk_id) for w in seq_str]
        else:
            seq = seq_str
        L = len(seq)
        for n in range(1, max_order + 1):
            for i in range(L - n + 1):
                local[tuple(seq[i : i + n])] += 1
    return iter(local.items())


def build_stupid_backoff_tables(
    ngram_counts: dict[tuple, int],
    total_unigrams: int,
) -> tuple[dict[tuple, int], int]:
    return ngram_counts, total_unigrams


def score_word_mle(
    history: tuple, word, counts: dict[tuple, int], total_tokens: int
) -> float:
    if not history:
        return counts.get((word,), 0) / total_tokens if total_tokens > 0 else 0.0
    denom = counts.get(history, 0)
    if denom == 0:
        return 0.0
    return counts.get(history + (word,), 0) / denom


def score_word_laplace(
    history: tuple, word, counts: dict[tuple, int], vocab_size: int, total_tokens: int
) -> float:
    if not history:
        return (counts.get((word,), 0) + 1.0) / (total_tokens + vocab_size)
    denom = counts.get(history, 0)
    num = counts.get(history + (word,), 0)
    return (num + 1.0) / (denom + vocab_size)


def score_word_stupid_backoff(
    history: tuple,
    word,
    counts: dict[tuple, int],
    total_tokens: int,
    alpha: float = 0.4,
) -> tuple[float, int]:
    """Return (SB_score, matched_order) using Brants et al. (2007) Stupid Backoff."""
    h = history
    factor = 1.0
    while h:
        num = counts.get(h + (word,), 0)
        if num > 0:
            denom = counts.get(h, 0)
            return factor * (num / denom), len(h) + 1
        factor *= alpha
        h = h[1:]
    c1 = counts.get((word,), 0)
    if c1 > 0:
        return factor * (c1 / total_tokens), 1
    # Unseen unigram fallback
    return factor * (1.0 / (total_tokens + 1.0)), 0


def evaluate_sentence(
    sentence: str,
    word_to_id: dict[str, int],
    counts: dict[tuple, int],
    total_tokens: int,
    max_order: int = 3,
    alpha: float = 0.4,
) -> dict[str, float]:
    toks = [BOS] + tokenize_sentence(sentence) + [EOS]
    ids = [word_to_id.get(w, 0) for w in toks]
    vocab_size = len(word_to_id)

    log_mle = 0.0
    mle_zero = False
    log_lap = 0.0
    log_sb = 0.0
    trigram_hits = 0
    steps = 0

    for i in range(1, len(ids)):
        start = max(0, i - (max_order - 1))
        hist = tuple(ids[start:i])
        w = ids[i]
        p_mle = score_word_mle(hist, w, counts, total_tokens)
        if p_mle <= 0.0:
            mle_zero = True
        else:
            log_mle += math.log(p_mle)
        p_lap = score_word_laplace(hist, w, counts, vocab_size, total_tokens)
        log_lap += math.log(p_lap)
        s_sb, order = score_word_stupid_backoff(hist, w, counts, total_tokens, alpha)
        log_sb += math.log(s_sb)
        if order == max_order:
            trigram_hits += 1
        steps += 1

    return {
        "steps": steps,
        "mle_ppl": float("inf") if mle_zero else math.exp(-log_mle / steps),
        "laplace_ppl": math.exp(-log_lap / steps),
        "sb_avg_log_score": log_sb / steps,
        "trigram_hit_rate": trigram_hits / steps if steps else 0.0,
    }


@contextmanager
def spark_context(master: str):
    import tempfile

    os.environ["PYSPARK_PYTHON"] = sys.executable
    os.environ["PYSPARK_DRIVER_PYTHON"] = sys.executable
    spark_tmp = Path(tempfile.gettempdir()) / "pdc_bonus1_spark"
    spark_tmp.mkdir(parents=True, exist_ok=True)
    os.environ["SPARK_WORKER_DIR"] = str(spark_tmp / "work")
    os.environ["SPARK_LOCAL_DIRS"] = str(spark_tmp / "local")
    from pyspark import SparkConf, SparkContext

    conf = (
        SparkConf()
        .setMaster(master)
        .setAppName("PJ-Bonus1-MapReduce-Ngram-LM")
        .set("spark.ui.enabled", "false")
        .set("spark.ui.showConsoleProgress", "false")
        .set("spark.python.worker.reuse", "true")
        .set("spark.local.dir", str(spark_tmp / "local"))
    )
    if master.startswith("local-cluster"):
        conf = conf.set("spark.executor.memory", "512m")
    sc = SparkContext(conf=conf)
    sc.setLogLevel("ERROR")
    try:
        yield sc
    finally:
        sc.stop()


def train_lm_mapreduce(
    sc,
    sentences_rdd,
    num_partitions: int,
    max_order: int = 3,
    min_freq: int = 1,
    use_id_compression: bool = True,
):
    """Execute full MapReduce LM training (Step 0 -> Step 0.5 -> Step 1 -> Step 2)."""
    # Step 0 [MR]: Word count
    word_counts = (
        sentences_rdd.mapPartitions(map_word_counts_partition)
        .reduceByKey(lambda a, b: a + b, numPartitions=num_partitions)
        .collect()
    )
    # Step 0.5: Frequency-ordered vocabulary ID table
    word_to_id, id_to_word, total_tokens = build_vocab_ids(word_counts, min_freq=min_freq)

    vocab_map = word_to_id if use_id_compression else None

    # Step 1 [MR]: N-gram counts
    ngram_counts_rdd = (
        sentences_rdd.mapPartitions(
            lambda part, vm=vocab_map, mo=max_order: map_ngrams_partition(part, vm, mo)
        ).reduceByKey(lambda a, b: a + b, numPartitions=num_partitions)
    )

    # Step 2 [MR]: Context-grouped conditional probability / Stupid Backoff relative frequency
    # For order >= 2, group by prefix (n-1)-gram and sum prefix total to compute P_MLE(w | h).
    # For order == 1, divide by total_tokens.
    def to_prefix_entry(kv: tuple[tuple, int]) -> tuple[tuple, tuple]:
        ngram, cnt = kv
        if len(ngram) == 1:
            return ((), (ngram[0], cnt))
        return (ngram[:-1], (ngram[-1], cnt))

    def compute_prefix_probs(kv: tuple[tuple, Iterable[tuple]]) -> Iterator[tuple[tuple, float, int]]:
        prefix, entries = kv
        entry_list = list(entries)
        denom = sum(c for _, c in entry_list)
        for tok, c in entry_list:
            yield (prefix + (tok,), c / denom, c)

    model_rdd = (
        ngram_counts_rdd.map(to_prefix_entry)
        .groupByKey(numPartitions=num_partitions)
        .flatMap(compute_prefix_probs)
    )

    return word_to_id, id_to_word, total_tokens, ngram_counts_rdd, model_rdd


def reference_ngram_counts(
    sentences: list[str], max_order: int = 3, min_freq: int = 1
) -> tuple[dict[str, int], int, dict[tuple[int, ...], int]]:
    wc: Counter[str] = Counter()
    for s in sentences:
        toks = tokenize_sentence(s)
        if not toks:
            continue
        wc[BOS] += 1
        wc[EOS] += 1
        wc.update(toks)
    word_to_id, _, total_tokens = build_vocab_ids(list(wc.items()), min_freq=min_freq)
    ng: Counter[tuple[int, ...]] = Counter()
    for s in sentences:
        toks = tokenize_sentence(s)
        if not toks:
            continue
        ids = [word_to_id.get(w, 0) for w in [BOS] + toks + [EOS]]
        for n in range(1, max_order + 1):
            for i in range(len(ids) - n + 1):
                ng[tuple(ids[i : i + n])] += 1
    return word_to_id, total_tokens, dict(ng)


def run_test(sc) -> None:
    corpus = [
        "I am Sam.",
        "Sam I am!",
        "I do not like green eggs and ham.",
        "Parallel systems compute fast; parallel systems scale well.",
        "",
    ]
    ref_vocab, ref_total, ref_counts = reference_ngram_counts(corpus, max_order=3, min_freq=1)
    rdd = sc.parallelize(corpus, 4)
    mr_vocab, _, mr_total, mr_counts_rdd, mr_model_rdd = train_lm_mapreduce(
        sc, rdd, num_partitions=4, max_order=3, min_freq=1, use_id_compression=True
    )
    mr_counts = dict(mr_counts_rdd.collect())
    mr_model = {ng: (prob, cnt) for ng, prob, cnt in mr_model_rdd.collect()}

    assert mr_vocab == ref_vocab, "Vocabulary ID assignment mismatch"
    assert mr_total == ref_total, "Total token count mismatch"
    assert mr_counts == ref_counts, "MapReduce n-gram counts mismatch"
    assert len(mr_model) == len(ref_counts), "Model table size mismatch"

    # Verify conditional probability normalization for every observed prefix
    prefix_sums: defaultdict[tuple, float] = defaultdict(float)
    for ng, (prob, cnt) in mr_model.items():
        prefix = ng[:-1] if len(ng) > 1 else ()
        prefix_sums[prefix] += prob
        assert cnt == ref_counts[ng]
    for prefix, s in prefix_sums.items():
        assert abs(s - 1.0) < 1e-9, f"Probabilities for prefix {prefix} sum to {s}"

    # Verify Stupid Backoff fallback on unseen trigram
    ev = evaluate_sentence("I like ham", mr_vocab, mr_counts, mr_total, max_order=3, alpha=0.4)
    assert math.isinf(ev["mle_ppl"]), "Unseen trigram should yield infinite MLE perplexity"
    assert math.isfinite(ev["laplace_ppl"]) and ev["laplace_ppl"] > 1.0
    assert math.isfinite(ev["sb_avg_log_score"])

    print("PASS: MapReduce LM verified against reference (vocab, n-gram counts, prob sums, backoff)")


def run_demo(sc, out_dir: Path) -> None:
    """Train on 50,000 sentences, evaluate quality, and run ID-compression ablation."""
    n_sents = 50000
    parts = 8
    rdd = sc.parallelize(range(parts), parts).flatMap(
        lambda p: make_sentences_partition(p, n_sents, parts)
    )

    # 1. With ID compression
    t0 = time.perf_counter()
    w2i, _, total_tokens, ng_rdd_id, model_rdd_id = train_lm_mapreduce(
        sc, rdd, num_partitions=parts, max_order=3, min_freq=1, use_id_compression=True
    )
    counts_id = dict(ng_rdd_id.collect())
    id_serialized_bytes = int(
        model_rdd_id.map(lambda r: len(f"{r[0]}:{r[1]:.6f}\n".encode("utf-8"))).sum()
    )
    t_id = time.perf_counter() - t0

    # 2. Without ID compression (raw string keys ablation)
    t1 = time.perf_counter()
    _, _, _, ng_rdd_str, model_rdd_str = train_lm_mapreduce(
        sc, rdd, num_partitions=parts, max_order=3, min_freq=1, use_id_compression=False
    )
    str_serialized_bytes = int(
        model_rdd_str.map(lambda r: len(f"{r[0]}:{r[1]:.6f}\n".encode("utf-8"))).sum()
    )
    t_str = time.perf_counter() - t1

    n1 = sum(1 for k in counts_id if len(k) == 1)
    n2 = sum(1 for k in counts_id if len(k) == 2)
    n3 = sum(1 for k in counts_id if len(k) == 3)

    # Qualitative sentence scoring comparison
    test_sentences = [
        ("in_domain_fluent_1", "the parallel system partitions large matrix blocks with low latency"),
        ("in_domain_fluent_2", "each worker node aggregates inverted index postings across multiple nodes"),
        ("unseen_combination", "the scheduler process optimizes distributed language models without lock contention"),
        ("shuffled_ungrammatical", "latency low with blocks matrix large partitions system parallel the"),
        ("out_of_domain_oov", "quantum elephants dance silently over purple mountains"),
    ]
    eval_rows = []
    for label, sent in test_sentences:
        ev = evaluate_sentence(sent, w2i, counts_id, total_tokens, max_order=3, alpha=0.4)
        eval_rows.append(
            {
                "label": label,
                "sentence": sent,
                "mle_ppl": "inf" if math.isinf(ev["mle_ppl"]) else f"{ev['mle_ppl']:.2f}",
                "laplace_ppl": f"{ev['laplace_ppl']:.2f}",
                "sb_avg_log_score": f"{ev['sb_avg_log_score']:.4f}",
                "trigram_hit_rate": f"{ev['trigram_hit_rate']:.2%}",
            }
        )

    eval_path = out_dir / "lm_eval.csv"
    with eval_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(eval_rows[0].keys()))
        w.writeheader()
        w.writerows(eval_rows)

    print(
        f"DEMO SUMMARY (50K sentences, {total_tokens} tokens, vocab={len(w2i)}, "
        f"1g={n1}, 2g={n2}, 3g={n3})"
    )
    print(
        f"ABLATION: ID-compressed model={id_serialized_bytes} B ({t_id:.3f}s) vs "
        f"Raw-string model={str_serialized_bytes} B ({t_str:.3f}s), "
        f"size reduction={(1.0 - id_serialized_bytes / str_serialized_bytes) * 100:.1f}%"
    )
    for r in eval_rows:
        print(
            f"  {r['label']:22s} | MLE_PPL={r['mle_ppl']:>8s} | Lap_PPL={r['laplace_ppl']:>7s} "
            f"| SB_logS={r['sb_avg_log_score']:>8s} | 3g_hit={r['trigram_hit_rate']:>7s}"
        )


def wait_for_executors(sc, expected_workers: int, timeout_s: float = 30.0) -> int:
    deadline = time.perf_counter() + timeout_s
    while True:
        # Exclude driver from active executor count
        status = sc._jsc.sc().getExecutorMemoryStatus()
        count = max(1, int(status.size()) - 1) if expected_workers > 0 else 1
        if count >= expected_workers or time.perf_counter() >= deadline:
            return count
        time.sleep(0.25)


def run_benchmark(sc, master: str, sizes: list[int], partitions: int, repeats: int) -> None:
    m_cluster = re.match(r"local-cluster\[(\d+),", master)
    m_local = re.match(r"local\[(\d+)\]", master)
    expected_workers = int(m_cluster.group(1)) if m_cluster else (int(m_local.group(1)) if m_local else 1)
    if m_cluster:
        actual = wait_for_executors(sc, expected_workers)
        if actual < expected_workers:
            raise RuntimeError(f"Expected {expected_workers} executors, got {actual}")

    # Warmup Spark executors
    warm_rdd = sc.parallelize(range(partitions), partitions).flatMap(
        lambda p: make_sentences_partition(p, 500, parts=partitions)
        if False
        else make_sentences_partition(p, 500, partitions)
    )
    _, _, _, _, warm_model = train_lm_mapreduce(sc, warm_rdd, num_partitions=partitions)
    _ = warm_model.count()

    print("master,workers,sentences,partitions,repeats,median_s,min_s,max_s,tokens,unique_ngrams,model_bytes")
    for n_sents in sizes:
        times = []
        ref_sig = None
        for _ in range(repeats):
            t0 = time.perf_counter()
            rdd = sc.parallelize(range(partitions), partitions).flatMap(
                lambda p, ns=n_sents, np=partitions: make_sentences_partition(p, ns, np)
            )
            _, _, total_tokens, _, model_rdd = train_lm_mapreduce(
                sc, rdd, num_partitions=partitions, max_order=3, min_freq=1, use_id_compression=True
            )
            stats = model_rdd.map(
                lambda r: (1, len(f"{r[0]}:{r[1]:.6f}\n".encode("utf-8")))
            ).reduce(lambda a, b: (a[0] + b[0], a[1] + b[1]))
            elapsed = time.perf_counter() - t0
            sig = (total_tokens, int(stats[0]), int(stats[1]))
            if ref_sig is None:
                ref_sig = sig
            elif sig != ref_sig:
                raise RuntimeError(f"Inconsistent MR stats across repeats: {sig} vs {ref_sig}")
            times.append(elapsed)

        med = statistics.median(times)
        print(
            f'"{master}",{expected_workers},{n_sents},{partitions},{repeats},'
            f"{med:.6f},{min(times):.6f},{max(times):.6f},{ref_sig[0]},{ref_sig[1]},{ref_sig[2]}"
        )
        sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="MapReduce N-gram Language Model on PySpark RDD")
    parser.add_argument("--master", default="local[4]")
    parser.add_argument("--partitions", type=int, default=8)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("test")
    sub.add_parser("demo")
    bp = sub.add_parser("benchmark")
    bp.add_argument("--sizes", type=int, nargs="+", default=[10000, 50000, 200000, 500000])
    bp.add_argument("--repeats", type=int, default=3)

    args = parser.parse_args()
    out_dir = Path(__file__).resolve().parent
    with spark_context(args.master) as sc:
        if args.cmd == "test":
            run_test(sc)
        elif args.cmd == "demo":
            run_demo(sc, out_dir)
        elif args.cmd == "benchmark":
            run_benchmark(sc, args.master, args.sizes, args.partitions, args.repeats)


if __name__ == "__main__":
    main()
