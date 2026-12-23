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

---

## 11. PR #28 补强记录（Release 最终源码与 PyPI sdist 一致性验证）

本节为后续独立补强记录，保留上文 2026-12-23 原始检查记录，不覆盖此前结论。

### 11.1 基线与提交

- 原始 main SHA：`3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`
- PR #28：https://github.com/yaoyongli1974-dotcom/BidCraft/pull/28
- PR #28 补强前 HEAD：`ca13738590dbb77528c0b9a6b76a128317e7dbda`
- 补强实现提交：`a7d8a7405a43f34b1dcee35ebb657dec1b0f12b1`
- 补强分支：`chore/pillow-upstream-fix-monitor`（同一分支追加提交，未重写历史、未 force push）
- 本记录作为同一分支后续文档提交追加；最终分支 HEAD 以推送后的最终汇报及 PR #28 最新 HEAD 为准。

修改文件：

- `scripts/security/check_pillow_upstream_fix.py`
- `tests/security/test_pillow_upstream_fix_check.py`
- `.github/workflows/pillow-upstream-monitor.yml`
- `artifacts/security/pillow_upstream_status.json`
- `docs/development/v0.35.3/release-readiness/PILLOW_UPSTREAM_FIX_TRACKING.md`
- `docs/development/v0.35.3/release-readiness/PILLOW_UPSTREAM_MONITOR_EXECUTION_REPORT.md`（本节）

未修改：`pyproject.toml`、`uv.lock`、Pillow/pypdf 依赖、PR #27 临时缓解、`pip-audit` 门禁、既有 CI 安全门禁。

### 11.2 Release 最终源码验证（T1）

`verify_release_source_fix(source)` 对 `src/_imagingmath.c` 执行结构化校验：

- 去除 C 注释并拼接续行，防止注释中修复文本误判；
- 要求 `DIV_I`、`MOD_I` 宏定义各恰好出现一次；
- 将参数重命名为占位符后，严格匹配上游修复的 INT32_MIN 边界结构：
  - `DIV_I`: `v2 == 0 → 0`，且 `v2 == -1 && v1 == INT32_MIN → INT32_MIN`；
  - `MOD_I`: `v2 == 0 || v2 == -1 → 0`；
- 要求 `BINOP(div_I, DIV_I, INT32)` 与 `BINOP(mod_I, MOD_I, INT32)` 注册存在于生产源码；
- Release commit 通过 `GET /commits/{sha}` 核对响应 SHA 必须等于预期 release commit；
- 通过 Contents API `?ref=<release_commit>` 获取文件，校验 `path=src/_imagingmath.c`、`type=file`、`encoding=base64`、blob SHA，并解码验证 UTF-8；
- API 404、commit SHA 不一致、base64/UTF-8 异常、路径/类型/编码异常均 fail-closed 返回 `UNKNOWN`。

实时检查结果（`2026-12-23T16:04:49Z`）：

- Release commit：`293218ad059d994baf1777d882911bed6a49704a`
- `release_source_sha256`：`ec159e5f604c49120db05879aecb50bf18e69a9ec71e1d765fb2315cfe5712a9`
- `release_source_fix_verified`：`false`
- `release_source_verification_reason`：`DIV_I INT32_MIN/-1 boundary guard missing or does not match upstream fix`

### 11.3 PyPI 发行产物一致性验证（T2）

- 校验 PyPI JSON 中全部 sdist / wheel 文件元数据：filename、SHA256、HTTPS URL、上传时间、yanked；
- 要求恰好一个 sdist，且非 yanked、SHA256 合法；
- 下载官方 sdist 并核对实际 SHA256 与 PyPI JSON 元数据一致；
- 安全读取 `.tar.gz`（不落盘、不执行 `setup.py` 或包内任意代码）：
  - 拒绝绝对路径、`../` 穿越、反斜杠/盘符路径；
  - 拒绝符号链接/硬链接及特殊文件；
  - 要求 sdist 根目录与 `pillow-<version>` 一致；
  - 限制压缩包 ≤128MB、成员数 ≤5000、单文件 ≤20MB、总解压大小 ≤200MB；
  - 仅在内存中读取目标 `src/_imagingmath.c` 并做相同语义验证；
  - wheel 仅记录为补充证据，不作为源码一致性依据。

实时检查结果：

- `pypi_sdist_filename`：`pillow-13.0.0.tar.gz`
- `pypi_sdist_sha256_expected`：`cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510`
- `pypi_sdist_sha256_actual`：`cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510`（一致）
- `pypi_sdist_source_fix_verified`：`false`
- `pypi_sdist_verification_reason`：`DIV_I INT32_MIN/-1 boundary guard missing or does not match upstream fix`
- `distribution_verification_status`：`SDIST_SOURCE_FIX_NOT_VERIFIED`
- `pypi_wheel_files`：82 个 wheel 元数据已记录

### 11.4 状态模型扩展（T3）

新增状态并保留既有语义：

- `RELEASE_SOURCE_FIX_VERIFIED`：祖先关系成立且 Release 最终生产源码保留修复，但 PyPI sdist 无法证明一致（缺失/yanked/哈希/归档/源码失败）→ 人工核验，不自动升级；
- `PYPI_SDIST_FIX_VERIFIED`：祖先关系成立且 sdist 哈希/源码通过，但 Release 最终源码未通过核验 → 人工核验，不自动升级；
- `OFFICIAL_RELEASE_FIX_VERIFIED`：必须同时满足祖先关系、Release 最终源码语义、PyPI 版本一致、sdist 哈希一致、sdist 生产源码语义一致；
- `UNKNOWN`：任一条件无法核验或祖先成立但两层源码均未通过，fail-closed；
- `manual_review_required` 明确标识人工核验状态；当前 `UPSTREAM_FIX_MERGED_NOT_RELEASED` 为 `false`。

### 11.5 扩展自动化测试结果（T4）

执行命令：

```bash
.venv/bin/python -m pytest -q tests/security/test_pillow_upstream_fix_check.py
# 35 passed

.venv/bin/python -m pytest -q tests/security/test_pillow_upstream_fix_check.py \
  tests/test_pillow_cve_2026_137940.py tests/test_v0353_image_review_gate.py
# 51 passed

.venv/bin/ruff check bidcraft tests scripts
# All checks passed!
```

新增覆盖：

- Release 源码：正确修复；祖先成立但源码回退（拒绝）；仅注释（拒绝）；仅测试文件含修复（拒绝）；DIV_I 已修复 MOD_I 未修复（拒绝）；MOD_I 已修复 DIV_I 未修复（拒绝）；Contents API 404；release commit SHA 不一致；base64/内容格式异常；
- PyPI sdist：哈希一致 + 源码修复通过 (`OFFICIAL_RELEASE_FIX_VERIFIED`)；哈希不一致阻断；sdist 源码不含修复；sdist 缺失目标文件；sdist 不存在；sdist yanked；Release 与 PyPI 版本不一致；路径穿越；符号链接逃逸；成员数超限；解压总大小超限；下载超时；GitHub API 403 限流；PyPI 文件元数据缺失；
- 原有 14 项上游监控测试全部保留并适配新验证层，无回归；
- Pillow CVE 临时缓解测试与图片人工复核门禁测试无回归（联合共 51 passed）。

### 11.6 JSON 报告与 Actions Summary（T5）

`artifacts/security/pillow_upstream_status.json` 新增字段：

- `release_source_sha256`、`release_source_fix_verified`、`release_source_verification_reason`
- `pypi_sdist_filename`、`pypi_sdist_sha256_expected`、`pypi_sdist_sha256_actual`
- `pypi_sdist_source_fix_verified`、`pypi_sdist_verification_reason`
- `pypi_wheel_files`
- `distribution_verification_status`、`manual_review_required`
- 额外保留 `fix_commit_in_main`、`recommended_action` 与完整证据链接

Workflow 保持每周一 `03:17 UTC` 定时 + `workflow_dispatch`、`permissions: contents: read`、不上传敏感内容、不修改依赖；Summary 分别展示 Release 生产源码验证与 PyPI sdist 验证结果，对中间/UNKNOWN 状态显示 `MANUAL REVIEW REQUIRED`，仅 `OFFICIAL_RELEASE_FIX_VERIFIED` 提示负责人启动依赖升级专项。

### 11.7 pip-audit 实际输出（补强后复跑）

执行命令：

```bash
uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/bc-requirements-pillow-monitor2.txt
uvx --from pip-audit pip-audit -r /tmp/bc-requirements-pillow-monitor2.txt --progress-spinner off
```

退出码：`1`（真实失败，未加豁免）

```text
Found 2 known vulnerabilities in 2 packages
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
pypdf  7.1.0   CVE-2026-150312 7.2.0
```

### 11.8 当前 Pillow 状态与升级触发条件

- 当前 `verification_status`：`UPSTREAM_FIX_MERGED_NOT_RELEASED`
- 修复提交 `f1d7ae1` 已进入 Pillow main，但现行正式发行 `13.0.0` 不满足祖先关系、Release 最终源码与 sdist 源码验证；
- **不满足正式依赖升级触发条件**；不得自动升级依赖；不得将 CVE 标记为已修复。

### 11.9 独立风险提示：pypdf CVE-2026-150312（T6）

- 漏洞编号：`CVE-2026-150312`
- 当前锁定版本：`pypdf 7.1.0`（`uv.lock` 未改动）
- `pip-audit` 证据：上述复跑退出码 `1`，报告 `pypdf 7.1.0 CVE-2026-150312`，修复版本线索 `7.2.0`
- 状态：尚待独立评估与独立修复专项；本次不升级 pypdf、不夹带 pypdf 代码，不得与 Pillow CVE-2026-137940 混为同一修复事项，也不得忽略该漏洞。
- “安全门禁保持真实”：两个已知漏洞均继续使 `pip-audit` 失败。

### 11.10 补强后结论

- **CONDITIONAL PASS**：两层发行证据核验逻辑与安全解压、误判防护测试通过；但上游尚无包含修复的正式发行，当前实时检查保持 `UPSTREAM_FIX_MERGED_NOT_RELEASED`；若未来出现候选 Release 但 sdist 无法证明一致，状态机将返回 `RELEASE_SOURCE_FIX_VERIFIED` / `UNKNOWN` 并标记人工核验，不会误报 `OFFICIAL_RELEASE_FIX_VERIFIED`；
- PR #28 保持 `OPEN`，等待独立审查与负责人授权；
- 未合并、未创建 Tag/Release、未修改依赖、未改变 Pillow CVE 未关闭事实，也未改变 v0.35.3 正式发布准入 `BLOCKED` 的结论。
