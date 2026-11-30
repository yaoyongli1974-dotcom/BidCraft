# BidCraft v0.34.8 Reranker 真实推理闭环与效果验证专项报告

- 基线 Commit：`d5eec9fd8dec792ac10cd4d9848467d3aee2dc41`（v0.34.7）
- 目标：在不改变「关键词/向量召回 → RRF 融合 → Reranker 精排 → Top-N」架构、不重复开发模型接入/配置/已有算法排序的前提下，补齐真实推理探针、异常分数隔离、长文本预算、稳定诊断与可重复的三模式效果对比。
- 结论边界：**没有真实模型推理与真实人工标注语料时不宣称生产验收通过**；对应项目明确标记 `NOT VERIFIED`。

## 1. 修改文件与函数清单

| 文件 | 变更 |
|---|---|
| `bidcraft/config.py` | 新增 7 项 rerank 预算/超时设置及 clamp：`kb_rerank_max_chars_per_doc`、`kb_rerank_max_total_chars`、`kb_rerank_max_batch_candidates`、`kb_rerank_max_concurrency`、`kb_rerank_connect_timeout`、`kb_rerank_read_timeout`、`kb_rerank_max_request_bytes`。 |
| `bidcraft/model_config.py` | `Endpoint.model_options`（运行时 dict），`endpoint_from_config` 透传 `config.options`；`api_base` 保留剥离 `/rerank` 后缀；`resolve_rerank_endpoint` / `test_model` / `_test_rerank` 未改变语义（连通性仍是 1 文档最小请求）。 |
| `bidcraft/knowledge.py` | 新增 `RERANK_REASONS`、`rerank_diagnostics()`、`_RerankFailure`、`_RerankBatch`、`_rerank_semaphore()`、`_utf8_safe()`、`_truncate_rerank_text()`、`_rerank_payload_size()`、`_plan_rerank_batches()`、`_rerank_timeout()`、`_rerank_headers()`、`_post_rerank_batch()`、`_parse_rerank_scores()`、`_classify_rerank_error()`；重写 `rerank_with_model()`；新增 `PROBE_QUERY` / `PROBE_DOCUMENTS` / `probe_rerank_inference()`；`search()` 写入九字段诊断并保持旧 `model/candidates/top_n` 兼容键。 |
| `bidcraft/api/routes/admin.py` | 新增 `POST /admin/models/{model_id}/rerank-probe`（super 权限、`kind=='rerank'` 校验、404/400、返回推理报告，不写回连通性测试字段）。 |
| `bidcraft/evaluation/rerank_benchmark.py` | 新增数据集契约校验、sha256/版本/人工标注校验、A/B/C 模式指标聚合与 `NOT VERIFIED` 契约。 |
| `scripts/rerank_benchmark.py` | 新增可执行 CLI：临时隔离库索引语料，跑 A/B/C 三模式并输出机器可读 JSON。 |
| `docs/admin-guide.md` / `README.md` | 补新环境变量、探针端点、九字段与预算/隔离说明。 |
| `docs/release-notes/v0.34.8.md` / `CHANGELOG.md` / 版本文件 | 版本 0.34.8 与发版说明。 |
| `tests/test_knowledge_rerank_hardening.py` | 新增异常/故障注入、预算、并发、诊断、探针、路由与真实推理 skip 测试。 |
| `tests/test_rerank_benchmark.py` | 新增 `NOT VERIFIED`、指纹校验与三模式指标契约测试。 |
| `tests/test_api_package.py` / `tests/test_v030_stage8_observability.py` | 路由精确计数由 289 更新为 290，纳入新增的探针路由。 |
| `tests/fixtures/retrieval_real/README.md` / `.gitignore` | 新增 A/B/C 数据集放置说明与示例文件例外。 |

## 2. 真实推理验证报告

### 2.1 已执行的兼容服务端到端验证

- `tests/test_knowledge_rerank_hardening.py::test_compatible_server_end_to_end_and_diagnostics` 使用本地 Cohere/OpenAI 兼容 `/rerank` fake：真实 POST 请求体含 `model` / `query` / `documents` / `top_n` 与 Bearer 头，验证候选改序、模型分落点 `rerank_score`、算法分保留 `score_components.algo_rerank`、九字段诊断与无密钥泄露。
- `test_probe_validates_real_inference_direction` 通过管理端模型配置调用 `probe_rerank_inference()`：两篇文档（相关/不相关）验证响应结构、候选数、index、分数区间与排序方向；正向 `ok=true, ordering_confirmed=true`，反向 `failure_reason=unexpected_ordering`。
- `test_admin_probe_route_requires_rerank_model`：探针路由 super 权限、`kind` 校验、404/400 与报告结构均通过。

### 2.2 真实模型

**NOT VERIFIED**：本次未接入真实 rerank 服务、未使用生产凭据，也未在 CI 中执行真实推理。`test_real_inference_not_executed_is_explicitly_not_verified` 在缺少 `BIDCRAFT_RERANK_PROBE_URL` 时 `pytest.skip`，明确标记未执行；如设置独立地址/模型，可用同一测试执行真实推理并按 `reranker_succeeded` 判定。禁止以 fake 分数冒充真实效果证据。

## 3. 异常分数安全隔离与故障注入报告

全部通过（见 `tests/test_knowledge_rerank_hardening.py`）：

| 注入 | 期望分类 | 结果 |
|---|---|---|
| `NaN` / `Infinity` / 字符串 / `null` / 越界分数 / 负分数 | `invalid_score` | 整批回退、无模型分混入 |
| 重复 index、字符串 index、布尔 index、越界 index | `duplicate_index` / `out_of_range_index` | 整批回退 |
| 非对象元素、键名错误、顶层数组 | `invalid_response` | 整批回退 |
| 缺少候选 / 部分结果 | `missing_candidates` | 整批回退（即使先出现高分候选也不部分采用） |
| 读超时、连接错误 | `timeout` / `connection_error` | 整批回退 |
| HTTP 5xx | `http_error` | 整批回退 |
| 非法 JSON、ValueError | `invalid_response` | 整批回退 |
| 未知内部异常 | `internal_error` | 整批回退，仅 debug 日志，不带堆栈进诊断 |

隔离语义：调用方拿到的始终是完整算法排序结果或完整模型排序结果；失败时不修改输入 `Passage`，也不写入半批 `rerank_score`。成功后算法分保存在 `score_components['algo_rerank']`，模型分保存在 `rerank_score`。

## 4. 长文本与性能预算报告

默认预算（均可通过 env 或单模型 `options` 覆盖）：

- 单候选 1200 字符（1–20000）、单批总 6000 字符（至少等于单候选上限）、单批 8 候选、单请求 1 MiB（1 KiB–16 MiB）。
- 并发上限 2（1–16，进程级 `BoundedSemaphore`）；连接超时 3 秒、读取超时 10 秒（取与模型 `options.timeout` 的较小值）。
- 中文截断按 Unicode code point 切片，`encode/decode` 清除孤代理项：标题始终保留，正文保留开头、query 命中窗口与结尾，以 `…` 标记省略；不会因文本过长而删除整个候选。
- `test_long_chinese_text_is_budgeted_without_dropping_candidates`：3 个 800+ 字符中文候选在 120 字符/候选、300 字符/批、2 候选/批预算下分为 2+1 两批，全部候选都进入请求，标题保留、query 关键词仍在、UTF-8 往返无损，`truncated_candidate_count=3`。
- `test_per_candidate_byte_budget_exceeded_falls_back`：单候选字节预算超限直接 `budget_exceeded` 回退，不发起请求。
- `test_concurrent_requests_are_bounded`：6 并发请求、上限 2，fake 端观测峰值 `<=2`。

## 5. Diagnostics 九字段说明

`diagnostics['rerank']` 固定九字段（无凭据、文档正文、异常堆栈）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `reranker_enabled` | bool | 配置开关是否开启 |
| `reranker_model` | str | 实际模型名（无凭据） |
| `reranker_attempted` | bool | 是否真实发起过重排请求 |
| `reranker_succeeded` | bool | 是否成功完成模型精排 |
| `reranker_fallback` | bool | 是否回退算法排序 |
| `reranker_fallback_reason` | str | 稳定分类：`disabled` / `offline` / `not_configured` / `no_candidates` / `budget_exceeded` / `timeout` / `connection_error` / `http_error` / `invalid_response` / `duplicate_index` / `out_of_range_index` / `invalid_score` / `missing_candidates` / `unexpected_ordering` / `internal_error`；非白名单归一为 `internal_error` |
| `candidate_count` | int | 进入模型精排的候选数 |
| `reranker_latency_ms` | int | 本次精排耗时（失败也记录） |
| `truncated_candidate_count` | int | 因长度预算被截断的候选数 |

成功时 `succeeded=true, fallback=false, reason=""`；失败时 `succeeded=false, fallback=true, reason=<分类>`，绝不把回退伪装成功。`search()` 额外保留 v0.34.7 的 `model/candidates/top_n` 三键以兼容既有调用方。

## 6. 三模式效果对比报告

- 可复现入口：`uv run --frozen python scripts/rerank_benchmark.py --dataset-root tests/fixtures/retrieval_real`。
- 模式定义：A 纯关键词（`kb_vector_enabled=false`）；B 向量+关键词；C B + Reranker（需独立重排端点，通过 `BIDCRAFT_RERANK_BENCH_BASE_URL` / `BIDCRAFT_RERANK_BENCH_MODEL` 注入）。
- 指标：Recall@5 / Recall@10 / MRR@10 / NDCG@10（逐查询计算后宏平均）、平均/P95 耗时、真实诊断的成功率/回退率。
- 数据集契约：`rerank_benchmark.json` 必含 `version`、`source='user-provided'`、六类语料 `category`、每篇文档 sha256、每条查询人工 qrels 与 `annotated_by`；整文件扫描拒绝合成/示例标记。
- 当前结果：`NOT VERIFIED`。仓库内没有真实/脱敏招投标语料与人工 qrels，脚本输出三模式 `status='NOT VERIFIED'`、八项指标全为 `null`；未提供独立重排端点时模式 C 同样不报告效果值。详见 `tests/test_rerank_benchmark.py` 与示例 `tests/fixtures/retrieval_real/rerank_dataset.example.json`。

## 7. CI / 完整测试结果

- **后端全量**：`uv run --frozen pytest -o addopts="" -q` → **3031 passed, 1074 skipped, 3 warnings in 1195.36s**，无失败。加 `-o addopts=""` 仅为避免 `pyproject.toml` 的 `addopts=-q` 与命令行 `-q` 叠加成 `-qq` 而抑制统计行，测试语义不变。1074 skipped 中绝大多数是仓库既有条件跳过；本次新增的真实推理用例 `test_real_inference_not_executed_is_explicitly_not_verified` 显式 skip，对应第 2.2 节 `NOT VERIFIED`。3 warnings 均为既有告警（Starlette/httpx 弃用、两处 zipfile 重复名），与本专项无关。
- **专项定向**：`uv run --frozen pytest -q tests/test_knowledge_rerank_hardening.py tests/test_rerank_benchmark.py tests/test_knowledge_rerank.py` → 33 passed + 1 skipped（真实推理未执行）。
- **静态检查**：`uv run --frozen ruff check bidcraft tests scripts` → All checks passed。
- **前端**（前端源码未改，仅版本文件）：`npm run lint` 通过；`npm test -- --run` → 68 files / 499 tests passed；`npm run build` 成功。
- **路由计数**：`tests/test_api_package.py` 与 `tests/test_v030_stage8_observability.py` 的精确计数由 289 更新为 290（新增探针路由），已单独复验通过。

## 8. NOT VERIFIED 清单

1. 真实 rerank 服务的推理延迟、稳定性与排序质量：未接入独立地址/生产凭据，未执行。
2. 真实招投标语料 A/B/C 效果对比（Recall/MRR/NDCG、耗时、成功率/回退率）：无人工标注数据集，未测量，指标全部 `null`。
3. 真实模型的长文本截断可接受性与分数区间边界：仅以兼容 fake 验证结构与预算，未做真实模型质量判断。
4. 生产环境并发下的真实吞吐：仅做本地信号量上限测试，未做生产压测。

## 9. 发布建议

- 代码与测试可进入 v0.34.8 候选；以上 NOT VERIFIED 项不得写成“生产验收通过”或填 0.0。
- 若需解除 NOT VERIFIED：提供脱敏真实语料与人工 qrels，并以独立地址配置重排服务后重跑探针与三模式脚本，保存报告与数据集哈希。
