"""v0.34.2 Phase 4/6：固定内存直方图、Cardinality 防护与告警闭环。"""

from __future__ import annotations

import threading
import time

import pytest

from bidcraft import observability as obs


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _state(name="bidcraft_test_seconds"):
    return obs._HISTOGRAMS[name + "|"]


def test_million_observes_keep_fixed_structure():
    for _ in range(1_000_000):
        obs.observe("bidcraft_test_seconds", 0.25)
    assert len(obs._HISTOGRAMS) == 1
    state = _state()
    assert len(state.buckets) == len(obs._BUCKETS)
    assert state.count == 1_000_000
    assert not isinstance(state, list)
    assert not hasattr(state, "append")


def test_histogram_count_sum_buckets_and_inf():
    for value in (0.005, 0.05, 0.3, 1.5, 12.0):
        obs.observe("bidcraft_latency_seconds", value)
    state = _state("bidcraft_latency_seconds")
    assert state.count == 5
    assert state.total == pytest.approx(13.855)
    assert state.minimum == pytest.approx(0.005)
    assert state.maximum == pytest.approx(12.0)
    buckets = state.cumulative()
    assert buckets["0.01"] == 1
    assert buckets["+Inf"] == 5
    assert list(buckets.values()) == sorted(buckets.values())
    assert buckets[str(obs._BUCKETS[0])] == 1
    assert buckets["10.0"] == 4  # 0.005/0.05/0.3/1.5


def test_snapshot_is_stable_and_serializable():
    obs.observe("bidcraft_test_seconds", 0.5)
    obs.increment("bidcraft_test_total", labels={"kind": "recharge"})
    before = obs.snapshot()
    obs.snapshot()
    assert before == obs.snapshot()
    assert before["histograms"]["bidcraft_test_seconds|"]["count"] == 1
    assert before["counters"]["bidcraft_test_total|kind=recharge"] == 1


def test_prometheus_bucket_convention():
    obs.observe("bidcraft_test_seconds", 0.2, labels={"kind": "x"})
    text = obs.render_prometheus()
    assert "# TYPE bidcraft_test_seconds histogram" in text
    assert 'bidcraft_test_seconds_bucket{kind="x",le="0.25"} 1' in text
    assert 'bidcraft_test_seconds_bucket{kind="x",le="+Inf"} 1' in text
    assert 'bidcraft_test_seconds_count{kind="x"} 1' in text
    assert 'bidcraft_test_seconds_sum{kind="x"} 0.2' in text


def test_concurrent_observe_counter_gauge_like_increment():
    def worker():
        for _ in range(2000):
            obs.observe("bidcraft_concurrent_seconds", 0.01)
            obs.increment("bidcraft_concurrent_total", labels={"kind": "k"})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _state("bidcraft_concurrent_seconds").count == 16_000
    assert obs.snapshot()["counters"]["bidcraft_concurrent_total|kind=k"] == 16_000


def test_counter_never_negative():
    obs.increment("bidcraft_test_total", value=-5)
    assert obs.snapshot()["counters"]["bidcraft_test_total|"] == 0


def test_invalid_metric_name_rejected():
    obs.observe("bad name!", 1.0)
    obs.increment("9bad", value=1)
    assert not any("bad name" in key for key in obs.snapshot()["histograms"])
    assert obs.snapshot()["counters"]["bidcraft_metric_dropped_total|reason=invalid_name"] == 2


def test_label_cardinality_limits():
    obs.observe("bidcraft_test_seconds", 1.0, labels={"user_id": "u-1"})
    obs.observe("bidcraft_test_seconds", 1.0, labels={f"k{i}": "v" for i in range(9)})
    obs.increment("bidcraft_test_total", labels={"token": "secret"})
    snap = obs.snapshot()
    assert "bidcraft_test_seconds|" not in snap["histograms"]
    assert snap["counters"]["bidcraft_metric_dropped_total|reason=high_cardinality_label"] == 2
    assert snap["counters"]["bidcraft_metric_dropped_total|reason=too_many_labels"] == 1


def test_label_value_length_limit():
    obs.observe("bidcraft_test_seconds", 1.0, labels={"kind": "x" * 129})
    assert obs.snapshot()["counters"]["bidcraft_metric_dropped_total|reason=invalid_label_value"] == 1


def test_metric_series_cap():
    for i in range(obs._MAX_METRIC_SERIES + 50):
        obs.increment(f"bidcraft_series_{i}_total")
    snap = obs.snapshot()
    assert len(snap["counters"]) <= obs._MAX_METRIC_SERIES + 1
    assert snap["counters"]["bidcraft_metric_dropped_total|reason=series_limit"] == 50


def test_long_run_simulation_fixed_memory():
    for _ in range(100_000):
        obs.observe("bidcraft_longrun_seconds", 0.1)
        obs.observe("bidcraft_longrun_seconds", 1.0)
        obs.increment("bidcraft_longrun_total")
    assert _state("bidcraft_longrun_seconds").count == 200_000
    assert len(_state("bidcraft_longrun_seconds").buckets) == len(obs._BUCKETS)


# ---------------------------------------------------------------- alert lifecycle


def _alert(name="queue_backlog", fingerprint=None):
    item = {
        "name": name, "severity": "WARN", "message": "backlog",
        "metric": "queued_jobs", "value": 60, "threshold": 50,
        "labels": {"rule": name, "severity": "WARN"},
    }
    if fingerprint:
        item["fingerprint"] = fingerprint
    else:
        item["fingerprint"] = obs.alert_fingerprint(item)
    return item


def test_fingerprint_is_stable_and_bounded(monkeypatch):
    assert obs.alert_fingerprint(_alert()) == obs.alert_fingerprint(_alert())
    assert obs.alert_fingerprint(_alert()) != obs.alert_fingerprint(_alert("other"))
    assert len(obs.alert_fingerprint(_alert())) == 16


def test_firing_dedup_and_recovery(monkeypatch):
    emitted = []
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])
    monkeypatch.setattr(obs, "emit_alert", lambda alert: emitted.append(alert) or True)

    obs.check_alerts(repeat_interval_seconds=10)
    obs.check_alerts(repeat_interval_seconds=10)
    assert len(emitted) == 1
    assert emitted[0]["event"] == "alert.firing"

    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    obs.check_alerts()
    assert len(emitted) == 2
    assert emitted[1]["event"] == "alert.resolved"
    assert emitted[1]["status"] == "RESOLVED"


def test_recovery_then_refire_is_new_lifecycle(monkeypatch):
    emitted = []
    monkeypatch.setattr(obs, "emit_alert", lambda alert: emitted.append(alert) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])
    obs.check_alerts(repeat_interval_seconds=9999)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    obs.check_alerts()
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])
    obs.check_alerts(repeat_interval_seconds=9999)
    assert [item["event"] for item in emitted] == [
        "alert.firing", "alert.resolved", "alert.firing"
    ]


def test_repeat_notification_after_interval(monkeypatch):
    emitted = []
    monkeypatch.setattr(obs, "emit_alert", lambda alert: emitted.append(alert) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])
    obs.check_alerts(repeat_interval_seconds=0)
    obs.check_alerts(repeat_interval_seconds=0)
    assert [item["event"] for item in emitted] == ["alert.firing", "alert.repeat"]


def test_webhook_timeout_does_not_block(monkeypatch):
    import httpx

    def slow(*args, **kwargs):
        raise httpx.TimeoutException("timeout")

    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setattr("httpx.post", slow)
    started = time.monotonic()
    assert obs.emit_alert(_alert()) is False
    assert time.monotonic() - started < 1.0
    assert obs.snapshot()["counters"]["bidcraft_alerts_sent_total|result=failure"] == 1


def test_alert_state_is_bounded(monkeypatch):
    monkeypatch.setattr(obs, "emit_alert", lambda alert: True)
    alerts = [_alert(name=f"rule-{i}") for i in range(obs._MAX_ALERT_STATES + 30)]
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: alerts)
    obs.check_alerts()
    assert len(obs._ALERT_STATES) <= obs._MAX_ALERT_STATES


def test_concurrent_alerts_single_firing(monkeypatch):
    emitted = []
    monkeypatch.setattr(obs, "emit_alert", lambda alert: emitted.append(alert) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])

    def worker():
        obs.check_alerts(repeat_interval_seconds=9999)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(emitted) == 1
