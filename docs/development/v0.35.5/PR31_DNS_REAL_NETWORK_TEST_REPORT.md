# PR #31 DNS、真实网络与预算测试报告

## 测试文件与数量

- `tests/test_admin_models_discover_dns_recursive.py`：6
- `tests/test_admin_models_discover_real_network.py`：6
- `tests/test_admin_models_discover_deadline.py`：3
- `tests/test_admin_models_discover_resource_cleanup.py`：3
- 既有发现安全/预算/元数据/兼容测试：`discover` 5 + `security` 13 + `ollama_budget` 3 + `metadata` 5
- 相关回归：`tests/test_admin.py`、`tests/test_parse_llm_external_auth.py`

## 重点结果

- 真实本地 HTTP/HTTPS listener 测试验证 TCP 固定目标、Host 头、TLS SNI、正确/错误 hostname、测试 CA 信任与过期证书拒绝。
- DNS rebinding、混合地址、CNAME 循环/超深/最终非法地址均 fail-closed，未授权时网络请求数为 0。
- 重定向不跟随，不向 Location 目标发送 API Key。
- 端到端 deadline 覆盖 DNS、TLS 握手阻塞、慢速响应、JSON 解析、Ollama 部分成功与并发上限。
- 所有专项 Python 测试合计 60 项通过（见最终报告与最终 HEAD CI）。

## 未使用真实公网/生产密钥

所有网络测试均使用本地回环 listener、受控 resolver 与临时测试 CA/证书，不访问公网或云元数据地址，不携带生产 API Key。
