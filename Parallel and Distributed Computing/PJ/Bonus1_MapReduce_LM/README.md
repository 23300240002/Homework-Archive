# 选作一：基于 MapReduce 的大规模 N-gram 统计语言模型（Stupid Backoff）

使用 PySpark RDD 接口完整实现多阶段 MapReduce 统计语言模型训练与评估流水线（对应 Brants et al. 2007 大规模语言模型方案）：

- **Step 0 [MR]**：自定义英文句子切分、`<s>`/`</s>` 边界注入与全语料词频统计；
- **Step 0.5**：按词频降序为词表分配紧凑整数 ID（高频词分配更小 ID），低频词归入 `<unk>`；
- **Step 1 [MR]**：结合分区内预聚合（In-Mapper Combining）并行统计 1-gram、2-gram、3-gram 联合频次；
- **Step 2 [MR]**：按前缀分组归约，计算 MLE 条件概率表、Laplace 加一平滑概率及 Stupid Backoff（ $\alpha=0.4$ ）回退打分。

## 运行与复现

复用 `PJ3` 的 PySpark 虚拟环境（`%LOCALAPPDATA%\ParallelComputing-PJ3`），从课程工作区根目录在 PowerShell 中执行：

```powershell
$py = Join-Path $env:LOCALAPPDATA 'ParallelComputing-PJ3\Scripts\python.exe'
& $py .\PJ\Bonus1_MapReduce_LM\mapreduce_lm.py --master "local[4]" test
& $py .\PJ\Bonus1_MapReduce_LM\mapreduce_lm.py --master "local[4]" demo
foreach ($n in 1, 2, 4) {
    & $py .\PJ\Bonus1_MapReduce_LM\mapreduce_lm.py --master "local[$n]" --partitions 4 benchmark --sizes 10000 50000 100000 200000 --repeats 3
}
```
