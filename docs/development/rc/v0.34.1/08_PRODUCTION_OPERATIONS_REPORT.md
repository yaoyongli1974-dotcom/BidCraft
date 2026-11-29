# BidCraft v0.34.1 阶段 8：生产运行 / 可观测性 / CI 报告

> 对应基线遗留问题 **V0341-GAP-06（P1，Metrics/告警缺失）** 与 **V0341-GAP-08（P2，`CI_REPORT.md` 未生成）**。
> 原则：最小可扩展接口，不引入复杂消息系统、不新增迁移。

## 1. GAP-06：指标与告警

### 新增 `bidcraft/observability.py`
- 进程内线程安全的计数器 / 直方图：`increment()` / `observe()` / `snapshot()`；Prometheus 文本输出 `render_prometheus()`（0.0.4，label 转义）。
- 告警：`AlertRule` + `DEFAULT_ALERT_RULES`（租约过期任务 ≥1 ERROR、队列积压 ≥50 WARN、最老排队 ≥1800s WARN），`evaluate_alerts()` 复用 `health.global_metrics()` 的跨进程 DB 聚合；`emit_alert()` 默认只写结构化日志，配置 `BIDCRAFT_ALERT_WEBHOOK` 时 POST JSON（2s 超时，失败只记日志，绝不影响业务）。
- `reset_for_tests()` 供测试隔离。

### 埋点（最小）
| 位置 | 指标 |
|---|---|
| `jobs.publish_event()` | `bidcraft_job_events_total{kind}` |
| `billing.mark_paid()` | `bidcraft_payments_marked_paid_total{kind}` |
| `job_support._fail_job()` | `bidcraft_jobs_failed_total` |
| `job_support.record_ai_usage()` | `bidcraft_generation_duration_seconds`（直方图） |

### 新增 `GET /admin/metrics`
仅超管可见，返回 Prometheus 文本；不暴露业务数据。路由总数 278 → 279，已同步 `tests/test_api_package.py` 与 `tests/test_v030_stage8_observability.py`。

## 2. GAP-08：CI_REPORT.md 自动生成

- 新增 `scripts/generate_ci_report.py`：解析 JUnit XML（testsuites/testsuite），汇总用例/通过/跳过/失败，附 commit/branch（环境变量或 git）与各作业结果，输出 Markdown 与 PASS/FAIL 结论。
- `.github/workflows/ci.yml` 新增最终 `ci-report` 作业（`needs` 全部 9 个作业、`if: always()`）：下载 `*-junit` 产物 → 生成 `docs/development/rc/v0.34.1/CI_REPORT.md` → 写入 Step Summary 并上传为 `ci-report` 工件。原 9 个门禁作业不变；恢复演练仍为强制步骤。
- 报告生成脚本为纯标准库，无需额外依赖。

## 3. 版本收口

按项目版本一致性规则统一升级到 **0.34.1**：`bidcraft/__init__.py`、`pyproject.toml`、`CHANGELOG.md`、`docs/release-notes/v0.34.1.md`、`web/package.json`、`web/package-lock.json`（CI 的 version gate 校验这些文件一致）。

## 4. 新增测试

`tests/test_v0341_observability.py` 5 用例（计数/直方图/Prometheus 渲染、事件埋点、告警阈值、webhook 失败隔离、admin 端点 RBAC）；`tests/test_v0341_ci_report.py` 2 用例（聚合失败/通过两种场景）。

## 5. 验证结果

- 新增 7 用例：**7 passed**；关联路由计数测试：**19 passed**。
- 全量后端：**2633 passed / 1051 skipped / 2 warnings** EXIT=0（Phase 7 为 2626，+7）。
- PG 环境全量：**3677 passed / 7 skipped / 2 warnings** EXIT=0。
- 前端：68 files / 499 tests，typecheck / lint / build 通过。
- `.github/workflows/ci.yml` 经 `yaml.safe_load` 校验，10 个作业（原 9 + ci-report），`needs` 完整。

输出：`/home/yao/v0341_phase8_{full,pg,web}.out`。

## 6. 风险与后续

- 进程内计数器在多实例部署下为**每实例本地视图**；跨进程一致指标由 `/admin/health.global_metrics` 提供，生产需接入集中式采集（记入 `10_REMAINING_RISKS.md`）。
- 告警仅日志 + 可选 webhook，未接企业 IM/短信（任务允许的最小接口）。
- `ci-report` 作业依赖各作业上传的 JUnit 工件；缺失工件时报告标记 0 并在结论中说明（不伪造绿色）。

## 7. 阶段结论

**Phase 8 完成。** GAP-06 / GAP-08 关闭；版本统一到 v0.34.1；全量回归三绿。
