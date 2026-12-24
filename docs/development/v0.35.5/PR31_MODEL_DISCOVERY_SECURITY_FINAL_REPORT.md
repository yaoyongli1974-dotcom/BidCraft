# PR #31 模型参数自动发现安全补强最终报告

- 任务编号：`BIDCRAFT-V0.35.5-PR31-MODEL-DISCOVERY-SECURITY-01`
- 开始时 main SHA：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
- 开始时 PR #31 HEAD：`447c552a75d096f48a56fb8d750478162897390f`
- 修复分支：`security/v0355-pr30-premerge-hardening`
- PR #31：OPEN（目标分支 `security/v0355-llm-production-reliability`，未合并）
- 最终 HEAD / 新增提交 SHA / CI Run：见文末“最终提交与 CI 归档”。

## 修改文件

- `bidcraft/config.py`
- `bidcraft/model_config.py`
- `bidcraft/api/routes/admin.py`
- `web/src/lib/types.ts`
- `web/src/pages/admin/AdminModelModal.tsx`
- `web/src/pages/admin/AdminModelModal.discover.test.tsx`
- `tests/test_admin_models_discover.py`
- `tests/test_admin_models_discover_security.py`
- `tests/test_admin_models_discover_ollama_budget.py`
- `tests/test_admin_models_discover_metadata.py`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_SECURITY_AUDIT.md`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_EGRESS_AUTH_REPORT.md`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_SSRF_REPORT.md`
- `docs/development/v0.35.5/PR31_OLLAMA_DISCOVERY_RESOURCE_BUDGET_REPORT.md`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_METADATA_VALIDATION_REPORT.md`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_SECURITY_TEST_REPORT.md`
- `docs/development/v0.35.5/PR31_MODEL_DISCOVERY_SECURITY_FINAL_REPORT.md`

## 统一授权验收（MD-SEC-01）

- 发现请求统一经 `authorize_model_discovery_request` 判定，规则位于 `Settings.model_discovery_authorization`，与既有解析授权隔离且 fail-closed。
- 默认拒绝外部模型目录发现；需显式开启 `BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL` 并同时匹配非空 provider 白名单与规范化 endpoint 白名单。
- `provider=local/ollama/self_hosted` 标签不能将公网 endpoint 伪装成本地；离线模式拒绝。
- loopback（真实地址判定）与显式登记的可信私有 endpoint 才可按本地/部署策略允许；不会隐式复用普通解析的 allowlist 绕过发现授权。
- 未授权时不构造/发出网络请求，不发送 API Key，不写入配置；失败结果脱敏并写 `model.discover` 审计（记录 provider/kind/config_id/masked endpoint/status/reason/count/latency，不含密钥）。

## SSRF、DNS/IP 绑定与重定向验收（MD-SEC-02 / MD-SEC-03）

- URL 规范化仅允许 http/https，拒绝用户信息、query、fragment、通配符、控制字符、路径穿越等；HTTP 仅 loopback 或可信私有服务允许，其他部署要求 HTTPS。
- DNS 解析全部 A/AAAA 地址并分类校验：拒绝 link-local、multicast、unspecified、reserved、IPv4-mapped IPv6 危险地址；混合 loopback/非 loopback、混合 private/public、未登记 private 均拒绝；仅登记的可信 private 或符合条件的 loopback 才允许。
- 通过 `_PinnedNetworkBackend` 将校验后的 IP 固定到实际 HTTPX/httpcore 连接目标，同时保留原主机名用于 TLS SNI/证书校验；发现客户端 `follow_redirects=False`，3xx 直接拒绝，不对重定向目标转发 API Key。
- API Key 仅在授权通过后放入 Authorization Header；不进入 URL、响应、异常消息或审计日志，错误消息做密钥掩码。
- 编辑模式密钥复用仍严格校验 config_id 存在、kind/provider 一致、Base URL 规范化后未变化；变更后要求重新输入密钥。

## Ollama 资源预算验收（MD-SEC-04）

- 总超时预算：默认 20 秒，最大 60 秒（单调时钟 deadline 覆盖 DNS、请求、响应读取与解析）。
- 单请求超时：默认 4 秒，最大 10 秒。
- 模型数量：默认 20，最大 50。
- `/api/show` 并发：默认 3，最大 5，使用有界线程池与 deadline 收敛，超时后停止提交并取消未完成任务。
- 响应体上限默认 2 MB（最大 5 MB），单模型元数据上限默认 256 KB（最大 512 KB）；JSON 深度/键/数组规模受限。
- 部分 `/api/show` 失败或超时时返回成功读取模型并标记 `PARTIAL`，失败模型上下文/最大输出保持 UNKNOWN（不伪造 0）；全部失败返回明确错误且不清空原配置。

## 模型参数校验验收（MD-SEC-05 / MD-SEC-06）

- 模型 ID 非空、长度受限、拒绝控制字符/URL；模型名称仅作展示，不影响 provider/endpoint/key/权限/类型。
- 上下文长度与最大输出 tokens 分开提取，仅接受可信数值；拒绝 bool、负数、0、溢出/非法字符串。
- 多字段冲突或数值冲突标记 `AMBIGUOUS` 且不自动覆盖；缺失标记 `UNKNOWN`；最大输出未知时保留人工配置。
- 发现结果携带 `metadata_source` 与 `confidence`；前端分别展示端点报告值/本地元数据/未知，提示发现值只是配置建议而非已验证模型能力。

## 测试与回归

- 后端专项：42 passed（含原有模型发现 5、安全 13、Ollama 预算 3、元数据 5、admin 与解析授权回归）。
- 前端专项：2 files / 14 tests passed；全量 `npm test -- --run` 77 files / 539 tests passed；`npm run lint`（0 errors，1 既有 warning）、`npx tsc --noEmit`、`npm run build` 通过。
- `uv run ruff check bidcraft tests scripts` 通过；`uv lock --check` 通过。
- 完整 Python 回归 / PostgreSQL / PG 兼容 / 前端全量 / Docker / DOCX / Bandit / Secret scanning / Reliability / Long-running smoke 以最终 HEAD 的 PR #31 CI Run 为准（见文末）。

## 依赖审计与数据库

- Pillow 13.0.0 / CVE-2026-137940 仍由 pip-audit 真实报告，未 ignore/allowlist/弱化门禁；依赖审计失败与原功能/安全测试结果分开报告。
- 无新增数据库迁移；未改变已有模型配置表结构或默认行为；未执行生产迁移。
- 发现结果不持久化短期状态，不新增 API 破坏性字段（仅扩展响应并保留原有字段）。

## 剩余风险与边界

- DNS rebinding：已通过解析结果与连接目标绑定（pinned backend）+ 禁自动重定向降低风险，但未引入权威受控 DNS/强制出站代理；生产仍建议受控出口网络与可信服务注册表。
- 模型参数属于端点报告或本地元数据，不能证明实际推理能力；需用户保存后通过既有测试验证。
- 本专项 PASS 仅表示模型发现安全补强完成；v0.35.5 的真实语料评测、租户级模型外发授权系统、Pillow CVE、pdfplumber 隔离与第三方独立审查仍独立跟踪，不改变 PR #31 整体生产准入状态。

## 最终提交与 CI 归档

- 实现提交 SHA：`4b1305e7f9d2ffc6426f5b83c88bc2f3e0e5c226`
- 实现提交分支 HEAD：`4b1305e7f9d2ffc6426f5b83c88bc2f3e0e5c226`
- 文档提交：仅补充 CI 与测试证据，不改变代码或运行行为（最终分支 HEAD 见 PR #31 headRefOid）。
- Push CI Run ID：`51641700286`
- PR CI Run ID：`51641706838`
- CI 对应 HEAD：`4b1305e7f9d2ffc6426f5b83c88bc2f3e0e5c226`
- CI 结论：`failure`，唯一实质失败为已知 `security (dependency audit)`（Pillow 13.0.0 / CVE-2026-137940）；`report (CI_REPORT.md)` 随依赖审计级联失败；`release evidence validation`/`release decision` 在 PR 按设计 skipped。其余全部成功：python lint、python pytest + regression（4493 用例 / 3402 通过 / 1091 跳过 / 0 失败错误）、PostgreSQL（1097 通过）、四条 pg-compat、web、docker、docx（28 通过）、bandit、secret scanning、reliability 全部子套件与 long-running smoke。
- PR #31 状态：OPEN，目标分支 `security/v0355-llm-production-reliability`，未合并；未创建 Tag/Release，未部署，未执行生产迁移。
