# PR #31 模型发现 SSRF、DNS/IP 与重定向防护报告

## 防护机制

1. **URL 规范化**：复用 `canonical_parse_llm_endpoint`，仅允许 http/https；拒绝 userinfo、query、fragment、非法端口、歧义 IP、路径穿越、控制字符和通配符。
2. **DNS/IP 分类**：`_resolve_addresses` 通过 `DiscoveryNetworkAdapter.resolve`（生产为 `socket.getaddrinfo`）收集全部 A/AAAA；`_classify_ip` 区分 loopback/link_local/multicast/unspecified/reserved/private/public。
   - link-local（含 `169.254.169.254` 云元数据地址）、multicast、unspecified、reserved 一律拒绝。
   - loopback 与非 loopback 混合拒绝。
   - 未登记 private 拒绝；只有登记可信私网且全部解析为 private 才允许。
   - private 与 public 混合拒绝；非授权 public 拒绝。
3. **连接地址固定**：`_PinnedNetworkBackend(httpcore.SyncBackend)` 使用已校验的 IP 列表执行 `connect_tcp`，HTTP 客户端不再自行解析域名；TLS 由 httpcore 使用原 host 进行 SNI/证书校验。
4. **禁止重定向**：`httpx.Client(follow_redirects=False)`；`_read_limited_json` 将 3xx 转为明确安全错误，不转发 API Key 到 Location。
5. **代理绕过**：`trust_env=False`，避免环境变量代理改变出站路径；`retries=0`；连接池 `max_connections=1`、`max_keepalive_connections=0`，避免跨目标复用连接。
6. **HTTPS 边界**：非本地/非可信部署服务仅允许 HTTPS；HTTP 仅在 loopback 或已登记可信部署下允许。
7. **路径约束**：仅请求固定路径 `GET {base}/models`、`GET {base}/api/tags`、`POST {base}/api/show`；不接受模型响应提供的 URL/header/下一跳。
8. **响应限制**：读取响应体按 `model_discovery_max_response_bytes` 限制；JSON 解析后检查最大深度 6、对象 600 字段、数组 500 项、字段名 200 字符。

## DNS rebinding 说明

- 本次已通过“先解析并校验全部地址，再以固定地址连接”的方式消除普通 DNS rebinding 在连接阶段重新解析到未授权地址的窗口；
- 仍存在的边界：如果部署环境使用透明网络代理/内核级劫持，或未来升级 `httpcore/httpx` 内部 `_pool._network_backend` 结构变化，需回归验证固定连接仍生效；`_make_discovery_client` 会在缺少该内部结构时 fail-closed 报错，不会退化为未固定客户端。
- `.local` 域名不会仅凭后缀被信任；必须经 DNS 解析得到并校验具体地址。
- 该实现不作为对其他未经过此客户端的模型调用路径的 SSRF 证明。

## 验证结果

- 重定向 302 被拒绝且只发生一次请求，API Key 未发送到重定向目标；
- `169.254.169.254`、link-local IPv6、未登记私网、公网混合 DNS 均被拒绝且零连接；
- 已登记可信私网可正常返回模型；
- 公网 HTTP 被拒绝；
- 详见 `PR31_MODEL_DISCOVERY_SECURITY_TEST_REPORT.md`。
