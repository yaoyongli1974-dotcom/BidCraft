# BidCraft v0.34.2 告警闭环报告

## 改造

- `alert_fingerprint()`：由规则名/metric/severity/规则标识/有界标签生成稳定 SHA256 前 16 位；不含 UUID、时间戳、随机值。
- `evaluate_alerts()` 新增 `fingerprint/status/event/labels`，保留既有 name/severity/message/metric/value/threshold。
- `check_alerts(db, repeat_interval_seconds=None)`：首次 FIRING 通知；持续 FIRING 去重；超过重复间隔（默认 900s，`BIDCRAFT_ALERT_REPEAT_SECONDS` 可配）再通知；恢复发 RESOLVED 通知；恢复后再次触发为新生命周期。状态 `_ALERT_STATES` 上限 1000，通知在锁外发出，Webhook 不阻塞业务/Worker。
- `emit_alert()` 结构化日志、2s 超时与失败隔离；指标 `bidcraft_alerts_sent_total|result=success|failure|not_configured`。
- 未新增告警表/Migration（有界内存状态，跨进程去重限制见 11 号报告）。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_observability.py -k 'alert or fingerprint or webhook or concurrent'
通过（18 项中的告警相关用例）
```

覆盖：触发/不触发、去重、恢复通知、恢复后重触发、重复间隔、Webhook 超时/失败隔离、多线程单条 FIRING、状态上限。
