# Pillow CVE-2026-137940 上游正式修复版本跟踪与升级触发机制

## 1. 目的与边界

本文档跟踪 Pillow 上游对 **CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9** 的正式修复发行状态，并在确认官方正式 Release 的最终源码与 PyPI 正式发行产物都保留修复语义后，提示负责人启动独立的依赖升级专项。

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
| 修复内容 | `src/_imagingmath.c` 中 `DIV_I` / `MOD_I` 的 `INT32_MIN / -1` 与 `INT32_MIN % -1` 溢出问题，并含回归测试 |
| 上游合并状态 | 修复提交已进入 Pillow 上游主分支 `main` |
| 当前 PyPI 最新正式版 | `13.0.0` |
| 当前项目锁定版本 | `13.0.0`（`uv.lock` 与 `pyproject.toml`：`Pillow>=11`） |
| 正式发行包是否包含修复 | **否**。Release 最终源码与 PyPI sdist 源码均未包含修复 |

上游修复已合并到 Pillow main 分支，**不等于** PyPI 正式发行包已经修复；在公告更新 patched versions 或正式发行版本同时通过祖先关系、Release 最终源码与 PyPI sdist 源码核验之前，不得宣称 CVE 已修复。

## 3. 核验层次（T1 / T2 补强）

正式修复判定不能只看提交历史或版本号，必须依次通过以下层次：

### 3.1 Release 与祖先关系

1. 查询 PyPI JSON 确认 `info.version` 与发行文件元数据；
2. 查询 GitHub 官方最新 Release（拒绝 draft / prerelease）；
3. 确认 Release tag 版本与 PyPI 最新版本一致；
4. 解析 Release Tag 指向的 commit（兼容 annotated tag）；
5. 通过 GitHub Compare API 核验 `f1d7ae1` 是否为 Release commit 的祖先，且 `merge_base_commit.sha` 必须等于修复提交；
6. 通过 Compare API 核验修复提交是否进入 Pillow `main`，区分“未合并”和“已合并未发布”。

### 3.2 Release 最终源码语义验证（T1）

1. 获取 Release Tag 对应准确 commit SHA（`GET /commits/{sha}`），返回 SHA 必须与预期一致；
2. 使用 GitHub Contents API `?ref=<release_commit>` 获取该 commit 下的 `src/_imagingmath.c`，校验路径、文件类型、编码与 blob SHA；
3. 去除 C 注释、拼接续行后解析 `DIV_I` 与 `MOD_I` 宏定义及 `BINOP(div_I, DIV_I, INT32)` / `BINOP(mod_I, MOD_I, INT32)` 注册；
4. 校验 `DIV_I` 含 `v2 == 0` 保护及 `v2 == -1 && v1 == INT32_MIN → INT32_MIN` 边界，`MOD_I` 含 `v2 == 0 || v2 == -1 → 0` 保护；
5. 注释中的修复文本、仅测试文件包含修复、宏未注册、宏被回退、内容格式异常均不得通过；
6. 源码 API 404、commit SHA 不一致、编码/base64/UTF-8 异常等按 fail-closed 返回 `UNKNOWN`。

### 3.3 PyPI 发行产物一致性验证（T2）

1. 核对 PyPI `releases[version]` 中 `sdist` 与全部 `bdist_wheel` 文件元数据：文件名、SHA256、HTTPS URL、上传时间、yanked 状态；
2. 必须存在且仅存在一个非 yanked sdist；SHA256 必须为合法 64 位十六进制；
3. 下载 sdist 后计算实际 SHA256，与 PyPI JSON 元数据一致才允许继续；
4. 安全读取 `.tar.gz`：拒绝绝对路径、`../` 路径穿越、Windows/反斜杠路径、符号链接/硬链接、特殊文件、根目录与 `pillow-<version>` 不匹配、成员数超过 5000、单文件超过 20MB、总解压大小超过 200MB、压缩包超过 128MB；
5. 只在内存中读取目标 `pillow-<version>/src/_imagingmath.c`（不执行 `setup.py` 或任何包内代码）；
6. 对 sdist 中的生产源码执行与 T1 相同的 `DIV_I` / `MOD_I` 语义验证；
7. wheel 仅记录为补充证据；没有可信构建来源证明时，不因 wheel 版本号一致就认定源码一致。

## 4. 当前检查结果

最后检查时间：`2026-12-23T16:04:49Z`

核验方式：`scripts/security/check_pillow_upstream_fix.py` 实时查询 PyPI JSON、GitHub Release/Tag/Compare/Contents API，并下载 PyPI sdist 验证 SHA256 与源码；结果写入 `artifacts/security/pillow_upstream_status.json`。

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
| `release_source_sha256` | `ec159e5f604c49120db05879aecb50bf18e69a9ec71e1d765fb2315cfe5712a9` |
| `release_source_fix_verified` | `false` |
| `release_source_verification_reason` | `DIV_I INT32_MIN/-1 boundary guard missing or does not match upstream fix` |
| `pypi_sdist_filename` | `pillow-13.0.0.tar.gz` |
| `pypi_sdist_sha256_expected` | `cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510` |
| `pypi_sdist_sha256_actual` | `cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510` |
| `pypi_sdist_source_fix_verified` | `false` |
| `distribution_verification_status` | `SDIST_SOURCE_FIX_NOT_VERIFIED` |
| `manual_review_required` | `false` |
| `verification_status` | `UPSTREAM_FIX_MERGED_NOT_RELEASED` |

结论：上游修复已经合并到 Pillow main 分支，但 PyPI / GitHub 当前最新正式发行版本 `13.0.0` 的 Release 最终源码与 PyPI 官方 sdist 源码均不包含修复语义。当前不能触发依赖升级，也不能将 CVE 标记为已修复。

## 5. 状态枚举与判定规则

脚本和本跟踪机制使用以下明确枚举；无法完成核验时返回 `UNKNOWN`（fail-closed）：

| 状态 | 含义 | 人工核验 | 是否可触发依赖升级 |
|---|---|---|---|
| `UPSTREAM_FIX_NOT_MERGED` | 上游修复提交尚未合并到 Pillow main 分支，且现行正式 Release 不包含修复。 | 否 | 否 |
| `UPSTREAM_FIX_MERGED_NOT_RELEASED` | 修复提交已进入 Pillow main 分支，但当前官方正式 Release 不包含修复。 | 否 | 否 |
| `OFFICIAL_RELEASE_CANDIDATE_FOUND` | 发现高于受影响基线的官方正式 Release，但祖先关系或 Release/SDIST 源码核验未完整通过。 | 是 | 否 |
| `RELEASE_SOURCE_FIX_VERIFIED` | 祖先关系成立且 Release 最终生产源码保留修复语义，但 PyPI sdist 缺失、yanked、哈希不一致、解压失败或源码未保留修复。 | 是 | 否 |
| `PYPI_SDIST_FIX_VERIFIED` | 祖先关系成立且 PyPI sdist 哈希与生产源码修复语义通过，但 Release 最终源码未通过核验。 | 是 | 否 |
| `OFFICIAL_RELEASE_FIX_VERIFIED` | 同时满足：修复提交属于 Release 历史；Release 最终生产源码保留修复语义；PyPI 版本存在且与 GitHub Release 一致；sdist SHA256 验证通过；sdist 生产源码保留相同修复语义；关键证据可追溯。 | 否 | 是；由负责人启动独立依赖升级专项 |
| `DEPENDENCY_UPGRADE_PENDING` | 已确认包含修复的正式发行存在，依赖升级专项待执行（由后续升级专项记录，本监控不自动写入）。 | 由升级专项决定 | 升级专项执行中 |
| `DEPENDENCY_UPGRADE_VERIFIED` | 依赖升级专项已完成并通过安全审计、专项测试和完整 CI 验证（由后续升级专项记录）。 | 由升级专项决定 | 否；已升级 |
| `UNKNOWN` | API 失败、超时、限流、Tag 无法解析、commit/内容不一致、数据缺失/格式异常、Release 与 PyPI 不一致、祖先关系成立但生产源码核验失败等 fail-closed 情形。 | 是 | 否 |

判定顺序（固定）：

1. 任一 API/数据/哈希/归档/格式 fail-closed 条件触发 → `UNKNOWN`（或明确的 `SDIST_*` / `METADATA_INVALID` 分布状态）。
2. 修复提交不是 Release 祖先：
   - 正式版本高于 `13.0.0` → `OFFICIAL_RELEASE_CANDIDATE_FOUND`（人工核验）；
   - 修复已在 main 或未合并 → `UPSTREAM_FIX_MERGED_NOT_RELEASED` / `UPSTREAM_FIX_NOT_MERGED`。
3. 修复提交是 Release 祖先：
   - Release 源码验证通过 + sdist 哈希/源码验证通过 → `OFFICIAL_RELEASE_FIX_VERIFIED`；
   - Release 源码通过 + sdist 未通过/不可核验 → `RELEASE_SOURCE_FIX_VERIFIED`（人工核验，不自动升级）；
   - Release 源码未通过 + sdist 通过 → `PYPI_SDIST_FIX_VERIFIED`（人工核验，不自动升级）；
   - 两者均未通过 → `UNKNOWN`。

`OFFICIAL_RELEASE_FIX_VERIFIED` 是唯一可提示负责人启动依赖升级专项的状态；其他未完整核验状态只显示 `MANUAL REVIEW REQUIRED`。

## 6. 自动检查机制

- 脚本：`scripts/security/check_pillow_upstream_fix.py`
- 测试：`tests/security/test_pillow_upstream_fix_check.py`（固定 fixture / mock / 本地构造 tar.gz，不访问实时网络）
- Workflow：`.github/workflows/pillow-upstream-monitor.yml`
  - 每周一 `03:17 UTC` 定时执行；
  - 支持 `workflow_dispatch` 手动执行；
  - `permissions: contents: read`，不使用个人 PAT 或业务密钥；
  - 执行专项测试与检查脚本；
  - 上传 `artifacts/security/pillow_upstream_status.json` 为 Actions Artifact；
  - 在 Actions Summary 分别展示 Release 最终源码验证与 PyPI sdist 验证，并明确显示 `UNKNOWN` / `MANUAL REVIEW REQUIRED`；
  - 不自动创建 PR、不自动升级依赖。
- 结果产物：`artifacts/security/pillow_upstream_status.json`

Workflow 行为：

- `UPSTREAM_FIX_NOT_MERGED` / `UPSTREAM_FIX_MERGED_NOT_RELEASED`：检查正常完成，记录未发布状态；不创建 PR、不改依赖、不改 `pip-audit` 结果；
- `OFFICIAL_RELEASE_FIX_VERIFIED`：Summary 明确提示负责人启动独立依赖升级专项，保留证据；不自动升级依赖、不自动创建或合并 PR；
- `RELEASE_SOURCE_FIX_VERIFIED` / `PYPI_SDIST_FIX_VERIFIED` / `OFFICIAL_RELEASE_CANDIDATE_FOUND`：Summary 明确显示 `MANUAL REVIEW REQUIRED`，不触发自动升级；
- `UNKNOWN` / 检查失败：Workflow 失败并保留错误原因，不得视为安全。

## 7. 临时缓解与 pip-audit 当前状态

- PR #27 已合并到 `main`（merge commit `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`），临时缓解继续有效：替换图片格式白名单（PNG/JPEG/GIF/BMP/WEBP）、模式白名单（排除 `I`/`F`）、像素上限、AST 生产调用检查与隔离子进程 PoC 测试。
- 当前 `pip-audit` 仍如实失败：`pillow 13.0.0` 命中 `CVE-2026-137940`，固定版本为空；未添加任何 ignore/allowlist。
- 2026-12-23 本地执行与 CI 相同的依赖审计命令时还观察到 `pypdf 7.1.0` 命中 `CVE-2026-150312`（修复版本 `7.2.0`，独立于本 Pillow 专项）。该项未在本监控任务中修改依赖，需由负责人另行评估处理。
- 当前 main CI 因上述依赖审计失败而保持非全绿：这是预期且真实的门禁失败，不得通过豁免或修改门禁消除。

## 8. 依赖升级触发条件

只有在以下条件全部满足后，才允许由负责人启动独立的依赖升级专项：

1. Pillow 官方发布新的正式 PyPI 版本（非 yanked，发行文件可用）；
2. 对应 GitHub 官方 Release Tag 存在且可解析到 commit；
3. Compare API 证明修复提交 `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08` 是该 Release commit 的祖先；
4. PyPI 版本与 GitHub Release 版本一致；
5. Release 最终生产源码 `src/_imagingmath.c` 保留 `DIV_I` / `MOD_I` 修复语义；
6. PyPI 官方 sdist 可下载、SHA256 与 PyPI JSON 一致，且 sdist 中生产源码保留相同修复语义；
7. 监控输出 `OFFICIAL_RELEASE_FIX_VERIFIED` 并保留证据链接。

升级专项仍需独立完成：依赖声明与 `uv.lock` 更新、Pillow CVE 回归与图片流程测试、`pip-audit` 复核、完整 CI、镜像扫描和发布准入复审。监控任务本身不会自动执行这些操作。

## 9. 人工核验边界

- 若状态为 `RELEASE_SOURCE_FIX_VERIFIED` / `PYPI_SDIST_FIX_VERIFIED` / `OFFICIAL_RELEASE_CANDIDATE_FOUND` / `UNKNOWN`，负责人必须人工检查 `release_source_verification_reason`、`pypi_sdist_verification_reason`、`distribution_verification_status` 与证据链接；
- 人工核验不得仅凭 Release Notes、版本号、wheel 文件名或单一来源就宣布修复；
- 任何未取得可信来源证明的发行产物都必须保留不确定状态；
- 监控系统宁可暂时无法确认，也不能错误宣布一个存在真实漏洞的正式发行包已经修复。

## 10. 最后检查记录

- 2026-12-23（首次）：`scripts/security/check_pillow_upstream_fix.py` 状态 `UPSTREAM_FIX_MERGED_NOT_RELEASED`；PyPI 最新 `13.0.0` 不含修复，Pillow main 含修复。
- 2026-12-23（T1/T2 补强后）：Release 最终源码校验失败（`DIV_I` guard 缺失），PyPI sdist SHA256 一致（`cdcd1ba2...`）但 sdist 源码校验失败；`distribution_verification_status=SDIST_SOURCE_FIX_NOT_VERIFIED`；状态保持 `UPSTREAM_FIX_MERGED_NOT_RELEASED`，`manual_review_required=false`。`pip-audit` 仍失败（`pillow 13.0.0 CVE-2026-137940`；另见执行报告 pypdf 独立风险）；`pyproject.toml`/`uv.lock` 未修改。
