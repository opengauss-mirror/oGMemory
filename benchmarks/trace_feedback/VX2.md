# VX-2 双侧事实召回

准备授权的 LoCoMo 数据和干净的上游基线源码树。用同一执行器和两套产品导入路径，先登记双方，再分别执行，最后核验。

```bash
OUT=$(mktemp -d)
DATA=/path/to/locomo10.json
BASE=/path/to/clean-master
RUNNER="$PWD/benchmarks/trace_feedback/locomo.py"
check=(--out "$OUT/vx" --batch p0-master-575 --comparison master-vs-p0)
for action in register run; do
  PYTHONPATH="$BASE" python "$RUNNER" "$action" --data "$DATA" --role baseline "${check[@]}"
  PYTHONPATH="$PWD" python "$RUNNER" "$action" --data "$DATA" --role candidate "${check[@]}"
done
PYTHONPATH="$PWD" python "$RUNNER" report --verify-current-build "${check[@]}"
```

[执行器](locomo.py)按会话分别构建发言记忆和 BM25 索引。使用正则分词和 Porter 词干，调用原生 MCP `query_memory`，只传问题及固定的检索配置。返回后才解析证据 ID，按本会话有效 ID 去重计分。无有效标注的题保留在逐题对照中。五项开关全关，排名和去除随机请求 ID 后的响应哈希均须逐题一致。

每侧独立生成 `registration.json`（登记时即物化 BM25 评分索引并纳入快照），实际执行重新读取数据、产品配置、构建及记忆与评分索引，在每次搜索读取边界核验索引代次与评分状态，生成 `run.json` 和绑定的 `questions.json`。`report.json` 核对登记与运行记录，包括批次、比较、角色和读取凭据。快照相同也不能混用其他批次或单侧变更后的结果。报告失败返回非零退出码。保留整个结果目录用于复核。


对照 `master@50b3b9aa`，VX-2 批次 `p0-master-575`，比较 `master-vs-p0`。10 段对话、5882 轮发言、1986 题，两侧全部返回非空，逐题排名差异 0，响应差异 0。数据 SHA-256 为 `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4`。可核对的双侧报告及登记/运行凭据（不含授权数据集原文及逐题 `questions.json`，`questions.json` 摘要分别绑定在双侧 `run.json` 中，需使用授权数据集按上述命令在本地复核逐题结果）附于 [report.json](vx2_evidence/report.json)、[baseline/registration.json](vx2_evidence/baseline/registration.json)、[baseline/run.json](vx2_evidence/baseline/run.json)、[candidate/registration.json](vx2_evidence/candidate/registration.json) 和 [candidate/run.json](vx2_evidence/candidate/run.json)，报告内容哈希为 `77fa461db902289584c7a64537609bd0a396dbbea6d70166b07c97a40519a855`。

| 类别 | 执行 | 可评分 | 两侧 Hit@10 | 两侧 Recall@10 | 两侧 MRR@10 |
|---|---:|---:|---:|---:|---:|
| 1～4 | 1540 | 1535 | 63.19% | 56.01% | 0.40396 |
| 5 | 446 | 446 | 63.45% | 62.78% | 0.40745 |

该回归只覆盖离线词法检索与 MCP 事实召回。生成式问答、线上模型收益和后续机制效果均未评估。
