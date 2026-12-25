# PR #31 DNS/真实网络/预算专项最终报告

- 任务编号：`BIDCRAFT-V0.35.5-PR31-DNS-REAL-NETWORK-BUDGET-01`
- 原始 main SHA：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
- 开始时 PR #31 HEAD：`a1913d36609f8c9f6ca46ed7537c55d921b8364c`
- 开发分支：`security/v0355-pr30-premerge-hardening`
- PR #31：OPEN，目标分支 `security/v0355-llm-production-reliability`（未合并）
- 实现、测试与文档归档在本分支追加提交；最终 HEAD、提交 SHA 与 CI Run ID 见 PR #31 最终交付报告与 Checks（提交后 CI 绑定最终 HEAD）。

## 核心改动

- `bidcraft/config.py`：DNS 预算/深度/地址数/单次超时配置与上下限。
- `bidcraft/model_config.py`：CNAME/A/AAAA 有界递归快照、地址分类全量校验、固定 IP httpcore 后端、统一单调 deadline、流式读取/JSON 深度限制、Ollama 有界并发与部分成功、脱敏 diagnostics（request_id/provider/hostname/ports/dns 状态/CNAME 深度/地址数/耗时/deadline 剩余/取消与失败阶段）。
- `tests/test_admin_models_discover_dns_recursive.py`、`real_network.py`、`deadline.py`、`resource_cleanup.py` 新增真实本地网络与预算测试；既有发现测试更新兼容。

## 验证结果

- `uv run ruff check bidcraft tests scripts`：通过。
- 专项测试：60 passed（含既有发现与授权回归；以最终执行输出为准）。
- 真实网络：本地 TCP/HTTP/HTTPS listener 验证成功；DNS rebinding、混合地址、重定向、TLS 主机名/CA/过期证书、慢速响应与响应体上限均符合预期。
- 未新增数据库迁移；未改前端；未升级依赖；未执行生产迁移。
- Pillow 13.0.0 / CVE-2026-137940 依赖审计仍按真实扫描失败报告，未 ignore/allowlist/弱化门禁。

## 剩余风险

- 系统 `getaddrinfo` 阻塞线程无法由 Python 强制中止；通过有界池与 pending 上限控制资源，仍建议生产配合受控 DNS/出口代理。
- `_PinnedNetworkBackend` 依赖 HTTPX/httpcore 内部连接池接口，已有契约测试；依赖升级必须先通过契约与真实网络测试。
- 模型端点返回的上下文/输出参数仍属于端点报告值，不代表推理能力已验证。
- 本专项结论仅为模型发现 DNS/真实网络/预算补强；v0.35.5 既有真实语料、租户级外部模型授权、Pillow CVE、pdfplumber 隔离与独立审查继续单独跟踪。
