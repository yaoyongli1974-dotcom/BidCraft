# 真实招标语料与检索效果验证报告（REAL_TENDER_DATASET_REPORT）

日期：2026-12-19　提交：`0153ac7`

## 1. 复用的既有契约（未建设第二套知识库/检索）

| 模块 | 职责 |
|---|---|
| `bidcraft/evaluation/tender_dataset.py` | 真实招标文件清单校验：`schema=1`、`source="user-provided"`、SHA256、`annotations.{required_clauses,required_values,expected_verdicts}`、拒绝合成标记、安全相对路径 |
| `bidcraft/evaluation/tender_quality.py` | `collect_tender_quality(root)`：`clause_recall`、`value_parse_rate`、`verdict_agreement`（报告存在时返回 `critical_clause_miss_rate`、`false_satisfied_rate`；缺字段为 None→未测量） |
| `bidcraft/evaluation/retrieval_metrics.py` | 真实 qrels：`Recall@5/10`、`Precision@5`、`MRR`、`nDCG@10`、来源完整性等 |
| `bidcraft/calibrate.py` + `evaluation/quality_calibration.py` | 专家评分回归（合成夹具仅作基线回归，不当真实数据） |

## 2. 新增正式验收入口 `scripts/v0353_real_tender_acceptance.py`

* 输入：外部目录（`--tender-root` / `--retrieval-root` / `--expert-root`，或环境变量 `BIDCRAFT_REAL_TENDER_ROOT` / `BIDCRAFT_REAL_RETRIEVAL_ROOT` / `BIDCRAFT_REAL_EXPERT_ROOT`）——仓库不保存客户原始文件。
* 输出 JSON：`status`、`sections.{tender,retrieval,expert}`、`graded.{ir,tender_quality,critical_clauses,thresholds}`、`notes`。
* 状态语义：

| status | 含义 | 退出码 |
|---|---|---|
| `BLOCKED` | 未提供任何数据集目录/清单 | 2 |
| `INCOMPLETE` | 目录/清单存在但为空、校验失败、含合成标记、部分段缺失 | 2 |
| `PASS` | 数据集有效且全部适用指标达到门槛 | 0 |
| `FAIL` | 数据集有效但任一指标未达标 | 1 |

* 默认门槛（`DEFAULT_THRESHOLDS`，可 `--thresholds` JSON 覆盖）：

| 组 | 指标 | 门槛 |
|---|---|---|
| ir | recall_at_5 / recall_at_10 / precision_at_5 / mrr / ndcg_at_10 | 0.75 / 0.85 / 0.40 / 0.60 / 0.65 |
| tender_quality | clause_recall / value_parse_rate / verdict_agreement | 0.80 / 0.80 / 0.85 |
| critical | critical_clause_miss_rate ≤ / false_satisfied_rate ≤ | 0.05 / 0.02 |

* 未测量项不记 0.0（`None` + `unmeasured` 列表）；语义相似不视为条款满足（verdict 只来自人工 `expected_verdicts`）。
* 专家评分目录 schema：`dataset.json {schema:1, items:[{id, score, ...}]}`，`mean_score/min/max`，可选 `gate` 比较。

## 3. 本轮实测状态

```
.venv/bin/python scripts/v0353_real_tender_acceptance.py --json
→ status = BLOCKED   (exit 2)
  sections.tender.status="BLOCKED"（tests/fixtures/tender_real/dataset.json 不存在）
  sections.retrieval.status="BLOCKED"
  sections.expert.status="BLOCKED"
```

仓库内 `tests/fixtures/tender_real/`、`retrieval_real/` 仅有 README 与示例清单，**没有真实客户语料**。
因此本轮真实语料验收状态 = **BLOCKED**（不得宣称通过；合成数据指标不得宣传为真实客户数据指标）。

## 4. CI 集成（非阻断状态行）

`.github/workflows/ci.yml` 在 python 测试 job 中新增：
* `Real tender corpus acceptance status (non-gating)`：运行脚本，打印 `REAL CORPUS ACCEPTANCE: <status>` 和 BLOCKED/INCOMPLETE/FAIL 不作通过的说明（不设门禁：普通代码 CI 仍绿，但正式产品验收不会把 BLOCKED 当 PASS）；
* `OCR environment probe (non-gating)`：打印 `OCR: AVAILABLE/BLOCKED tesseract=… languages=[…]`。

## 5. 测试（`tests/test_real_tender_acceptance.py`，4 passed）

| 用例 | 断言 |
|---|---|
| `test_no_dataset_is_blocked` | 无目录 → BLOCKED；各段 metrics 为 None |
| `test_partial_dataset_is_incomplete` | 空 files 清单 → INCOMPLETE |
| `test_pass_and_fail_status_driven_by_thresholds` | 有效 qrels 达标 → IR graded passed 但整体 INCOMPLETE（不虚假 PASS）；阈值调高 → `failed=["mrr"]` |
| `test_expert_manifest_validation` | 合法清单 mean 4.5 且 gate 4.0 → passed；synthetic:true → INCOMPLETE |

## 6. 取得真实语料后的补验步骤

1. 将脱敏真实招标文件 + `dataset.json`（含 `sha256`、`annotations.required_clauses/required_values/expected_verdicts[/responses]`）挂载到 `BIDCRAFT_REAL_TENDER_ROOT`；
2. 将 qrels/run 清单放到 `BIDCRAFT_REAL_RETRIEVAL_ROOT`；
3. 将专家评分清单放到 `BIDCRAFT_REAL_EXPERT_ROOT`；
4. 运行 `scripts/v0353_real_tender_acceptance.py --json`，期望 `PASS`；若 `FAIL` 按 `graded.*.failed` 逐项整改；
5. 另需 ★/▲ 关键条款标记与错误放行统计（数据集若提供 `critical_clause_miss_rate`/`false_satisfied_rate` 则自动判定，否则 `critical_clauses.evaluated=false` 需补标注）。
