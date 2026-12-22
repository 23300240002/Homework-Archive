# 选作二：多线程并行归并排序深度优化与 OpenMP 多策略对照

在必做 PJ1 基础上，针对小规模负加速与多线程反复创建销毁开销，同机同输入对比四种共享内存并行归并排序实现：

1. `baseline_thread`：PJ1 原版（每轮新建/销毁 `std::thread` + 朴素递归局部归并）；
2. `pool_hybrid`：自研常驻线程池 + 条件变量阶段屏障 + 小子段插入排序（阈值 32）+ Ping-Pong 零额外拷贝局部归并 + 小规模自适应串行切换（阈值 16384）；
3. `openmp_for`：OpenMP 持久线程组 `#pragma omp parallel` + `#pragma omp for` 静态分块并行归并；
4. `openmp_task`：OpenMP 递归分治 `#pragma omp task` 与二分并行归并任务树。

## 运行与复现

从课程工作区根目录在 PowerShell 中执行：

```powershell
$exe = Join-Path $env:TEMP 'pdc-bonus2-sort-opt.exe'
g++ -std=c++17 -O3 -Wall -Wextra -Wpedantic -fopenmp -pthread .\PJ\Bonus2_Sort_Opt\parallel_merge_sort_opt.cpp -o $exe
& $exe --test
& $exe --benchmark 5
```
