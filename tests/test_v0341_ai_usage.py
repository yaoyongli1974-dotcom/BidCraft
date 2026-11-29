"""v0.34.1 Phase 7 (GAP-05): persistent, failure-isolated AI usage tracking.

Usage is appended as an ``ai_usage`` JobEvent (append-only, no new migration).
The write must never fail the job or cause duplicate charging.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from bidcraft import jobs
from bidcraft.db import session_scope
from bidcraft.models import Job, JobEvent
from bidcraft.services import job_support

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
def session():
    with session_scope() as db:
        yield db


def _report(prompt=120, completion=30):
    return SimpleNamespace(usage={"prompt_tokens": prompt, "completion_tokens": completion})


def test_ai_usage_payload_is_structured_and_serializable():
    payload = job_support.ai_usage_payload(
        _report(),
        job_id="job-ai-1",
        provider="ollama",
        model="llama3",
        project_id="proj-1",
        duration_seconds=12.5,
        retries=2,
    )
    assert payload["job_id"] == "job-ai-1"
    assert payload["project_id"] == "proj-1"
    assert payload["provider"] == "ollama"
    assert payload["model"] == "llama3"
    assert payload["prompt_tokens"] == 120
    assert payload["completion_tokens"] == 30
    assert payload["total_tokens"] == 150
    assert payload["duration_seconds"] == 12.5
    assert payload["retries"] == 2
    assert payload["cost_estimate"] is None  # 无定价配置 → 不臆造成本


def test_ai_usage_cost_estimate_is_configurable(monkeypatch):
    monkeypatch.setitem(
        job_support.TOKEN_PRICING_PER_MILLION,
        "openai:gpt-x",
        (2.0, 6.0),
    )
    payload = job_support.ai_usage_payload(
        _report(1_000_000, 500_000), job_id="j", provider="openai", model="gpt-x"
    )
    assert payload["cost_estimate"] == pytest.approx(5.0)


def test_record_ai_usage_persists_queryable_event(session):
    event_id = job_support.record_ai_usage(
        "job-ai-2",
        _report(7, 3),
        db=session,
        provider="openai",
        model="gpt-x",
        project_id="proj-2",
        duration_seconds=1.25,
        retries=1,
    )
    assert event_id is not None
    session.commit()

    found = job_support.ai_usage_events("job-ai-2")
    assert len(found) == 1
    assert found[0]["prompt_tokens"] == 7
    assert found[0]["completion_tokens"] == 3
    assert found[0]["total_tokens"] == 10
    assert found[0]["provider"] == "openai"
    assert found[0]["model"] == "gpt-x"
    assert found[0]["project_id"] == "proj-2"
    assert found[0]["duration_seconds"] == 1.25
    assert found[0]["retries"] == 1

    # append-only: 不是任务状态列，也不与 Job.result 重复计费。
    row = session.get(JobEvent, event_id)
    assert row.kind == job_support.AI_USAGE_EVENT
    assert row.data["total_tokens"] == 10


def test_no_usage_or_empty_usage_creates_no_event(session):
    assert job_support.record_ai_usage("job-ai-3", _report(0, 0), db=session) is None
    assert (
        job_support.record_ai_usage(
            "job-ai-3", SimpleNamespace(usage={}), db=session
        )
        is None
    )
    session.commit()
    assert job_support.ai_usage_events("job-ai-3") == []


def test_usage_write_failure_is_isolated_and_job_can_still_succeed(session, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("usage backend down")

    monkeypatch.setattr(jobs, "publish_event", boom)
    assert job_support.record_ai_usage("job-ai-4", _report(9, 1), db=session) is None

    # 外层事务未被污染：任务完成写入仍然可以提交。
    session.add(Job(id="job-ai-4", kind="generation", status="done"))
    session.commit()
    with session_scope() as check:
        assert check.get(Job, "job-ai-4").status == "done"
        assert not list(check.scalars(select(JobEvent).where(JobEvent.job_id == "job-ai-4")))


def test_usage_flush_failure_rolls_back_only_savepoint(session):
    from sqlalchemy import event

    def fail_insert(mapper, connection, target):
        if target.kind == job_support.AI_USAGE_EVENT:
            raise RuntimeError("simulated flush failure")

    event.listen(JobEvent, "before_insert", fail_insert)
    try:
        assert job_support.record_ai_usage("job-ai-5", _report(5, 5), db=session) is None
        # SAVEPOINT 回滚后外层 session 仍可用。
        session.add(Job(id="job-ai-5", kind="generation", status="done"))
        session.commit()
    finally:
        event.remove(JobEvent, "before_insert", fail_insert)

    with session_scope() as check:
        assert check.get(Job, "job-ai-5").status == "done"
        assert job_support.ai_usage_events("job-ai-5") == []


def test_generation_worker_wires_usage_recording():
    from pathlib import Path

    source = (
        Path(__file__).parents[1] / "bidcraft" / "workers" / "generation.py"
    ).read_text(encoding="utf-8")
    assert "record_ai_usage(" in source
    assert "provider=getattr(client" in source
    assert "model=getattr(" in source
