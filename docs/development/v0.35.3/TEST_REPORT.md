# v0.35.3 测试报告（TEST_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`（基线 `d75298d`，HEAD 见 §7）

## 1. 新增测试文件

| 文件 | 用例数 | 结果 |
|---|---|---|
| `tests/test_v0353_delivery_binding.py` | 14 | passed（76.79s） |
| `tests/test_v0353_export_purpose_channels.py` | 3 | passed |
| `tests/test_v0353_docx_security.py` | 14 | passed |
| `tests/test_alembic.py`（+4） | 30 | passed |
| `tests/postgres/test_v0350_fk_integrity.py`（+1） | 4 | passed（真实 PG 17） |
| `tests/test_v035_e2e_acceptance.py`（+3，共 4） | 4 | passed |

## 2. 后端

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -m pytest -q -o addopts="" --ignore=tests/postgres` | **3267 passed, 19 skipped, 48 warnings in 948.93s**（`/tmp/opencode/full_pytest_v0353.log`） |
| `BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55432/bidcraft_test .venv/bin/python -m pytest -q tests/postgres` | rc=0 全通过（含 6 个迁移回滚测试、PG 孤儿外键测试） |
| `.venv/bin/ruff check bidcraft tests scripts` | All checks passed |
| `uvx --from bandit bandit -q -ll -f json -r bidcraft -o /tmp/bandit.json` + `.venv/bin/python scripts/bandit_gate.py /tmp/bandit.json` | `BANDIT GATE OK: 2 项中/高危发现全部在 ALLOWED 中`（仅既有 0009/0010 豁免） |
| Alembic 单 head | `0032_final_deliveries` |

跳过的 19 项为基线既有 skip（可选依赖/环境），未新增未解释 skip。`test_v0353_delivery_binding.py` 的 PDF 成功分支在无 LibreOffice 时显式 `pytest.skip`；本机有 LibreOffice，该测试走完 DOCX 成功链 + PDF 指纹不一致阻断。

## 3. 前端

| 命令（`web/`） | 结果 |
|---|---|
| `npx vitest run` | **524 passed**（9.25s） |
| `npx tsc --noEmit` | rc=0 |
| `npm run lint` | rc=0 |
| `npm run build` | rc=0 |

本轮前端无改动，回归通过。

## 4. 可靠性脚本

| 脚本 | 结果 |
|---|---|
| `scripts/v0353_ocr_environment_check.py --json` | rc=0；3 PASS / 2 BLOCKED / 0 FAIL；`overall=BLOCKED`（无 Tesseract） |
| `scripts/v0353_production_soak.py --json` | rc=0；13/13 检查 true；实测指标见 PRODUCTION_RELIABILITY_REPORT |
| `scripts/v0353_docx_security.py --json` | rc=0；9/9 + 6/6 ok |
| `scripts/v0353_production_soak.py --json --pg`（子代理实测） | SQLite ✓ + PG 腿 PASS |

## 5. 同步修复的基线缺陷（测试过程中发现）

- 图片替换闭环 `apply_sanitization` 必失败（`缺少媒体部件：image1.png`）→ 修复后
  `tests/test_anonymize_images.py::test_manual_image_replacement_yields_valid_docx_and_passed` 等通过。
- `confirm_findings` 未回写 `job.findings` JSON 列（原地修改不被追踪）→ 修复后
  `tests/test_anonymization_api.py::test_scan_confirm_apply_report_workflow` 等通过。
- 0032 `forced` 列 `server_default` PG 类型不匹配 → `sa.false()` 后 PG 全通过。

## 6. 未执行 / 未覆盖（如实）

- 无真实客户招标/投标样本（见 FINAL_DELIVERY_EVIDENCE_REPORT §5）。
- 无 Tesseract：真实 OCR 识别 BLOCKED。
- 签名 Tag：未启用 GPG 签名（如需签名需配置密钥，发布报告将注明）。
- CI：见 §7（推送后运行结果）。

## 7. 提交与 CI

- 基线 HEAD：`d75298dfc5cb5ab00444259bb9f185f2faeb4d8d`（tag v0.35.2）
- 阶段提交：`2d44c38`（P1-01）→ `527fe0b`（P1-02）→ `de27981`（P2-01）→ `b989478`（P2-02 E2E）→ `a43bcf7`（P5 图片闭环 + 可靠性脚本）→ `681394f`（0032 PG 兼容）→ 文档/版本提交（见 git log）
- CI Run ID：**50195717824**（HEAD `1a44ec7`）→ 18/18 作业 success。


> RC2 复核附注（2026-12-19）：上述 CI 数字对应 v0.35.3 提交 `1a44ec7`；RC2 分支 `fix/v0.35.3-rc2-hardening` 的测试结果见 `docs/development/v0.35.3/rc2/TEST_REPORT.md`。
