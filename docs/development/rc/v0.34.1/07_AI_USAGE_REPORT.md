# BidCraft v0.34.1 阶段 7：AI 用量追踪报告

> 对应基线报告遗留问题 **V0341-GAP-05（P1，AI 成本追踪未持久化）**。
> 目标：用量可查询、失败隔离（绝不影响任务成功或造成重复扣费/退款）、不新增迁移（Alembic head 保持 `0018_file_checksums`）。

## 1. 范围与既有实现复核

| 位置 | 既有行为 | 缺口 |
|---|---|---|
| `bidcraft/generation/writer.py:357/693` | `GenerationReport.usage` 写入 `prompt_tokens`/`completion_tokens` | 仅内存/Job.result JSON，无结构化查询 |
| `bidcraft/generation/agent.py:40/156` | `Usage` 累计 Ollama/OpenAI token | 同上 |
| `bidcraft/services/job_support.py:194` | `_report_payload()` 把 `usage` 写入 Job.result | 缺 provider/model/job/project/duration/retries/成本估算 |
| `bidcraft/models.py` | 无 AI usage/cost 表 | 无查询入口 |

**决策**：不新建表、不改 Alembic head。复用既有 append-only `JobEvent`（表 `job_events`，字段 id/job_id/kind/data/created_at），追加 `kind="ai_usage"` 事件；这样既获得结构化 JSON 查询能力，又不触碰迁移兼容矩阵（Phase 4 已验证）。

## 2. 生产代码改动（最小增量）

### `bidcraft/services/job_support.py`
- `TOKEN_PRICING_PER_MILLION`：可覆盖的定价表 `{"provider:model": (prompt, completion)}` 美元/百万 token；**未配置时 `cost_estimate=None`，绝不臆造成本**。
- `estimate_ai_cost()`：按配置计算成本，保留 6 位小数。
- `ai_usage_payload()`：把 `report.usage` 变为结构化 dict：`job_id / project_id / provider / model / prompt_tokens / completion_tokens / total_tokens / duration_seconds / retries / cost_estimate`；无用量返回 `None`。
- `record_ai_usage()`：调用 `jobs.publish_event(job_id, "ai_usage", payload, db=db)` 追加事件；调用方已持有事务时用 **`db.begin_nested()` SAVEPOINT 隔离写入失败**（异常仅记 warning 日志，返回 `None`），避免污染外层事务导致任务回滚或重复扣费/退款。
- `ai_usage_events()`：`jobs.events_since()` 过滤 `ai_usage` 事件的只读查询入口。

### `bidcraft/workers/generation.py`
- `_run_generation_job()` 记录 `started_at`，保留 `_generation_client()` 返回的 `client` 以取得 `provider` 与 `settings.model_name`。
- 在 `commit_fenced_result()` 完成块内、`row.result = result` 之后调用 `record_ai_usage(...)`，传入 provider/model/project/duration/retries，`db=done_db`；事件与任务终态在同一事务提交，但失败被 SAVEPOINT 隔离。

**未改**：Alembic head、任何迁移、Job 计费/退款逻辑、前端（SSE 固定事件列表不含 `ai_usage`，前端忽略该事件）。

## 3. 新增测试 `tests/test_v0341_ai_usage.py`（7 用例）

| 用例 | 断言 |
|---|---|
| `test_ai_usage_payload_is_structured_and_serializable` | 结构化字段齐全；无定价时 `cost_estimate is None` |
| `test_ai_usage_cost_estimate_is_configurable` | 配置定价后成本 = 2.0×1M + 6.0×0.5M = 5.0 |
| `test_record_ai_usage_persists_queryable_event` | 事件 id/kind/data 正确，`ai_usage_events()` 可查询，total_tokens 正确 |
| `test_no_usage_or_empty_usage_creates_no_event` | 零 token / 空 usage 不产生事件 |
| `test_usage_write_failure_is_isolated_and_job_can_still_succeed` | monkeypatch `publish_event` 抛错 → 返回 None，外层任务写入仍可提交，无残留事件 |
| `test_usage_flush_failure_rolls_back_only_savepoint` | 注入 `before_insert` flush 失败 → SAVEPOINT 回滚后外层 session 仍可用 |
| `test_generation_worker_wires_usage_recording` | 源码守卫：worker 完成路径确实调用 `record_ai_usage` 且传入 provider/model |

## 4. 验证结果

- 新增 7 用例：**7 passed**
- 关联回归（worker / job accounting / reliability writer / Phase 1 故障注入）：**36 passed**
- 全量后端回归：**2626 passed / 1051 skipped / 2 warnings** EXIT=0（Phase 6 为 2619，+7）
- 真实 PG：`tests/postgres` **1031 passed** EXIT=0；PG 环境全量 **3670 passed / 7 skipped / 2 warnings** EXIT=0
- 前端：68 files / 499 tests，typecheck / lint / build 全部通过

输出：`/home/yao/v0341_phase7_full.out`、`/home/yao/v0341_phase7_pg.out`、`/home/yao/v0341_phase7_pgfull.out`、`/home/yao/v0341_phase7_web.out`。

## 5. 门禁核对

| 门禁项 | 结论 |
|---|---|
| 用量可查询 | `ai_usage_events()` + JobEvent JSON，PASS |
| 失败隔离 | SAVEPOINT + try/except，任务成功/计费不受影响，PASS |
| 重复扣费/退款 | 未触碰 mark_paid / settle_pending_charge / refund 路径，PASS |
| 迁移兼容 | 无新表/无新迁移，head 仍 `0018_file_checksums`，PASS |
| Mock 绕过 | 生产路径自动记录，测试仅作故障注入，PASS |

## 6. 风险与后续

- 成本估算依赖运维配置 `TOKEN_PRICING_PER_MILLION`；未配置时只记录 token，不记录金额（设计如此，避免错误定价）。记入 `10_REMAINING_RISKS.md`。
- V0341-GAP-05 已关闭。

## 7. 阶段结论

**Phase 7 完成。** AI 用量以 append-only JobEvent 持久化、可查询、失败隔离；7 用例通过，全量回归三绿。
