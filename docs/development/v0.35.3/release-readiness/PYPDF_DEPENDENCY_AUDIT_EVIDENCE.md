# pypdf CVE-2026-150312 依赖安全审计证据

## 1. 基线

- 原始 `main` SHA：`3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`
- 分支：`security/pypdf-cve-2026-150312-fix`
- 原始锁文件 pypdf：`7.1.0`（`uv.lock`）
- 原始 `pyproject.toml`：`pypdf>=4.2`
- 审计工具：`uvx --from pip-audit pip-audit --version` → `pip-audit 2.10.1`
- CI 同口径命令：`uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/bc-requirements.txt` + `uvx --from pip-audit pip-audit -r /tmp/bc-requirements.txt --progress-spinner off`

## 2. 修复前原始结果（pypdf 7.1.0）

执行命令：

```bash
uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres \
  -o /tmp/bc-requirements-pillow-monitor.txt
uvx --from pip-audit pip-audit -r /tmp/bc-requirements-pillow-monitor.txt --progress-spinner off
```

退出码：`1`（真实安全门禁失败）

原始输出：

```text
Installed 29 packages in 38ms
Found 2 known vulnerabilities in 2 packages
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
pypdf  7.1.0   CVE-2026-150312 7.2.0
```

## 3. 依赖升级证据

- `pyproject.toml`: `"pypdf>=4.2"` → `"pypdf==7.2.0"`
- `uv lock --upgrade-package pypdf` 输出：`Updated pypdf v7.1.0 -> v7.2.0`
- `uv lock --check` 输出：`Resolved 80 packages in 3ms`（退出码 0）
- `uv sync --frozen --extra dev --extra api --extra postgres` 后实际安装版本：
  - `pypdf==7.1.0` 移除，`pypdf==7.2.0` 安装
  - `.venv/bin/python -c 'import pypdf; print(pypdf.__version__)'` → `7.2.0`
- 导出的 requirements 文件（修复后）包含：`pypdf==7.2.0`
- `uv.lock` 中 7.2.0 元数据：
  - sdist `pypdf-7.2.0.tar.gz`：`sha256:b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110`，`size = 7253070`
  - wheel `pypdf-7.2.0-py3-none-any.whl`：`sha256:5edb9b033dd55cecead9303370e6854c1a3b979669bde1c46024cde0228405b1`，`size = 428449`
- PyPI 官方 JSON 与下载文件 SHA256 核对一致（详见 `PYPDF_CVE_2026_150312_VERIFICATION.md`）。

## 4. 修复后审计结果（pypdf 7.2.0）

执行命令：

```bash
uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres \
  -o /tmp/bc-requirements-pypdf-after.txt
uvx --from pip-audit pip-audit -r /tmp/bc-requirements-pypdf-after.txt --progress-spinner off
```

退出码：`1`（**真实门禁失败，仅剩既有 Pillow 漏洞**）

输出：

```text
Found 1 known vulnerability in 1 package
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
```

结论：

- `CVE-2026-150312` 已从 pip-audit 结果中消失；
- 相同命令、相同依赖导出范围、未修改 pip-audit 参数；
- `pillow 13.0.0 CVE-2026-137940` 仍如实报告，未删除、未忽略、未与本专项合并处理；
- 未新增 `--ignore-vuln`、pip-audit 配置、allowlist 或 CI 豁免；`test_no_pip_audit_ignore_or_allowlist_for_pypdf_cve` 检查 `pyproject.toml` 与 `.github/workflows/ci.yml` 不含相关豁免。

## 5. 其他门禁证据

```bash
.venv/bin/ruff check bidcraft tests scripts
# All checks passed!

uvx --from bandit bandit -q -ll -f json -r bidcraft -o /tmp/opencode/bandit_pypdf.json
.venv/bin/python scripts/bandit_gate.py /tmp/opencode/bandit_pypdf.json
# BANDIT GATE OK: 2 项中/高危发现全部在 ALLOWED 中（既有 0009/0010 迁移 B608 豁免）
```

## 6. 远端 CI 记录

- PR：#29（https://github.com/yaoyongli1974-dotcom/BidCraft/pull/29）
- 代码提交 HEAD：`47928e614950a7b6b3d931d08a87fc0b69fb11c7`
- Pull Request CI Run：`51395340543`（event `pull_request`，head 同上）— completed/failure，14/18 success：
  - `security (dependency audit)` failure — CI 日志实际输出：
    ```text
    Found 1 known vulnerability in 1 package
    pillow 13.0.0  CVE-2026-137940
    ```
    **pypdf / CVE-2026-150312 已不在 CI 审计结果中**；
  - `report (CI_REPORT.md)` 级联 failure；
  - `release evidence validation (fail-closed)`、`release decision (cloud evidence, fail-closed)` skipped；
  - 其余 14 个 Job（pytest、postgres、pg-compat ×4、web、docker、docx、security bandit/secret、dependency? 除 audit 外、reliability ×2、python lint）success。
- Push CI Run：`51395137315`（event `push`，head 同上）— completed/failure，14/18 success，失败/跳过项与 PR CI 一致。
- 以上为代码提交的远端验证；后续 docs-only 回填提交会触发对应新 CI，最终 HEAD 与最新 Run ID 记录于专项最终汇报/PR 页面。
- 未修改或弱化 pip-audit 门禁；未通过 ignore/allowlist 制造绿色 CI。
