"""CPU/GPU heterogeneous matrix multiplication benchmark using PyTorch CUDA streams.

Measures:
  1. Multi-threaded CPU BLAS GEMM (8 threads)
  2. Pure GPU CUDA compute time (excluding PCIe H2D/D2H transfers)
  3. End-to-end GPU GEMM (H2D transfer + CUDA compute + D2H transfer)
  4. CPU + GPU heterogeneous row-block parallel GEMM using asynchronous CUDA streams
     and pinned host memory, sweeping GPU workload ratio alpha.
"""

from __future__ import annotations

import csv
import statistics
import sys
import time
from pathlib import Path

import torch


def bench_cpu(a: torch.Tensor, b: torch.Tensor, repeats: int) -> tuple[float, torch.Tensor]:
    out = torch.matmul(a, b)
    times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        out = torch.matmul(a, b)
        times.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(times), out


def bench_gpu_compute_only(a_gpu: torch.Tensor, b_gpu: torch.Tensor, repeats: int) -> float:
    _ = torch.matmul(a_gpu, b_gpu)
    torch.cuda.synchronize()
    times = []
    for _ in range(repeats):
        ev0 = torch.cuda.Event(enable_timing=True)
        ev1 = torch.cuda.Event(enable_timing=True)
        ev0.record()
        _ = torch.matmul(a_gpu, b_gpu)
        ev1.record()
        torch.cuda.synchronize()
        times.append(ev0.elapsed_time(ev1))
    return statistics.median(times)


def bench_gpu_end_to_end(
    a_pin: torch.Tensor, b_pin: torch.Tensor, repeats: int
) -> tuple[float, float, float, float, torch.Tensor]:
    # Warmup
    ag = a_pin.to("cuda", non_blocking=False)
    bg = b_pin.to("cuda", non_blocking=False)
    cg = torch.matmul(ag, bg)
    out = cg.to("cpu", non_blocking=False)
    torch.cuda.synchronize()

    h2d_ts, comp_ts, d2h_ts, total_ts = [], [], [], []
    for _ in range(repeats):
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        ag = a_pin.to("cuda", non_blocking=False)
        bg = b_pin.to("cuda", non_blocking=False)
        torch.cuda.synchronize()
        t1 = time.perf_counter()
        cg = torch.matmul(ag, bg)
        torch.cuda.synchronize()
        t2 = time.perf_counter()
        out = cg.to("cpu", non_blocking=False)
        torch.cuda.synchronize()
        t3 = time.perf_counter()
        h2d_ts.append((t1 - t0) * 1000.0)
        comp_ts.append((t2 - t1) * 1000.0)
        d2h_ts.append((t3 - t2) * 1000.0)
        total_ts.append((t3 - t0) * 1000.0)
    return (
        statistics.median(total_ts),
        statistics.median(h2d_ts),
        statistics.median(comp_ts),
        statistics.median(d2h_ts),
        out,
    )


def bench_hetero_row_split(
    a_pin: torch.Tensor, b_pin: torch.Tensor, gpu_ratio: float, repeats: int
) -> tuple[float, torch.Tensor]:
    n = a_pin.shape[0]
    split = int(round(n * gpu_ratio))
    split = max(1, min(n - 1, split))
    stream = torch.cuda.Stream()
    c_out = torch.empty((n, n), dtype=a_pin.dtype, pin_memory=True)

    # Warmup
    with torch.cuda.stream(stream):
        a_top_g = a_pin[:split].to("cuda", non_blocking=True)
        b_g = b_pin.to("cuda", non_blocking=True)
        c_top_g = torch.matmul(a_top_g, b_g)
        c_out[:split].copy_(c_top_g, non_blocking=True)
    torch.matmul(a_pin[split:], b_pin, out=c_out[split:])
    stream.synchronize()

    times = []
    for _ in range(repeats):
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        with torch.cuda.stream(stream):
            a_top_g = a_pin[:split].to("cuda", non_blocking=True)
            b_g = b_pin.to("cuda", non_blocking=True)
            c_top_g = torch.matmul(a_top_g, b_g)
            c_out[:split].copy_(c_top_g, non_blocking=True)
        # Overlap CPU bottom-rows GEMM with asynchronous GPU H2D + GEMM + D2H
        torch.matmul(a_pin[split:], b_pin, out=c_out[split:])
        stream.synchronize()
        times.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(times), c_out


def main() -> None:
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU is required for hetero_gpu_gemm.py")

    torch.set_num_threads(8)
    gpu_name = torch.cuda.get_device_name(0)
    print(f"GPU: {gpu_name}, CPU threads: {torch.get_num_threads()}")

    sizes = [256, 512, 1024, 2048, 4096]
    repeats = 5
    rows = []

    for n in sizes:
        torch.manual_seed(2026)
        a_pin = torch.empty((n, n), dtype=torch.float32, pin_memory=True).uniform_(-1.0, 1.0)
        b_pin = torch.empty((n, n), dtype=torch.float32, pin_memory=True).uniform_(-1.0, 1.0)
        flops = 2.0 * (n**3)

        cpu_ms, ref = bench_cpu(a_pin, b_pin, repeats)
        a_gpu = a_pin.to("cuda")
        b_gpu = b_pin.to("cuda")
        gpu_comp_ms = bench_gpu_compute_only(a_gpu, b_gpu, repeats)
        del a_gpu, b_gpu
        torch.cuda.empty_cache()

        gpu_e2e_ms, h2d_ms, comp_sync_ms, d2h_ms, gpu_out = bench_gpu_end_to_end(
            a_pin, b_pin, repeats
        )
        err_gpu = float((gpu_out - ref).abs().max().item())
        if err_gpu > 1e-2:
            raise RuntimeError(f"GPU mismatch at n={n}: {err_gpu}")

        rows.append(
            {
                "n": n,
                "mode": "cpu_blas_8t",
                "gpu_ratio": 0.0,
                "total_ms": f"{cpu_ms:.4f}",
                "h2d_ms": "0.0000",
                "compute_ms": f"{cpu_ms:.4f}",
                "d2h_ms": "0.0000",
                "gflops": f"{(flops / (cpu_ms * 1e-3)) / 1e9:.2f}",
                "speedup_vs_cpu": "1.0000",
                "max_abs_err": "0.000000",
            }
        )
        rows.append(
            {
                "n": n,
                "mode": "gpu_compute_only",
                "gpu_ratio": 1.0,
                "total_ms": f"{gpu_comp_ms:.4f}",
                "h2d_ms": "0.0000",
                "compute_ms": f"{gpu_comp_ms:.4f}",
                "d2h_ms": "0.0000",
                "gflops": f"{(flops / (gpu_comp_ms * 1e-3)) / 1e9:.2f}",
                "speedup_vs_cpu": f"{cpu_ms / gpu_comp_ms:.4f}",
                "max_abs_err": f"{err_gpu:.6f}",
            }
        )
        rows.append(
            {
                "n": n,
                "mode": "gpu_end_to_end",
                "gpu_ratio": 1.0,
                "total_ms": f"{gpu_e2e_ms:.4f}",
                "h2d_ms": f"{h2d_ms:.4f}",
                "compute_ms": f"{comp_sync_ms:.4f}",
                "d2h_ms": f"{d2h_ms:.4f}",
                "gflops": f"{(flops / (gpu_e2e_ms * 1e-3)) / 1e9:.2f}",
                "speedup_vs_cpu": f"{cpu_ms / gpu_e2e_ms:.4f}",
                "max_abs_err": f"{err_gpu:.6f}",
            }
        )

        # Heterogeneous CPU+GPU split sweep for larger matrices
        if n >= 1024:
            for ratio in (0.7, 0.85, 0.92):
                het_ms, het_out = bench_hetero_row_split(a_pin, b_pin, ratio, repeats)
                err_het = float((het_out - ref).abs().max().item())
                if err_het > 1e-2:
                    raise RuntimeError(f"Hetero mismatch at n={n}, ratio={ratio}: {err_het}")
                rows.append(
                    {
                        "n": n,
                        "mode": f"hetero_cpu_gpu_{int(ratio * 100)}",
                        "gpu_ratio": ratio,
                        "total_ms": f"{het_ms:.4f}",
                        "h2d_ms": "-",
                        "compute_ms": "-",
                        "d2h_ms": "-",
                        "gflops": f"{(flops / (het_ms * 1e-3)) / 1e9:.2f}",
                        "speedup_vs_cpu": f"{cpu_ms / het_ms:.4f}",
                        "max_abs_err": f"{err_het:.6f}",
                    }
                )

    out_path = Path(__file__).resolve().parent / "gpu_hetero_benchmark.csv"
    with out_path.open("w", newline="", encoding="ascii") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print(f"PASS: wrote {len(rows)} verified rows to {out_path}")
    for r in rows:
        print(
            f"n={r['n']:4d} | {r['mode']:18s} | total={r['total_ms']:>9s} ms "
            f"| h2d={r['h2d_ms']:>7s} | comp={r['compute_ms']:>8s} | d2h={r['d2h_ms']:>7s} "
            f"| {r['gflops']:>8s} GFLOP/s | vsCPU={r['speedup_vs_cpu']:>7s}x"
        )


if __name__ == "__main__":
    main()
