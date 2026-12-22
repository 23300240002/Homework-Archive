# 选作三：稠密矩阵乘法的缓存优化（OpenMP）与 CPU/GPU 异构协同并行

本实验包含两部分，分别从多级存储局部性与异构计算边界两个维度展开：

1. **CPU 多核缓存优化（`cpu_omp_gemm.cpp`）**：手写 C++17 + OpenMP 实现朴素三重循环 `ijk`、循环重排 `ikj` 与 64×64 缓存分块（Tiled GEMM），覆盖 $128\times 128$ 至 $2048\times 2048$ 规模与 1/2/4/8 线程。
2. **GPU 加速与 CPU/GPU 异构协同（`hetero_gpu_gemm.py`）**：在 NVIDIA GeForce RTX 4060 Laptop GPU 上基于 PyTorch CUDA 运行时与异步 `torch.cuda.Stream` + 锁页内存（Pinned Memory），拆解 H2D 传输、CUDA 核心计算与 D2H 传输耗时，并实现按行切分的 CPU+GPU 异步异构协同矩阵乘法（扫描 GPU 负载比例 70%、85%、92%），覆盖 $256\times 256$ 至 $4096\times 4096$ 规模。

## 运行与复现

```powershell
$exe = Join-Path $env:TEMP 'pdc-bonus3-omp-gemm.exe'
g++ -std=c++17 -O3 -Wall -Wextra -Wpedantic -fopenmp .\PJ\Bonus3_CPU_GPU_MatMul\cpu_omp_gemm.cpp -o $exe
& $exe --test
& $exe --benchmark 3

python .\PJ\Bonus3_CPU_GPU_MatMul\hetero_gpu_gemm.py
```
