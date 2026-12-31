# VX-2 双侧事实召回

准备授权的 LoCoMo 数据和两份干净源码，在候选项目根目录用 Bash 执行。下例冻结本批次的构建指纹。更换版本时，先从独立核对过的基线、候选提交分别导出源码，在各自根目录执行 `PYTHONPATH="$PWD:/path/to/candidate/benchmarks/trace_feedback" python -c 'from records import build_hash; print(build_hash())'`，另设批次并替换两个指纹。不要从待验登记记录或运行时的 BASE 变量反推期望值。

```bash
OUT=$(mktemp -d)
DATA=/path/to/locomo10.json
BASE=/path/to/clean-master
RUNNER="$PWD/benchmarks/trace_feedback/locomo.py"
check=(--out "$OUT/vx" --batch p0-master-822-r4 --comparison master-vs-p0
       --baseline-build a0bf57132bc3cea45342b0c3a393832be57f27bacc1d97ba5fe9337d92853f13
       --candidate-build 3573766626cc3669e0c5bb0dbde0c0f7069593916cc95a17ea09612ff7a11aec
       --dataset-sha256 79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4)
for action in register run; do
  PYTHONPATH="$BASE" python "$RUNNER" "$action" --data "$DATA" --role baseline "${check[@]}"
  PYTHONPATH="$PWD" python "$RUNNER" "$action" --data "$DATA" --role candidate "${check[@]}"
done
PYTHONPATH="$PWD" python "$RUNNER" report --verify-current-build "${check[@]}"
```

[执行器](locomo.py)按会话分别构建发言记忆和 BM25 索引。使用正则分词和 Porter 词干，调用原生 MCP `query_memory`，只传问题及固定的检索配置。返回后才解析证据 ID，按本会话有效 ID 去重计分。无有效标注的题保留在逐题对照中。五项开关全关，排名和去除随机请求 ID 后的响应哈希均须逐题一致。

登记、运行和报告均要求两份不同的预期指纹及预期数据集 SHA-256，逐角色核对实际构建、数据集哈希及执行器协议。`--verify-current-build` 另核对报告进程加载的候选构建。每侧登记时物化 BM25 评分索引，生成 `registration.json`。运行时重新读取数据、产品配置、构建及记忆与索引快照。

每题至少执行一次搜索。每次搜索都要在 `get_scores` 处核验索引代次和评分状态，返回覆盖全部文档的有限分数，并正常结束搜索。分词为空（如 `X?`）、跳过评分或搜索失败时，执行器报告会话和题号，中止本侧运行，不签发通过报告。正常评分后无命中的题仍计入逐题对照，每侧整批至少要有一次命中。

`run.json` 绑定逐题结果 `questions.json`。`report.json` 核对登记与运行记录，包括批次、比较、角色和读取凭据。快照相同也不能混用其他批次或单侧变更后的结果。报告失败返回非零退出码。保留整个结果目录用于复核。当前执行和出报告都核对当前执行器协议。复核仓内历史凭据时，测试使用该批次独立冻结的双侧构建指纹与执行器源码哈希，不依赖当前检出版本。

对照 `master@f57fbd41`，VX-2 批次 `p0-master-822-r4`，比较 `master-vs-p0`。10 段对话、5882 轮发言、1986 题，两侧全部返回非空，逐题排名差异 0，响应差异 0。数据 SHA-256 为 `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4`。可核对的双侧报告及登记/运行凭据（不含授权数据集原文及逐题 `questions.json`，`questions.json` 摘要分别绑定在双侧 `run.json` 中，需使用授权数据集按上述命令在本地复核逐题结果）附于 [report.json](vx2_evidence/report.json)、[baseline/registration.json](vx2_evidence/baseline/registration.json)、[baseline/run.json](vx2_evidence/baseline/run.json)、[candidate/registration.json](vx2_evidence/candidate/registration.json) 和 [candidate/run.json](vx2_evidence/candidate/run.json)，报告内容哈希为 `141b9e4c6f5d81dca4051cffd8ca82182a2c3d4e40b802bd89f5b00703c0f9a6`。

| 类别 | 执行 | 可评分 | 两侧 Hit@10 | 两侧 Recall@10 | 两侧 MRR@10 |
|---|---:|---:|---:|---:|---:|
| 1～4 | 1540 | 1535 | 63.19% | 56.01% | 0.40396 |
| 5 | 446 | 446 | 63.45% | 62.78% | 0.40745 |

该回归只覆盖离线词法检索与 MCP 事实召回。生成式问答、线上模型收益和后续机制效果均未评估。
