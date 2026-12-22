# R1 真实招标语料验收报告（REAL TENDER CORPUS REPORT）

日期：2026-12-22
范围：v0.35.3 发布准备度验收项 R1（真实招标语料 / IR / 招标质量 / 关键条款）
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`
结论状态：**BLOCKED**

> 本报告只记录已实测的事实。除明确标注的命令输出外，不宣称任何真实语料指标已达标。
> 与 `docs/development/v0.35.3/rc2-merge-verification/` 下的 5 份归档报告一样，本轮为证据闭环文档工作，未修改业务代码、未创建 Tag/Release、未部署。

## 1. 执行命令与环境

- 命令：`uv run python scripts/v0353_real_tender_acceptance.py --json`（2026-12-22）
- 状态：`BLOCKED`（脚本自报，非人工放行）

## 2. 语料缺失证据（实测）

脚本以 `--json` 输出 `BLOCKED`，逐项确认缺失：

| 语料 | 脚本报告的默认数据路径 | 仓库实际情况 |
| --- | --- | --- |
| 真实招标（tender） | `tests/fixtures/tender_real/dataset.json` | 缺失；目录仅有 `README.md`、`dataset.example.json` |
| 真实检索（retrieval） | `tests/fixtures/retrieval_real/dataset.json` | 缺失；目录仅有 `README.md`、`dataset.example.json`、`rerank_dataset.example.json` |
| 真实专家评分（expert） | **`tests/fixtures/expert_real`**（脚本默认值/报告路径） | 缺失；仓库实际目录名为 **`tests/fixtures/expert_ratings_real`**，其中仅有 `README.md`、`dataset.example.json` |

**诚实记录路径不一致**：验收脚本默认/报告的专家语料路径为 `tests/fixtures/expert_real`，而仓库中代码与文档使用的目录是 `tests/fixtures/expert_ratings_real`（例如 `bidcraft/evaluation/quality_calibration.py:26` 的 `DEFAULT_ROOT = Path("tests/fixtures/expert_ratings_real")`）。两者并非同一路径；脚本可通过 `--expert-root` 或环境变量 `BIDCRAFT_REAL_EXPERT_ROOT` 指向正确目录，但本次未执行该覆盖。即便指向正确目录，该目录也只有 README/example 清单，**没有真实评分 `dataset.json`**。因此该项仍为 BLOCKED，路径差异仅为记录，不构成“数据已存在”的依据。

仓库总体情况：只有 README / example  manifests；**没有实际授权的真实客户招标语料**。

## 3. 未测量指标与规定阈值

以下指标本次均为 `None`/未测量（无真实语料、无真实专家配对评分），所列阈值为脚本/契约中声明的目标值，**不是已达成的成绩**：

| 类别 | 指标与阈值（目标） | 本次结果 |
| --- | --- | --- |
| IR | recall@5 ≥ 0.75；recall@10 ≥ 0.85；precision@5 ≥ 0.4；MRR ≥ 0.6；nDCG ≥ 0.65 | 未测量（None） |
| 招标质量（tender_quality） | 条款召回 ≥ 0.8；数值解析 ≥ 0.8；判定（verdict）≥ 0.85 | 未测量（None） |
| 关键条款（critical clauses） | 关键条款漏检率 ≤ 0.05；误 satisfied 率 ≤ 0.02 | 未测量（None） |

**不得宣称任何 IR / tender_quality / critical clause 指标已通过或已达标。**

## 4. 验证方法

- 直接执行验收脚本 `--json` 并记录其 `BLOCKED` 状态及缺失文件列表。
- 直接列目录核对 `tests/fixtures/{tender_real,retrieval_real,expert_ratings_real}/` 内容。
- 源码核对脚本默认路径（`scripts/v0353_real_tender_acceptance.py:252` 附近的 `BIDCRAFT_REAL_EXPERT_ROOT` / `tests/fixtures/expert_real`）与代码实际根（`quality_calibration.py:26`）。

## 5. 影响、处置与残余风险

- **影响**：v0.35.3 的核心竞争力（真实招标信息检索、抽取、质量判定、关键条款安全）在真实客户语料上的效果**无法验证**；仅有合成/示例数据支撑。
- **处置**：保持 R1 = `BLOCKED`；不进入“接受风险/放行”状态；不据此宣称产品质量通过。
- **残余风险**：真实文档格式/噪声/行业差异可能使合成集表现不可外推；关键条款漏检或误 satisfied 在真实语料上未被量化。
- **责任角色**：产品负责人（提供语料）+ 算法/评测负责人（执行验收）。
- **负责人需决策**：是否提供合法授权的真实招标语料并允许执行完整验收；在此之前 R1 保持 BLOCKED。
- **发布影响**：发布准备度整体结论受此阻塞（见 `RELEASE_READINESS_REPORT.md`）。

## 6. 解除阻塞条件

1. 提供具有合法使用授权的真实招标 / 检索 / 专家配对评分语料，放到约定路径（并统一 `expert_real` 与 `expert_ratings_real` 的指向）。
2. 重新运行 `scripts/v0353_real_tender_acceptance.py --json`，逐项取得上述指标实测值并对照阈值。
3. 由负责人据此决定是否接受或放行；在此之前不得把 R1 记为 PASS / ACCEPTED_RISK。
