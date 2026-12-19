# RC2 安全复审报告（SECURITY_REVIEW_REPORT）

日期：2026-12-19　基线：`1a44ec7` → 提交 `f10a854`、`0153ac7`

## 1. 本轮安全相关变更（逐项）

| 领域 | 问题（基线） | 本轮整改 | 证据 |
|---|---|---|---|
| 强制最终交付权限（MCP） | MCP `force=true` 无授权回调即放行，进程权限 = 无限制强制交付 | 服务层 `deliver_final` 对 `force=True` 要求 `authorize_force` 回调，缺失 → 403；MCP 直接拒绝 force（ToolError），不传回调 | `tests/test_final_delivery_authorization.py::test_mcp_force_final_denied_by_default`、`test_deliver_final_force_without_context_fails_closed` |
| 强制最终交付权限（CLI） | 隐式放行 | 显式 `_cli_local_admin_authorize` 本机管理员边界 + 原因 ≥4 字 + `source=cli` 审计 | `test_cli_normal_and_force_final_with_audit` |
| 强制最终交付权限（HTTP） | owner/admin 预检 + `_require_owner` | 保持不变（回归通过） | `test_http_owner_force_final_with_reason_and_audit`、`test_http_admin_force_final_allowed`、`test_http_editor_and_viewer_force_final_rejected` |
| 路径穿越 | DB 中 `published_path`/`candidate_path` 直接 `Path()` 读写，可能逃逸项目目录 | 新增 `_safe_project_path` / `_candidate_path_ok`（resolve + 目录边界 + 符号链接解析），所有读写/对账/孤儿判定走校验 | `test_path_safety_traversal_and_symlink_rejected` |
| 符号链接 | `deliverables/` 若是符号链接可把发布写向外部 | `_resolve_publication_path` 拒绝 deliverables 为 symlink 或越界；`_publish_file` 校验候选在项目目录 | 同上 |
| 孤儿文件识别 | 用全局 basename 集合 → 跨项目同名文件互相掩盖 | 按项目 + 规范化物理路径比较；`.tmp` 忽略；符号链接/越界记为孤儿 | `test_orphan_detection_is_per_project_not_global_basename` |
| 恢复越权 | 无恢复接口 | `POST .../deliveries/{id}/recover`：`_project` + `_require_owner`，原因 ≥4 字，所有动作写审计（`delivery.recover` / `export.final.recover`） | `test_recover_requires_owner_reason_and_is_audited` |
| 恢复绕过 SHA256 | — | 恢复发布前重新校验候选 sha == 记录 sha == 质检报告 == 检查记录 == artifact；任一不一致 → recovery_required + 409，不发布 | `test_recover_rejects_candidate_sha_changed`、`test_recover_tampered_published_file_rejected` |
| PDF 交付证据 | PDF final 无法与暗标指纹绑定 | PDF final 三入口 + 直接服务调用统一 400（不经过门禁判断，直接拒绝） | `tests/test_final_delivery_format_policy.py` |
| 下载 | 仅 published 且 sha 一致可下载 | 保持 + `_safe_project_path` 收紧 | `test_reconciled_published_file_via_download_blocked_after_tamper` |
| 审计 | — | 新增动作 `delivery.recover`、`export.final.recover`（含 from/to status、sha256、reason、actor、user_id） | 见测试 |

## 2. 未变更但复核确认的安全边界

* 暗标图片替换校验（PNG/JPG/GIF/BMP/WEBP ≤5MB、PIL 解码、拒绝 MZ/ELF/`#!`/`<script`）与 `tests/test_anonymization_security.py` 10 项回归通过。
* `parse_docx_part_xml` 拒绝 `<!DOCTYPE`/`<!ENTITY`；`scripts/v0353_docx_security.py` 9 样本 6 检查通过（见 TEST_REPORT）。
* 跨项目隔离：delivery 路由全部 `_project(db, ref)`；恢复/下载 404 于他项目。
* `bidcraft/api/routes/projects.py` 未引入新的未鉴权路由；新增路由 `POST /projects/{ref}/deliveries/{delivery_id}/recover` 使用 `_require_owner`。

## 3. 静态检查

* `ruff check bidcraft tests scripts`：All checks passed。
* Bandit gate：本机 `.venv` 未安装 `bandit` 可执行文件，本地未能复跑 `scripts/bandit_gate.py`；CI 的 `security (bandit SAST)` job 会执行（见 CI_EVIDENCE_REPORT）。新增代码未见 `assert`（测试除外）、`shell=True`、硬编码密钥。
* `scripts/v0353_ocr_real_accuracy.py` 使用测试口令 `test-admin` 仅作为本地 sqlite fixture（与既有 `tests/conftest.py` 一致）；不涉及生产。

## 4. 结论

无新增 P0/P1 安全发现；上述整改关闭了 MCP 强制交付权限缺口与路径逃逸风险。遗留为已登记的 P2（OCR 生僻人名误识、bandit 本地未运行、真实语料未提供）。
