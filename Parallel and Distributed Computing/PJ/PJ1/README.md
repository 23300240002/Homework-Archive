# PJ1：多线程并行归并排序

使用 Windows 上的 MinGW `g++` 和 C++17 标准线程库。实现自行完成任务划分、局部排序、线程调度和并行归并，不调用现成的并行排序接口。不同归并任务可同时运行；最后一轮只剩一个大归并时，仍会拆成多个互不重叠的输出区间，避免退回单线程处理。

实验覆盖 1K、10K、100K、1M、10M 个元素，对比 1、2、4、8 等线程配置。各组使用一致的固定种子输入，计时不包含生成输入或验收结果，记录运行时间和相对单线程的加速比。正确性测试覆盖空输入、重复值、非整齐分块以及已排序和逆序输入；标准库排序仅作为测试对照。

## 文件与复现

`parallel_merge_sort.cpp` 为完整实现；`benchmark.csv` 是本机 7 次重复实验的汇总；`实验报告.md` 说明实现、正确性和性能结果。

从课程工作区根目录在 PowerShell 中执行：

```powershell
$exe = Join-Path $env:TEMP 'pdc-pj1-merge-sort.exe'
g++ -std=c++17 -O3 -Wall -Wextra -Wpedantic -pthread .\PJ\PJ1\parallel_merge_sort.cpp -o $exe
if ($LASTEXITCODE -ne 0) { throw '编译失败' }
& $exe --test
if ($LASTEXITCODE -ne 0) { throw '正确性测试失败' }
& $exe --benchmark 7
```

无需 WSL 或第三方线程库。复现命令默认打印 CSV，不覆盖已记录的实验结果。
