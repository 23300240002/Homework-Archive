import argparse
from collections import Counter
import csv
import json
import os
from pathlib import Path
import re
import statistics
import sys
from time import perf_counter

WORD = re.compile(r"[A-Za-z]+(?:['\u2019][A-Za-z]+)*")
VOCAB = tuple("""
apple autumn river field forest garden green cloud stone water wind winter
ocean shore valley mountain spring summer rain light night road house window
paper pen letter story book music song bell tree leaf flower seed
grass earth moon star sun sky bridge train boat wall room school
silver gold sand snow frost lake island meadow hill path wood sea
""".split())
MASK = (1 << 32) - 1


def parse_document(line):
    doc_id, sep, text = line.partition("\t")
    if not sep or not doc_id.strip():
        raise ValueError("Expected a nonempty document ID followed by a tab and text")
    return doc_id.strip(), text


def mapper(document):
    doc_id, text = document
    counts = Counter(
        match.group().lower().replace("\u2019", "'") for match in WORD.finditer(text)
    )
    for word, count in counts.items():
        yield word, (doc_id, count)


def reducer(record):
    word, matches = record
    postings = Counter()
    for doc_id, count in matches:
        postings[doc_id] += count
    return word, sorted(postings.items())


def encode(record):
    word, postings = record
    return json.dumps(
        {"word": word, "postings": postings},
        ensure_ascii=True, separators=(",", ":")
    )


def build_index(documents, partitions):
    return documents.flatMap(mapper).groupByKey(partitions).map(reducer)


def summarize_partition(records):
    terms = postings = tokens = output_bytes = 0
    for record in records:
        terms += 1
        postings += len(record[1])
        tokens += sum(count for _, count in record[1])
        output_bytes += len(encode(record)) + 1
    yield terms, postings, tokens, output_bytes


def make_document(number):
    state = number ^ 0x9E3779B9
    words = []
    for _ in range(12):
        state = (1664525 * state + 1013904223) & MASK
        words.append(VOCAB[(state >> 16) % len(VOCAB)])
    words += [words[0], words[1]]
    return f"d{number:07d}", " ".join(words) + "."


def context(master):
    from pyspark import SparkConf, SparkContext

    os.environ["PYSPARK_PYTHON"] = sys.executable
    conf = (
        SparkConf().setAppName("PJ3InvertedIndex").setMaster(master)
        .set("spark.ui.enabled", "false")
        .set("spark.ui.showConsoleProgress", "false")
    )
    if master.startswith(("local[", "local-cluster[")) or master == "local":
        conf.set("spark.driver.host", "127.0.0.1").set("spark.driver.bindAddress", "127.0.0.1")
    if master.startswith("local-cluster["):
        conf.set("spark.executor.memory", "512m").set("spark.executor.cores", "1")
    sc = SparkContext(conf=conf)
    sc.setLogLevel("ERROR")
    return sc


def logic_test():
    outputs = list(mapper(parse_document("d01\tApple, APPLE; CAN\u2019T can't 123.")))
    if dict(outputs) != {"apple": ("d01", 2), "can't": ("d01", 2)}:
        raise AssertionError(outputs)
    actual = reducer(("apple", [("d02", 1), ("d01", 1), ("d01", 2)]))
    if json.loads(encode(actual)) != {
        "word": "apple", "postings": [["d01", 3], ["d02", 1]]
    }:
        raise AssertionError(actual)
    if list(mapper(parse_document("empty\t"))) != []:
        raise AssertionError("Empty input must emit no postings")
    try:
        parse_document("missing separator")
    except ValueError:
        pass
    else:
        raise AssertionError("Malformed input must be rejected")
    if any(sum(c for _, (_, c) in mapper(make_document(i))) != 14 for i in range(100)):
        raise AssertionError("Synthetic corpus must have 14 tokens per document")
    print("PASS: parser, mapper, reducer, JSON and deterministic corpus")


def self_test(sc):
    docs = [
        "d03\tALPHA, beta; alpha 123 can't CAN\u2019T.",
        "d01\tbeta Gamma BETA",
        "d02\t123 ...",
        "d03\tGamma ALPHA",
        "d04\t",
    ]
    expected = {
        "alpha": [("d03", 3)],
        "beta": [("d01", 2), ("d03", 1)],
        "can't": [("d03", 2)],
        "gamma": [("d01", 1), ("d03", 1)],
    }
    for partitions in (1, 4):
        source = sc.parallelize(docs, partitions).map(parse_document)
        actual = dict(build_index(source, partitions).collect())
        if actual != expected:
            raise AssertionError(actual)
        if build_index(sc.emptyRDD(), partitions).collect() != []:
            raise AssertionError("Empty input should produce an empty index")
    if json.loads(encode(("beta", expected["beta"]))) != {
        "word": "beta", "postings": [["d01", 2], ["d03", 1]]
    }:
        raise AssertionError("Unexpected JSON format")
    print("PASS: frequencies, document IDs, normalization, duplicates, empty inputs and JSON")


def benchmark(sc, args):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        ["master", "workers", "documents", "partitions", "repeats", "median_s", "min_s", "max_s",
         "terms", "postings", "tokens", "jsonl_bytes"]
    )
    # Start workers outside the timed runs.
    sc.parallelize(list(range(args.partitions)), args.partitions).map(lambda x: x + 1).count()
    workers = ""
    if sc.master.startswith("local-cluster["):
        configured = int(sc.master.split("[", 1)[1].split(",", 1)[0])
        workers = sc._jsc.sc().getExecutorMemoryStatus().size() - 1  # exclude driver
        if workers != configured:
            raise RuntimeError(f"Expected {configured} registered executors, found {workers}")
    for size in args.sizes:
        timings = []
        expected = None
        for _ in range(args.repeats):
            start = perf_counter()
            source = sc.range(0, size, numSlices=args.partitions).map(make_document)
            partial = build_index(source, args.partitions).mapPartitions(summarize_partition)
            slices = partial.collect()
            totals = tuple(map(sum, zip(*slices)))
            timings.append(perf_counter() - start)
            if totals[2] != 14 * size or (expected is not None and totals != expected):
                raise AssertionError(totals)
            expected = totals
        writer.writerow([
            sc.master, workers, size, args.partitions, args.repeats,
            *(f"{x:.6f}" for x in (statistics.median(timings), min(timings), max(timings))),
            *expected
        ])
        sys.stdout.flush()


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return value


def main():
    parser = argparse.ArgumentParser(description="MapReduce inverted index using Spark RDDs")
    parser.add_argument("--master", default="local[2]")
    parser.add_argument("--partitions", type=positive, default=8)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("test-logic")
    actions.add_parser("test")
    index = actions.add_parser("index")
    index.add_argument("input", type=Path, help="UTF-8 TSV: document ID, tab, English text")
    index.add_argument("output", type=Path, help="New JSONL output file")
    bench = actions.add_parser("benchmark")
    bench.add_argument("--sizes", nargs="+", type=positive, default=[1000, 10000, 100000, 1000000])
    bench.add_argument("--repeats", type=positive, default=3)
    args = parser.parse_args()
    if args.action == "test-logic":
        logic_test()
        return
    if args.action == "index" and args.output.exists():
        parser.error("Output already exists; choose a new path")
    with context(args.master) as sc:
        if args.action == "test":
            self_test(sc)
        elif args.action == "benchmark":
            benchmark(sc, args)
        else:
            # Hadoop Path encodes URI characters itself; passing an already encoded URI
            # can treat its percent escapes as literal filename characters.
            path = args.input.resolve(strict=True).as_posix()
            uri = ("file:///" if os.name == "nt" and not path.startswith("//") else "file:") + path
            documents = sc.textFile(uri, args.partitions).map(parse_document)
            output = build_index(documents, args.partitions).sortByKey(
                numPartitions=args.partitions
            ).map(encode)
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                for line in output.toLocalIterator():
                    stream.write(line + "\n")


if __name__ == "__main__":
    main()
