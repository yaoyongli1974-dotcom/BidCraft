# Pillow CVE-2026-137940 上游正式修复版本跟踪与升级触发机制

## 1. 目的与边界

本文档跟踪 Pillow 上游对 **CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9** 的正式修复发行状态，并在确认官方正式 Release 包含上游修复提交后，提示负责人启动独立的依赖升级专项。

本机制只做只读核验与状态记录：

- 不修改 Pillow 版本；
- 不修改 `pyproject.toml` 或 `uv.lock`；
- 不删除或弱化 PR #27 已合并的临时缓解；
- 不增加 `pip-audit` ignore / allowlist / 漏洞豁免；
- 不修改 CI 使 Pillow CVE 不再失败；
- 不自动创建依赖升级 PR，不自动合并 PR；
- 不创建 Tag / Release，不部署生产环境。

## 2. 漏洞与上游修复基线

| 项目 | 值 |
|---|---|
| CVE | `CVE-2026-137940` |
| GHSA | `GHSA-rr9w-vmjp-9cg9` |
| 官方公告 | https://github.com/advisories/GHSA-rr9w-vmjp-9cg9 |
| 受影响版本（公告） | Pillow `<= 13.0.0` |
| 公告 patched versions | `None`（截至本文件检查时） |
| 严重级别 | medium |
| 上游修复 PR | https://github.com/python-pillow/Pillow/pull/10641 |
| 上游修复提交 | `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08`（`f1d7ae1`） |
| 修复内容 | `src/_imagingmath.c` 中 `DIV_I` / `MOD_I` 的 `INT32_MIN / -1` 溢出问题，并含回归测试 |
| 上游合并状态 | 修复提交已进入 Pillow 上游主分支 `main` |
| 当前 PyPI 最新正式版 | `13.0.0` |
| 当前项目锁定版本 | `13.0.0`（`uv.lock` 与 `pyproject.toml`：`Pillow>=11`） |
| 正式发行包是否包含修复 | **否**。`13.0.0` 的 Release Tag 历史中不包含 `f1d7ae1` |

上游修复已合并到 Pillow main 分支，**不等于** PyPI 正式发行包已经修复；在公告更新 patched versions 或正式发行版本通过祖先关系核验之前，不得宣称 CVE 已修复。

## 3. 当前检查结果

最后检查时间：`2026-12-23T15:41:39Z`

核验方式：`scripts/security/check_pillow_upstream_fix.py` 实时查询 PyPI JSON、GitHub Release/Tag 与 GitHub Compare API，并将结果写入 `artifacts/security/pillow_upstream_status.json`。

| 字段 | 值 |
|---|---|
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

结论：上游修复已经合并到 Pillow main 分支，但 PyPI / GitHub 当前最新正式发行版本 `13.0.0` 不包含修复提交。当前不能触发依赖升级，也不能将 CVE 标记为已修复。

证据链接：

- 上游修复 PR：https://github.com/python-pillow/Pillow/pull/10641
- 上游修复提交：https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08
- Pillow Releases：https://github.com/python-pillow/Pillow/releases
- Pillow Tags：https://github.com/python-pillow/Pillow/tags
- 当前 PyPI 版本：https://pypi.org/project/pillow/13.0.0/
- 当前 GitHub Release：https://github.com/python-pillow/Pillow/releases/tag/13.0.0

## 4. 状态枚举与判定规则

脚本和本跟踪机制使用以下明确枚举；无法完成核验时返回 `UNKNOWN`（fail-closed）：

| 状态 | 含义 | 是否可触发依赖升级 |
|---|---|---|
| `UPSTREAM_FIX_NOT_MERGED` | 上游修复提交尚未合并到 Pillow main 分支，且现行正式 Release 不包含修复。 | 否 |
| `UPSTREAM_FIX_MERGED_NOT_RELEASED` | 修复提交已进入 Pillow main 分支，但当前官方正式 Release 不包含修复。 | 否 |
| `OFFICIAL_RELEASE_CANDIDATE_FOUND` | 发现高于受影响基线的官方正式 Release，但无法确认其历史包含修复提交（例如 compare 判定不在候选 Release 历史中）。 | 否；需人工核验 |
| `OFFICIAL_RELEASE_FIX_VERIFIED` | PyPI 正式版本文件存在、GitHub 官方 Release Tag 解析到 commit，且 Compare API 证明修复提交是该 Release commit 的祖先。 | 是；由负责人启动独立依赖升级专项 |
| `DEPENDENCY_UPGRADE_PENDING` | 已确认包含修复的正式发行存在，依赖升级专项待执行（由后续升级专项记录，本监控不自动写入此状态）。 | 升级专项执行中 |
| `DEPENDENCY_UPGRADE_VERIFIED` | 依赖升级专项已完成并通过安全审计、专项测试和完整 CI 验证（由后续升级专项记录）。 | 否；已升级 |
| `UNKNOWN` | API 失败、超时、限流、Tag 无法解析、数据缺失/格式异常、Release 与 PyPI 不一致或祖先关系无法确认。 | 否；必须保持 fail-closed |

脚本判定规则：

1. 查询 PyPI JSON，确认 `info.version` 对应的 `releases` 中存在可用的正式发行文件；
2. 查询 GitHub 官方最新 Release（拒绝 draft / prerelease），并要求其 tag 版本与 PyPI 最新版本一致；
3. 解析 Release Tag 指向的 commit（兼容 annotated tag）；无法解析时返回 `UNKNOWN`；
4. 通过 GitHub Compare API 核验 `f1d7ae1` 是否为 Release commit 的祖先，且 `merge_base_commit.sha` 必须等于修复提交；
5. 额外通过 Compare API 核验修复提交是否进入 Pillow `main`，用于区分“未合并”和“已合并未发布”；
6. 不依据版本号高于 `13.0.0`、Release Notes 文案或 main 分支已合并推断修复已发布；
7. 任一网络错误、API 限流、数据缺失或不一致均返回 `UNKNOWN`，不降级为任何通过/已修复状态。

## 5. 自动检查机制

- 脚本：`scripts/security/check_pillow_upstream_fix.py`
- 测试：`tests/security/test_pillow_upstream_fix_check.py`（固定 fixture / mock，不访问实时网络）
- Workflow：`.github/workflows/pillow-upstream-monitor.yml`
  - 每周一 `03:17 UTC` 定时执行；
  - 支持 `workflow_dispatch` 手动执行；
  - `permissions: contents: read`，不使用个人 PAT 或业务密钥；
  - 执行专项测试与检查脚本；
  - 上传 `artifacts/security/pillow_upstream_status.json` 为 Actions Artifact；
  - 在 Actions Summary 展示状态、证据链接和后续动作提示。
- 结果产物：`artifacts/security/pillow_upstream_status.json`

Workflow 行为：

- `UPSTREAM_FIX_NOT_MERGED` / `UPSTREAM_FIX_MERGED_NOT_RELEASED`：检查正常完成，记录未发布状态；不创建 PR、不改依赖、不改 `pip-audit` 结果；
- `OFFICIAL_RELEASE_FIX_VERIFIED`：Summary 明确提示负责人启动独立依赖升级专项，保留证据；不自动升级依赖、不自动创建或合并 PR；
- `UNKNOWN` / 检查失败：Workflow 失败并保留错误原因，不得视为安全。

## 6. 临时缓解与 pip-audit 当前状态

- PR #27 已合并到 `main`（merge commit `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`），临时缓解继续有效：替换图片格式白名单（PNG/JPEG/GIF/BMP/WEBP）、模式白名单（排除 `I`/`F`）、像素上限、AST 生产调用检查与隔离子进程 PoC 测试。
- 当前 `pip-audit` 仍如实失败：`pillow 13.0.0` 命中 `CVE-2026-137940`，固定版本为空；未添加任何 ignore/allowlist。
- 2026-12-23 本地执行与 CI 相同的依赖审计命令时还观察到 `pypdf 7.1.0` 命中 `CVE-2026-150312`（修复版本 `7.2.0`，独立于本 Pillow 专项）。该项未在本监控任务中修改依赖，需由负责人另行评估处理。
- 当前 main CI 因上述依赖审计失败而保持非全绿：这是预期且真实的门禁失败，不得通过豁免或修改门禁消除。

## 7. 依赖升级触发条件

只有在以下条件全部满足后，才允许由负责人启动独立的依赖升级专项：

1. Pillow 官方发布新的正式 PyPI 版本（非 yanked，发行文件可用）；
2. 对应 GitHub 官方 Release Tag 存在且可解析到 commit；
3. Compare API 证明修复提交 `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08` 是该 Release commit 的祖先；
4. PyPI 版本与 GitHub Release 版本一致；
5. 监控输出 `OFFICIAL_RELEASE_FIX_VERIFIED` 并保留证据链接。

升级专项仍需独立完成：依赖声明与 `uv.lock` 更新、Pillow CVE 回归与图片流程测试、`pip-audit` 复核、完整 CI、镜像扫描和发布准入复审。监控任务本身不会自动执行这些操作。

## 8. 最后检查记录

- 2026-12-23：首次运行 `scripts/security/check_pillow_upstream_fix.py`，结果 `UPSTREAM_FIX_MERGED_NOT_RELEASED`；PyPI 最新 `13.0.0` 不含修复，Pillow main 含修复；`pip-audit` 仍失败（`pillow 13.0.0 CVE-2026-137940`，另有 `pypdf 7.1.0 CVE-2026-150312` 待另行评估）；`pyproject.toml`/`uv.lock` 未修改。
