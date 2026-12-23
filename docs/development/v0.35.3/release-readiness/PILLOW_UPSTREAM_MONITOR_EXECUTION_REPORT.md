# Pillow 上游修复版本跟踪与依赖升级触发机制专项执行报告

## 1. 任务与边界

本专项仅建立 Pillow 上游正式修复版本跟踪与依赖升级触发机制，不修改 Pillow 版本，不修改 `pyproject.toml` / `uv.lock`，不修改业务图片处理逻辑，不删除 PR #27 的临时缓解，不增加 `pip-audit` 豁免或修改 CI 门禁，不自动升级依赖，不自动创建/合并 PR，不创建 Tag/Release，不部署生产环境，不执行生产数据库迁移。

## 2. 执行前基线核验

| 项目 | 结果 |
|---|---|
| 执行时本地分支 | `docs/v0.35.3-release-readiness`（工作区干净） |
| 原始 `origin/main` SHA | `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10` |
| PR #27 合并提交 | `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`（已在 `main` 历史中） |
| `pyproject.toml` Pillow 约束 | `Pillow>=11` |
| `uv.lock` 当前 Pillow 版本 | `13.0.0` |
| 已有 Pillow 上游跟踪实现 | 无（仓库原先仅有 `.github/workflows/ci.yml` 与 `desktop-release.yml`；无 `scripts/security/`、`tests/security/` 或既有上游检查脚本/Workflow/文档） |
| 新建开发分支 | `chore/pillow-upstream-fix-monitor`，基于 `origin/main` `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10` |

## 3. 交付文件与提交

实现提交（本执行报告之前的代码/配置/跟踪文档提交）：

- 分支：`chore/pillow-upstream-fix-monitor`
- 提交 SHA：`8bb297701dbad9c921d6debf57996b930f927718`
- 提交信息：`chore(security): add Pillow upstream fix release monitor`
- 相对 main 统计：5 files changed, 1007 insertions(+)

文件变更清单：

| 文件 | 变更 |
|---|---|
| `scripts/security/check_pillow_upstream_fix.py` | 新增只读上游检查脚本（PyPI JSON、GitHub Release/Tag、Compare 祖先关系、fail-closed、JSON 输出） |
| `tests/security/test_pillow_upstream_fix_check.py` | 新增 14 个离线 mock/fixture 测试，覆盖 12 类要求场景及 CLI 输出/退出码 |
| `.github/workflows/pillow-upstream-monitor.yml` | 新增每周定时 + `workflow_dispatch` 检查 Workflow，最小权限、上传 artifact、写 Actions Summary |
| `artifacts/security/pillow_upstream_status.json` | 新增实时检查结果 JSON 报告 |
| `docs/development/v0.35.3/release-readiness/PILLOW_UPSTREAM_FIX_TRACKING.md` | 新增跟踪文档（枚举、当前结果、证据、临时缓解、pip-audit 状态、升级触发条件） |
| `docs/development/v0.35.3/release-readiness/PILLOW_UPSTREAM_MONITOR_EXECUTION_REPORT.md` | 本执行报告（同一分支后续文档提交；最终 PR HEAD SHA 以推送后的最终汇报为准） |

未修改：`pyproject.toml`、`uv.lock`、`bidcraft/**`、PR #27 临时缓解、原有 CI Workflow、历史安全审查报告。

## 4. 脚本检查结果

执行命令：

```bash
GITHUB_TOKEN="$(gh auth token)" .venv/bin/python scripts/security/check_pillow_upstream_fix.py --output artifacts/security/pillow_upstream_status.json
```

退出码：`0`（状态为已确认的未发布状态，非 UNKNOWN）。

输出摘要：

```text
verification_status=UPSTREAM_FIX_MERGED_NOT_RELEASED current=13.0.0 latest_pypi=13.0.0 release_tag=13.0.0 failure_reason=-
```

`artifacts/security/pillow_upstream_status.json` 关键字段：

| 字段 | 值 |
|---|---|
| `checked_at` | `2026-12-23T15:41:39Z` |
| `current_project_version` | `13.0.0` |
| `latest_pypi_version` | `13.0.0` |
| `candidate_release_version` | `13.0.0` |
| `release_tag` | `13.0.0` |
| `release_commit` | `293218ad059d994baf1777d882911bed6a49704a` |
| `upstream_fix_commit` | `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08` |
| `fix_commit_in_release_history` | `false` |
| `fix_commit_in_main` | `true` |
| `pypi_release_available` | `true` |
| `verification_status` | `UPSTREAM_FIX_MERGED_NOT_RELEASED` |
| `failure_reason` | `null` |

核验结论：上游修复已合并到 Pillow main，但 PyPI 与 GitHub 最新正式发行版本 `13.0.0` 不包含修复提交（`fix_commit_in_release_history=false`）；当前不能触发依赖升级，也不能宣称 CVE 已修复。

## 5. 专项测试结果

执行命令与结果：

```bash
.venv/bin/python -m pytest -q tests/security/test_pillow_upstream_fix_check.py
# 14 passed

.venv/bin/python -m pytest -q tests/security/test_pillow_upstream_fix_check.py \
  tests/test_pillow_cve_2026_137940.py tests/test_v0353_image_review_gate.py
# 30 passed

.venv/bin/ruff check bidcraft tests scripts
# All checks passed!
```

测试覆盖（全部 mock/fixture，无实时网络）：

1. 上游修复尚未合并 → `UPSTREAM_FIX_NOT_MERGED`；
2. 修复已合并但未正式 Release → `UPSTREAM_FIX_MERGED_NOT_RELEASED`；
3. 正式 Release 已发布但修复不在 Release 历史 → `OFFICIAL_RELEASE_CANDIDATE_FOUND`（非已修复）；
4. 正式 Release 且 Compare 证明修复属于 Release 历史（含 annotated tag 解析）→ `OFFICIAL_RELEASE_FIX_VERIFIED`；
5. PyPI 版本存在但 GitHub Tag 缺失（404）→ `UNKNOWN`；
6. GitHub API 超时 → `UNKNOWN`；
7. PyPI API 超时 → `UNKNOWN`；
8. GitHub API 403 限流 → `UNKNOWN`；
9. Release Tag 无法解析（非法 SHA）→ `UNKNOWN`；
10. 返回数据缺失/格式异常 → `UNKNOWN`；
11. 版本号高于 `13.0.0` 但缺少 `merge_base_commit` 或祖先不匹配 → `UNKNOWN`，不得判定修复完成；
12. Release 与 PyPI 版本不一致 → `UNKNOWN`；
13. CLI 写出 JSON 报告与退出码（有效状态 `0`，`UNKNOWN` 返回 `2`）验证。

## 6. Workflow 验证结果

`.github/workflows/pillow-upstream-monitor.yml` 完成静态校验：

- YAML 可正常解析，包含 `jobs.monitor`；
- 触发条件：`schedule`（每周一 `03:17 UTC`）+ `workflow_dispatch`；
- 权限：仅 `contents: read`，不使用个人 PAT 或业务密钥；
- 步骤：检出 → 安装 uv/Python → `uv sync --frozen --python 3.13 --extra dev` → 运行 `tests/security/test_pillow_upstream_fix_check.py` → 以 `GITHUB_TOKEN` 运行检查脚本 → 上传 `artifacts/security/pillow_upstream_status.json` → 写 Actions Summary → 检查结果为 `UNKNOWN` 或非 0 时失败（fail-closed）；
- 仅只读核验，不自动修改 `pyproject.toml` / `uv.lock`、不创建/合并 PR。

说明：由于本 Workflow 为新增文件且尚未合入默认分支，GitHub 侧定时/手动 Workflow 尚未实际触发；PR 创建后其 CI 不包含该新 Workflow 的远端运行结果。本地已等价执行 Workflow 中的测试与脚本命令并通过。远端首次执行（合并到默认分支后定时或手动触发）仍需在后续流程中记录。

## 7. pip-audit 实际结果

执行与 CI 相同的 Python 依赖审计命令：

```bash
uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/bc-requirements-pillow-monitor.txt
uvx --from pip-audit pip-audit -r /tmp/bc-requirements-pillow-monitor.txt --progress-spinner off
```

退出码：`1`（真实失败，未添加任何豁免）。

实际输出摘要：

```text
Found 2 known vulnerabilities in 2 packages
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
pypdf  7.1.0   CVE-2026-150312 7.2.0
```

- `pillow 13.0.0` 的 `CVE-2026-137940` 仍如实阻塞 `pip-audit`，与本次监控状态一致；
- 复查时 `pip-audit` 还报告 `pypdf 7.1.0` 的 `CVE-2026-150312`（修复版本 `7.2.0`，独立于本 Pillow 专项）。本专项未修改依赖，需由负责人另行评估；
- 未修改 `pip-audit` 命令、CI 配置或依赖锁文件。

## 8. 当前上游修复状态与升级触发条件

当前状态：`UPSTREAM_FIX_MERGED_NOT_RELEASED`

- 上游修复 PR #10641 / commit `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08` 已合并到 Pillow main；
- PyPI 最新正式版本仍为 `13.0.0`，GitHub 官方最新 Release 为 `13.0.0`，其 Release commit `293218ad059d994baf1777d882911bed6a49704a` 历史中不包含修复提交；
- 因此**不满足正式依赖升级触发条件**。

触发条件（全部满足才可启动独立升级专项）：官方正式 PyPI 版本存在且发行文件可用；对应 GitHub Release Tag 可解析到 commit；Compare API 证明修复提交是 Release commit 的祖先；PyPI 与 GitHub 版本一致；监控输出 `OFFICIAL_RELEASE_FIX_VERIFIED`。监控不会自动修改依赖或创建 PR。

## 9. 未解决风险与负责人决策事项

1. **Pillow CVE-2026-137940 未关闭**：上游尚无包含修复的正式发行版；`pip-audit` 保持失败；PR #27 仅为临时缓解，需负责人持续接受当前剩余风险。
2. **pypdf CVE-2026-150312**：本次 `pip-audit` 实际发现，修复版本 `7.2.0`；不在本专项范围内，未升级，需另行评估。
3. **Workflow 尚未远端实际运行**：新增 Workflow 需合入默认分支后由 schedule / `workflow_dispatch` 触发；当前仅完成本地脚本、离线测试与静态 YAML 校验。
4. **上游状态时效性**：`artifacts/security/pillow_upstream_status.json` 记录的是 `2026-12-23T15:41:39Z` 的实时检查结果；后续变化依赖每周监控刷新，不得以旧状态替代重新检查。

## 10. 最终判定

**PASS**（仅限“Pillow 上游正式修复版本跟踪与依赖升级触发机制”专项）：

- 脚本已实现并实时核验 PyPI/GitHub Release/Tag/Compare 祖先关系；
- 不凭版本号、Release Notes 或 main 分支已合并判定修复；
- 网络异常、限流、Tag 无法解析、数据缺失/不一致均 fail-closed 返回 `UNKNOWN`；
- 专项测试 14 passed，相关回归 30 passed，ruff 通过；
- 未修改 Pillow 版本、`pyproject.toml`、`uv.lock`、PR #27 缓解或 `pip-audit` 门禁；
- 未升级依赖、未创建或合并 PR、未创建 Tag/Release、未部署。

该 PASS **不代表 CVE-2026-137940 已关闭，也不代表 BidCraft v0.35.3 已达到正式发布准入条件**。只有上游正式发行版本确认包含 `f1d7ae1` 且完成独立依赖升级、漏洞复核和全量 CI 后，才可重新评估 R4。
