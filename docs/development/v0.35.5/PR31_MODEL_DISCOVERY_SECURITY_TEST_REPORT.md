# PR #31 模型参数自动发现安全补强测试报告

## 基线

- 原始 main SHA：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
- 本次开始时 PR #31 HEAD：`447c552a75d096f48a56fb8d750478162897390f`
- 修复分支：`security/v0355-pr30-premerge-hardening`
- PR #31 目标分支：`security/v0355-llm-production-reliability`

## 后端测试

实际执行命令与结果：

```bash
uv run ruff check bidcraft tests scripts
# All checks passed!

uv run pytest -q \
  tests/test_admin_models_discover.py \
  tests/test_admin_models_discover_security.py \
  tests/test_admin_models_discover_ollama_budget.py \
  tests/test_admin_models_discover_metadata.py \
  tests/test_admin.py \
  tests/test_parse_llm_external_auth.py
# 42 passed
```

专项新增/扩展测试文件：

- `tests/test_admin_models_discover.py`：5 项（原有模型发现兼容回归）
- `tests/test_admin_models_discover_security.py`：13 项（统一外发授权、provider 冒充、DNS/SSRF、重定向、密钥不出站/不泄露、私有可信服务、混合 DNS、解析白名单不隐式复用等）
- `tests/test_admin_models_discover_ollama_budget.py`：3 项（总预算/部分结果、并发上限、响应体与模型数量截断）
- `tests/test_admin_models_discover_metadata.py`：5 项（上下文/最大输出冲突与未知、非法类型、元数据清洗、来源/可信度）

另执行：

```bash
uv lock --check
# OK
```

完整 Python 回归、PostgreSQL、PG 兼容矩阵与 CI 结果（实现提交 `4b1305e7f9d2ffc6426f5b83c88bc2f3e0e5c226`）：

- GitHub Actions Run：`51641700286`（push）/ `51641706838`（PR）
- Python pytest + regression：4493 用例，3402 通过，1091 跳过，0 失败/0 错误
- PostgreSQL 真实集成：1097 用例全部通过
- pg-compat：16→16、17→17、17→16、16→17 全部通过
- Web：lint + test + build 通过
- Docker、DOCX（28 通过）、Bandit SAST、Secret scanning、Reliability（scheduler/sqlite lease/outbox/migration/API/archive/postgres）、Long-running smoke 全部通过
- `security (dependency audit)`：failure（已知 Pillow 13.0.0 / CVE-2026-137940，未 ignore/allowlist）
- `report (CI_REPORT.md)`：随 dependency audit 级联 failure
- release evidence validation / release decision：PR 按设计 skipped

## 前端测试

实际执行命令与结果：

```bash
cd web
npx vitest run \
  src/pages/admin/AdminModelModal.discover.test.tsx \
  src/pages/tabs/SourcesTab.llmConfirm.test.tsx \
  --reporter=dot
# Test Files 2 passed (2)
# Tests 14 passed (14)

npm test -- --run
# Test Files 77 passed (77); Tests 539 passed (539)

npm run lint
# 0 errors（保留已有 1 条 react-refresh warning：QualificationsPage.tsx）

npx tsc --noEmit
# 通过

npm run build
# 通过
```

覆盖行为：

- 发现成功后按 REPORTED 状态自动填充模型 ID、名称、上下文长度和最大输出 tokens。
- 多模型下拉可切换并重新填充；发现结果明确展示来源与可信度，不宣称已验证能力。
- AMBIGUOUS 冲突值不自动写入，保留原有人工配置；UNKNOWN 最大输出不覆盖已填写值。
- 部分成功显示提示并保留已成功模型；失败不清空已有表单字段；API Key 不展示在页面。

## Pillow CVE 依赖审计

Pillow 13.0.0 / CVE-2026-137940 属于已知依赖审计失败项，本轮未修改 Pillow、未添加 ignore/allowlist、未弱化 pip-audit 门禁。依赖审计失败与本次模型发现安全测试结果分开报告。

## 未解决/限制

- DNS rebinding 主要通过解析后地址固定到实际连接网络后端控制，并禁用自动重定向；但未引入受控 DNS resolver 或强制出站代理，生产部署仍建议结合受控出口网络/可信服务注册表。
- 模型返回的参数仅为端点报告值或本地元数据，不等于推理能力已验证。
