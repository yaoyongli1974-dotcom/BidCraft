# pypdf CVE-2026-150312 安全修复专项报告

## 1. 基线与变更范围

| 项目 | 值 |
|---|---|
| 原始 `main` SHA | `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10` |
| 开发分支 | `security/pypdf-cve-2026-150312-fix` |
| 依赖变更 | `pypdf`: `7.1.0` → `7.2.0` |
| 原始 Pillow | `13.0.0`（未修改；CVE-2026-137940 仍由既有监控与临时缓解独立跟踪） |
| 原始 pypdf | `7.1.0`（受影响，CVE-2026-150312） |

本专项修改严格限定在依赖声明/锁文件、PDF 解析安全边界、专项测试与报告；未修改 Pillow、未修改 PR #28、未修改其他业务模块、未修改 CI 安全门禁、未增加漏洞豁免、未创建/合并其他 PR、未创建 Tag/Release、未执行生产部署/数据库迁移。

## 2. 官方修复版本核验

详见 `PYPDF_CVE_2026_150312_VERIFICATION.md`（T1 PASS）：

- 公告：`CVE-2026-150312` / `GHSA-vxwm-8m4v-3m2w`（GitHub severity **high**；`pypdf < 7.2.0` 受影响）。
- 修复版本：`7.2.0`（官方正式稳定 Release，非 draft/prerelease，未 yanked）。
- 修复提交：`1aa10eccead290884dde46849bead23ed0fdee2a`，与 GitHub Release Tag `7.2.0` 指向 commit 完全一致（Compare `identical`）。
- PyPI `7.2.0` sdist：`pypdf-7.2.0.tar.gz`，SHA256 `b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110`（与 PyPI JSON/uv.lock/实际下载一致）。
- 采用 `7.2.0` 而不是更高版本 `7.4.2`：遵循任务书“已知修复版本线索 7.2.0”与最小变更原则；`7.2.0` 是官方公告首个 patched 版本且仍可正常获取、未被 yanked。

## 3. 依赖升级变更

### 3.1 `pyproject.toml`

```diff
-  "pypdf>=4.2",
+  "pypdf==7.2.0",
```

明确版本约束，不使用无边界范围。

### 3.2 `uv.lock`

通过 `uv lock --upgrade-package pypdf` 重新生成，`uv lock --check` 通过。仅 pypdf 及其元数据变化，未升级任何其他无关依赖：

- package `pypdf`: `7.1.0` → `7.2.0`
- requires-dist specifier `>=4.2` → `==7.2.0`
- sdist: `pypdf-7.2.0.tar.gz`，SHA256 `b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110`，size `7253070`，upload-time `2026-11-26T15:38:53.825Z`
- wheel: `pypdf-7.2.0-py3-none-any.whl`，SHA256 `5edb9b033dd55cecead9303370e6854c1a3b979669bde1c46024cde0228405b1`，size `428449`，upload-time `2026-11-26T15:38:52.262Z`

实际运行环境执行 `uv sync --frozen --extra dev --extra api --extra postgres` 后 `pypdf.__version__ == "7.2.0"`，与锁文件一致。

## 4. PDF 调用链审查结果

详见 `PYPDF_PDF_SECURITY_REVIEW.md`，核心结论：

- 生产代码对 pypdf 的直接使用集中在 `bidcraft/parsing/loader.py::_extract_pdf_core`：`PdfReader(str(path))`、`reader.pages`、`page.extract_text()`；无生产 `PdfWriter`/`PdfMerger`/加密解密/旋转/拆分入口。
- 真实 PDF 入口包括：招标文件上传 `POST /projects/{ref}/sources`、重解析 `POST /projects/{ref}/parse`、个人知识库上传 + `kb_reindex` 后台 Job、证书识别 PDF、本地校准/评估工具、交付质检 PDF（`pdfplumber`，不直接调用 pypdf）。
- 漏洞路径在原实现下对不可信上传 PDF 可达；因此不能仅凭“未调用某 API”忽略 CVE，已升级到官方修复版。
- 未发现用户可控路径直接拼接进入 pypdf 或跨租户文件路径读取；权限仍由项目/企业/用户鉴权与目录根校验控制。

## 5. 安全整改文件及函数清单

| 文件 | 函数 / 修改 | 目的 |
|---|---|---|
| `pyproject.toml` | `pypdf==7.2.0` | 固定官方修复版本 |
| `uv.lock` | pypdf 7.2.0 + 新哈希 | 可复现锁定依赖 |
| `bidcraft/config.py` | `DEFAULT_MAX_PDF_UPLOAD_BYTES=50MB`、`DEFAULT_PDF_MAX_PAGES=2000`、`DEFAULT_PDF_PARSE_TIMEOUT=30s`；`Settings.max_pdf_upload_bytes` / `pdf_max_pages` / `pdf_parse_timeout` + `__post_init__` 钳制 | 可配置 PDF 安全边界 |
| `bidcraft/parsing/loader.py` | `PdfParseError` / `PdfParseTimeout` / `_guard_pdf_input` | 拒绝空文件、超过 PDF 大小上限、前 1024 字节不含 `%PDF-` 的伪装/损坏文件 |
| `bidcraft/parsing/loader.py` | `_extract_pdf_core` / `_run_pdf_worker` / `_pdf_worker_entry` | 在隔离子进程执行 pypdf/pdfplumber 解析，`subprocess.run(timeout=...)` 超时终止；限制最大页数并输出 `pdf_total_pages`/`pdf_pages_truncated`；异常安全落 `pdf_error`，不拖垮主进程 |
| `bidcraft/parsing/loader.py` | `_read_pdf` | 解析前先 `_guard_pdf_input`；保留 MinerU 回退与 OCR 失败记录；不把超时/非法输入标记为成功 |
| `bidcraft/evaluation/delivery_quality.py` | `_PdfDocument.__init__` | 调用 `_guard_pdf_input`；限制 `pdf_max_pages`（`limit+1` 探测，超限 `DeliveryQaError(422)`）；初始化异常时关闭 pdfplumber 资源 |
| `bidcraft/evaluation/delivery_quality.py` | `build_delivery_report` | 解析异常响应脱敏为稳定 422 文案，原始异常仅写服务端日志，避免向 API 泄露内部路径/堆栈/原文 |
| `tests/test_pypdf_dependency_security.py` | 4 个离线测试 | 锁文件/安装版本/无 pip-audit 豁免证据 |
| `tests/test_pdf_security.py` | 14 个本地样本测试 | 覆盖 T5 中 PDF 正常功能、安全边界、异常/超时/页数/大小/上传清理/跨租户隔离等 |

## 6. 测试执行结果

### 6.1 基线（改动前）

```bash
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_pdf.py tests/test_ocr.py tests/test_mineru.py tests/test_batch6_gaps.py \
  tests/test_calibrate.py tests/test_v030_stage5_limits.py tests/test_delivery_quality.py \
  tests/test_delivery_quality_api.py tests/test_delivery_quality_gate.py \
  tests/test_final_delivery_format_policy.py tests/test_v0353_delivery_binding.py \
  tests/test_v0340_file_integrity.py tests/test_extract.py
# 基线结果：107 passed, 1 warning（log: /tmp/opencode/pypdf_baseline_pdf_tests.log）
```

### 6.2 新增专项测试

```bash
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_pypdf_dependency_security.py tests/test_pdf_security.py
# 18 passed, 1 warning in 2.79s
```

覆盖矩阵：

| 类别 | 测试覆盖 |
|---|---|
| 依赖验证 | pypdf 锁文件 `7.2.0`、实际安装 `7.2.0`、pyproject 明确 pin、演练/CI 无 `--ignore-vuln`/CVE 豁免 |
| PDF 正常功能 | 多页文本提取、空白页、中文文本（Type0+ToUnicode PDF）、元数据异常 PDF 不崩溃、加密 PDF 与非法密码安全失败、损坏/截断 PDF 安全失败 |
| PDF 安全边界 | 非 PDF 伪装（MZ/ZIP/空文件）拒绝、超大 PDF 拒绝、超页数截断并标记、异常递归页树安全处理、解析超时子进程隔离、交付质检 PDF 页数上限、伪装 PDF 上传 400 且无孤儿文件 |
| 批量/恢复/隔离 | `parse_documents` 中单个 PDF 超时标记 failed 且其他来源继续；知识库批量 `MAX_FILES`/`MAX_FILE_BYTES` 限制；跨租户项目 PDF sources 访问/上传被 403/404 隔离 |
| 回归 | 既有 107 项 PDF/DOCX/交付/OCR/文件完整性/校准/抽取相关测试 |

### 6.3 专项 + PDF 回归合并执行

```bash
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_pypdf_dependency_security.py tests/test_pdf_security.py \
  tests/test_pdf.py tests/test_ocr.py tests/test_mineru.py tests/test_batch6_gaps.py \
  tests/test_calibrate.py tests/test_v030_stage5_limits.py tests/test_delivery_quality.py \
  tests/test_delivery_quality_api.py tests/test_delivery_quality_gate.py \
  tests/test_final_delivery_format_policy.py tests/test_v0353_delivery_binding.py \
  tests/test_v0340_file_integrity.py tests/test_extract.py
# 125 passed, 1 warning in 109.50s (0:01:49)
```

### 6.4 配置/契约回归

```bash
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_config.py tests/test_sec_fix_config.py tests/test_v030_stage5_limits.py \
  tests/test_api_package.py
# 33 passed, 1 warning in 3.55s
```

## 7. 安全审计与质量门禁

### 7.1 `uv lock --check`

```bash
uv lock --check
# Resolved 80 packages in 3ms（成功）
```

### 7.2 pip-audit 原始/当前输出

详见 `PYPDF_DEPENDENCY_AUDIT_EVIDENCE.md`：

- 修复前（`pypdf 7.1.0`）：退出码 1，2 个漏洞：
  - `pillow 13.0.0 CVE-2026-137940`
  - `pypdf 7.1.0 CVE-2026-150312`（Fix Versions `7.2.0`）
- 修复后（`pypdf 7.2.0`）：退出码 1，仅剩 **Pillow** 问题：
  - `pillow 13.0.0 CVE-2026-137940`
- **CVE-2026-150312 已从 pip-audit 结果中消失**；Pillow 漏洞如实保留，未添加 ignore/allowlist。

### 7.3 Ruff

```bash
.venv/bin/ruff check bidcraft tests scripts
# All checks passed!
```

### 7.4 Bandit SAST（与 CI 相同的 medium+ 门禁）

```bash
uvx --from bandit bandit -q -ll -f json -r bidcraft -o /tmp/opencode/bandit_pypdf.json
.venv/bin/python scripts/bandit_gate.py /tmp/opencode/bandit_pypdf.json
# BANDIT GATE OK: 2 项中/高危发现全部在 ALLOWED 中（均为既有的 0009/0010 迁移 B608 精确豁免）
```

未新增任何 Bandit 豁免或改动门禁阈值。

### 7.5 类型检查 / 前端

本专项未修改 TypeScript/React 前端代码或依赖；`web` CI job 仍会在远端运行 `tsc + vite build`、lint 和 Vitest 作为回归门禁（结果见第 8 节 CI 记录）。

## 8. 远端提交、PR 与 CI 证据

- PR：#29（https://github.com/yaoyongli1974-dotcom/BidCraft/pull/29），状态 OPEN，基础分支 `main`。
- 代码/文档提交 HEAD：`47928e614950a7b6b3d931d08a87fc0b69fb11c7`（本报告回填提交可能在其后新增 docs-only 提交，最终 PR HEAD 以 GitHub PR 最新记录/最终汇报为准）。
- Pull Request CI：Run `51395340543`（event `pull_request`，head `47928e614950a7b6b3d931d08a87fc0b69fb11c7`），completed / failure，18 jobs 中 **14 success**；
  - failure：`security (dependency audit)`（仅 `pillow 13.0.0 CVE-2026-137940`；CI 日志确认不再出现 pypdf/CVE-2026-150312）+ `report (CI_REPORT.md)` 级联 failure；
  - skipped：`release evidence validation (fail-closed)`、`release decision (cloud evidence, fail-closed)`（上游失败级联，与既有 Pillow 门禁状态一致）；
  - 其余 pytest、postgres、pg-compat ×4、web、docker、docx、security scanning、reliability、python lint 等全部 success。
- Push CI：Run `51395137315`（event `push`，head `47928e614950a7b6b3d931d08a87fc0b69fb11c7`），completed / failure，18 jobs 中 **14 success**，失败/跳过 Job 与 PR CI 完全一致。
- 本地全量后端回归：`.venv/bin/python -m pytest -q -o addopts="" --ignore=tests/postgres` → **3332 passed, 19 skipped, 48 warnings in 1021.60s**（log `/tmp/opencode/pypdf_full_pytest.log`）。

## 9. 剩余风险与人工处理事项

1. **Pillow CVE-2026-137940 仍存在**：Pillow 仍锁定 `13.0.0`；PR #27 临时缓解继续有效；PR #28 上游修复跟踪继续 OPEN；本专项未修改 Pillow、未添加任何漏洞豁免。`pip-audit` 仍失败，需等待官方包含修复的正式发行后另行升级。
2. **交付质检 pdfplumber 路径仍在进程内同步执行**：已加 50MB/页数/文件头/错误脱敏边界，但未引入子进程超时；属于残余风险，建议后续统一 PDF 解析隔离改造（非本次 pypdf 修复阻断项）。
3. **pypdf 采用 7.2.0**：PyPI 有 7.4.2 可选，但本专项按最小变更采用官方首个修复版；后续版本升级另行评估。
4. **真实恶意 PDF 样本**：测试全部使用本地构造样本，未上传未知来源恶意样本至生产环境；真实生产环境应持续保留审计与监控。
5. **整体发布准入仍 BLOCKED**：本专项只关闭 pypdf CVE 并完成 PDF 安全边界整改，不代表 v0.35.3 正式发布准入通过；Pillow CVE、R1 真实语料等风险仍按既有登记保留。

## 10. 最终判定

**PASS（本 pypdf 专项范围内）**：官方修复版本核验通过，pypdf 已升级至正式修复版 7.2.0，锁文件一致，`pip-audit` 已不再报告 `CVE-2026-150312`，PDF 正常与安全回归测试通过，非既有 Pillow 漏洞门禁保持真实；PR 保持 OPEN 等待负责人审查授权合并。
