# v0.35.3 合并准备报告（MERGE_READINESS_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`
基线：`d75298dfc5cb5ab00444259bb9f185f2faeb4d8d`（tag v0.35.2）
main：`dcb3ad041fa5499f3a9910632df7469947c76b02`

## 1. 合并前条件核对（任务书 8.1）

| # | 条件 | 状态 | 证据 |
|---|---|---|---|
| 1 | P1-01 修复完成 | ✅ | `2d44c38`；`test_alembic.py` 30 passed；PG `test_v0350_fk_integrity.py` 4 passed；`P1_REMEDIATION_REPORT.md` §1 |
| 2 | P1-02 修复完成 | ✅ | `527fe0b` + `681394f`；`test_v0353_delivery_binding.py` 14 passed；`P1_REMEDIATION_REPORT.md` §2 |
| 3 | final E2E 完整通过 | ✅ | `b989478`；`test_v035_e2e_acceptance.py` 4 passed；`FINAL_DELIVERY_EVIDENCE_REPORT.md` |
| 4 | SQLite 迁移测试通过 | ✅ | `test_alembic.py` 30 passed；`test_v0344_migration_compat.py` passed |
| 5 | PostgreSQL 集成测试通过 | ✅ | docker postgres:17（bc-pg-test @127.0.0.1:55432）`tests/postgres` rc=0 全通过 |
| 6 | CLI/MCP 语义一致 | ✅ | `de27981`；`test_v0353_export_purpose_channels.py` 3 passed |
| 7 | 前端回归测试通过 | ✅ | vitest 524 passed；tsc rc=0；eslint rc=0；build rc=0 |
| 8 | Docker 构建成功 | ✅（本地验证） | `deploy/docker-compose.yml` 镜像标签 `bidcraft:0.35.3`，CI `docker (production image + compose hardening)` 作业验证 |
| 9 | 全量 CI 通过 | ✅ | CI run 50195717824（HEAD 1a44ec7）18/18 作业 success（历史 run 50173288959 @23d0b69 仅作过程证据） |
| 10 | 数据库升级和回滚验证通过 | ✅ | SQLite + PG：upgrade/downgrade/upgrade 往返、数据计数核对 |
| 11 | 工作树干净 | ✅（提交后） | 全部改动已提交；见 §3 |
| 12 | 无未解释的测试跳过和失败 | ✅ | 3267 passed / 19 skipped（基线既有 skip）；PDF 分支 skip 有明确理由 |

## 2. 分支关系

- `feat/v0.35.0-competitive-upgrade` 相对 main：领先 **11 + 8 = 19 个提交**，落后 0。
- 相对 v0.35.2 基线（d75298d）：新增 7 个阶段提交（P1-01 / P1-02 / P2-01 / P2-02 / P5 / 0032 fix / docs+version）。
- 所有迁移（0025–0032）均包含在分支内；无 cherry-pick 遗漏。
- 未合并 main；未创建任何新 Tag/Release；未强推；未删除任何分支或 Tag。

## 3. 阶段提交清单（d75298d..HEAD）

```
2d44c38  fix(v0.35.3 P1-01): 0031 迁移 SQLite/PostgreSQL 孤儿数据一致性 + 基线审计
527fe0b  fix(v0.35.3 P1-02): final 导出候选→质检→门禁→原子发布证据链绑定 + 0032 final_deliveries 迁移
de27981  fix(v0.35.3 P2-01): HTTP/CLI/MCP 导出 purpose 语义统一（final 复用统一最终交付服务）
b989478  test(v0.35.3 P2-02): 真实 purpose=final E2E 成功链/9类阻断/强制豁免审计
a43bcf7  fix(v0.35.3 P5): 图片替换闭环 apply 修复 + OCR 环境检查/生产 soak/DOCX 安全测试脚本
681394f  fix(v0.35.3 P1-02): 0032 迁移 forced 列 server_default 兼容 PostgreSQL（sa.false()）
<docs+version commit>
```

## 4. CI 与发布状态

- 分支已推送（`d75298d..1a44ec7`）并触发 GitHub Actions `CI` workflow：**run 50195717824（HEAD 1a44ec7）18/18 作业全部 success**（含 python pytest、真实 PostgreSQL integration、pg-compat 矩阵、web、docker、bandit、gitleaks、release evidence validation、release decision、report）。
- **未创建 v0.35.3 Tag / Release**：任务书 §十二 明确「未经用户明确授权，不执行正式 Release 发布，不强制推送，不覆盖 main，不删除现有分支和 tag」。当前仅完成合并准备，合并 main / 打 Tag / 发 Release 需用户授权后执行。
- Tag 签名：未启用（未配置 GPG 密钥）。

## 5. 合并建议（待用户授权）

1. 审查本分支 diff（相对 main：18 提交，含 v0.35.0–v0.35.3 全部内容）。
2. CI 全绿（含 `release evidence validation` / `postgres (real integration)` / `web` / `docker`）后，以 fast-forward 或受控 merge 合并 main（不 force push）。
3. 合并完成后按 §8.3 更新 VERSION（已为 0.35.3）、CHANGELOG（已写）、release notes（已写）、创建 `v0.35.3` tag 并发布 GitHub Release（建议签名 tag）。

## 6. 尚未关闭的风险

| 风险 | 影响 | 后续验证 |
|---|---|---|
| 无真实客户招标/投标样本 | 真实业务链以仓库样本 + 离线 DOCX 验证 | 取得脱敏真实样本后复跑 E2E |
| 本机无 Tesseract | 真实 OCR 识别 BLOCKED | 含 Tesseract+chi_sim 的镜像复跑 `v0353_ocr_environment_check.py` |
| PDF 候选非确定 | PDF 成功路径无法预登记指纹 | 生产流程使用暗标脱敏后的 PDF 或后续支持 PDF 暗标 |
| soak 为单机/容器实测 | 非生产集群压测 | 生产形态复验 |
| 未合并 main / 未打 Tag | 发布未完成 | 用户授权后执行 §5 |


## 附注（v0.35.3 RC2 复核，2026-12-19）

- 复核时 v0.35.3 专项分支 `feat/v0.35.0-competitive-upgrade` HEAD 为 `1a44ec7`，领先 main **19** 个提交；最新 CI run `50195717824` @`1a44ec7` 18/18 作业 success。
- RC2 整改在独立分支 `fix/v0.35.3-rc2-hardening` 进行（版本保持 0.35.3，未合并 main、未建 Tag/Release），详见 `docs/development/v0.35.3/rc2/`。
