# PJ3：MapReduce 英文倒排索引

使用 PySpark 的 RDD 接口表达 MapReduce。自行实现英文文本切分、单词规范化、映射、按键归约与结果输出。输出每个词对应的文档编号及词频；不使用现成索引组件。

依赖见 `requirements.txt`，此工作区的 Windows 项目环境位于 `%LOCALAPPDATA%\ParallelComputing-PJ3`。`sample_index.jsonl` 是样例输出，`benchmark.csv` 记录 1K、10K、100K、1M 篇语料的实测数据及相对单 Worker 的加速比，`实验报告.md` 说明实现与结果。

Spark 的 `local[N]` 表示单机的 N 个并行执行槽。`local-cluster[N,1,512]` 则启动 N 个 Spark Worker，每个 Worker 用一个执行槽；它仍是同一台物理机器，不能据此推断真实跨机器的网络开销。

## 运行

在课程工作区根目录用 PowerShell 执行：

```powershell
$py = Join-Path $env:LOCALAPPDATA 'ParallelComputing-PJ3\Scripts\python.exe'
if (-not (Test-Path $py)) {
    python -m venv (Join-Path $env:LOCALAPPDATA 'ParallelComputing-PJ3')
}
& $py -m pip install -r .\PJ\PJ3\requirements.txt
& $py .\PJ\PJ3\inverted_index.py --master 'local[2]' test
$out = Join-Path $env:TEMP ("pj3-sample-{0}.jsonl" -f [guid]::NewGuid())
& $py .\PJ\PJ3\inverted_index.py --master 'local[2]' index .\PJ\PJ3\sample.tsv $out
Get-Content $out
```

输入为 UTF-8 TSV，每行是文档编号、一个制表符和英文正文。输出为 JSONL，每行一个单词，`postings` 中的每项是 `[文档编号, 词频]`。输出路径须不存在。重复编号的记录按同一个文档累加。

性能模式用固定算法生成 1K、10K、100K、1M 篇文档，并输出 CSV。计时包括生成文本、构建索引和在执行器上序列化结果以统计字节数；不包括 Spark 启动和索引写盘。各配置使用同样的输入及分区数。`index` 模式额外按词排序并把结果写盘，不与性能模式混算。

安装 Java 17 或 21、Python 3.11 后即可在 Windows 原生环境运行；不需要 WSL。用以下命令顺序运行三组实验，避免不同组抢占同一台机器：

```powershell
foreach ($n in 1, 2, 4) {
    & $py .\PJ\PJ3\inverted_index.py --master "local-cluster[$n,1,512]" --partitions 8 benchmark --repeats 3
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed: $n workers" }
}
```

加速比用同规模下 1 个 Worker 的中位数时间除以对应配置的中位数时间。小规模也可能用时较长，因为每个配置还要启动和预热 Spark。Windows 下显示 Hadoop 本地库告警不代表测试失败，是否成功以退出状态和实际输出为准。
