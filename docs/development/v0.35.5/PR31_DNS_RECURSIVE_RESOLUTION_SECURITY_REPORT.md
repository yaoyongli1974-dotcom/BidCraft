# PR #31 DNS 递归解析与 CNAME 安全闭环报告

## 实现位置

- `bidcraft/config.py`
  - `model_discovery_dns_timeout_seconds`（默认 2s，范围 0.5–3s）
  - `model_discovery_dns_budget_seconds`（默认 3s，范围 1–5s）
  - `model_discovery_dns_max_depth`（默认 8，范围 1–16）
  - `model_discovery_dns_max_addresses`（默认 32，范围 1–64）
- `bidcraft/model_config.py`
  - `DnsSnapshot` 记录 hostname/port/scheme/CNAME 链/地址/分类/授权 endpoint/时间/deadline/状态
  - `_getaddrinfo_bounded` 通过有界 DNS 线程池（4 worker、pending 上限 16）与调用级超时解析
  - `_discover_dns` 使用有界解析，不再递归调用自身
  - `_dns_records_for` 读取系统解析结果，分别整理 A/AAAA 与 canonical name；多个不一致 canonical 时 fail-closed
  - `_resolve_dns_snapshot` 沿 canonical/CNAME 链继续解析，限制最大深度、循环、地址数量、总 DNS 预算，并生成不可变快照
  - `_validate_snapshot_addresses` 校验全部地址：loopback/private/link-local/multicast/unspecified/reserved/public，IPv4-mapped IPv6 按危险保留地址拒绝；混合 loopback/非 loopback、混合 private/public、未登记 private 均拒绝
  - `discover_models` 在入口创建单调时钟总 deadline，DNS 解析受全局 deadline 与 DNS 预算共同约束

## 修复前缺陷与复现

修复前 `_discover_dns` 与 `_resolve_addresses` 互相调用；生产路径未 monkeypatch `DiscoveryNetworkAdapter.resolve` 时会递归直到异常。测试因覆盖 adapter 未暴露该缺陷。修复前也无 CNAME 深度/循环/地址数上限与统一 DNS 预算。

## 修复后行为

- A、AAAA、双栈、多地址均完整收集并逐个分类验证。
- 单级/多级 canonical CNAME 链按快照记录；循环、超深、最终目标非法、解析为空、超时全部 fail-closed。
- 只要地址集合中存在任一非法/未授权地址即拒绝，不挑选合法地址继续访问。
- `authorize_model_discovery_request` 与 `Settings.model_discovery_authorization` 保持统一入口；provider 标签不能代替 endpoint 的 loopback/可信私有登记授权。
- DNS 快照与实际连接地址集合绑定，连接阶段不重新解析 hostname。

## 测试

`tests/test_admin_models_discover_dns_recursive.py` 6 项通过：A/AAAA/双栈、CNAME 链、循环与超深、最终地址未授权、混合非法地址、解析为空/失败/超时。

## 已知限制

Python `socket.getaddrinfo()` 在部分平台无法硬取消阻塞调用。当前通过有界线程池、pending 上限、调用超时及 deadline 防止无限创建 worker 或无限排队；若 OS resolver 长时间阻塞，仍可能占用池中 worker 直到底层返回。生产部署建议配合受控 DNS/出口代理。
