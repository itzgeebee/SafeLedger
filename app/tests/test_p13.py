import json
from copy import deepcopy

import pytest
from sqlalchemy import text

from ci import readiness


def evidence():
    plan = dict(
        revision="a" * 40,
        deployment="isolated",
        schema="ce104890ab17",
        tenants={"default": 1, "west": 2},
        duration=60,
        owner="pilot-owner",
        approved_at=900,
        expires=2000,
        limits=dict.fromkeys(readiness.METRICS, 20),
    )
    item = dict(
        reviewer="reviewer", evidence="https://records.invalid/run13", run="run13"
    )
    report = {k: dict(item, passed=True) for k in readiness.REVIEWS}
    report.update({k: dict(item, observed=1, maximum=20) for k in readiness.METRICS})
    report.update(plan=deepcopy(plan), run="run13", start=1000, end=1060)
    return plan, report


def test_reject_stale_or_mismatched_pilot():
    plan, report = evidence()
    assert not readiness.pilot_gaps(plan, report, now=1100)
    assert readiness.pilot_gaps(plan, report, now=2001)
    report["plan"]["revision"] = "b" * 40
    assert readiness.pilot_gaps(plan, report, now=1100)


def test_reject_self_review_and_cross_run_metrics():
    plan, report = evidence()
    report["independent_review"]["reviewer"] = plan["owner"]
    assert readiness.pilot_gaps(plan, report, now=1100)
    plan, report = evidence()
    report["api_p99_ms"]["run"] = "other"
    assert readiness.pilot_gaps(plan, report, now=1100)


async def test_missing_scan_is_not_clean(isolated_sessions):
    from ci.watch import snapshot

    async with isolated_sessions() as db:
        result = await snapshot(db, "default")
    assert result["drift"] == 0 and result["last_scan"] is None
    assert set(result["alarms"]) == {"maintenance", "outbox"}


async def test_scan_success_recorded_even_outside_worker(isolated_sessions):
    from app.maintenance import reconcile

    await reconcile(isolated_sessions, "default")
    async with isolated_sessions() as db:
        assert await db.scalar(
            text("select seen_at from worker_health where name='reconcile'")
        )


def test_independent_alert_lifecycle_survives_restart(tmp_path):
    from ci.watch import Monitor

    path = tmp_path / "events.sqlite"
    sent = []
    m = Monitor(path)
    m.poll("west", ["outbox"], sent.append)
    Monitor(path).poll("west", ["outbox"], sent.append)
    assert len(sent) == 1
    m.ack(sent[0]["id"], "synthetic")
    m.poll("west", [], sent.append)
    assert [e["state"] for e in sent] == ["open", "resolved"]
    assert sent[1]["responder"] == "synthetic"


def test_alert_sink_failure_retries_same_id(tmp_path):
    from ci.watch import Monitor

    m = Monitor(tmp_path / "alerts")
    calls = []

    def failed(event):
        calls.append(event)
        raise OSError

    with pytest.raises(OSError):
        m.poll("default", ["maintenance"], failed)
    m.poll("default", [], calls.append)
    assert calls[0]["id"] == calls[1]["id"]
    assert calls[-1]["state"] == "resolved"


def test_recovery_compares_identities_not_totals():
    from ci.rehearsal import compare

    with pytest.raises(ValueError):
        compare({"orders": ["one"]}, {"orders": ["two"]})


def test_load_rejects_cross_tenant_receipts():
    from ci.rehearsal import verify_inbox

    with pytest.raises(ValueError):
        verify_inbox({"event": "digest"}, {"event": "wrong"})


@pytest.mark.parametrize(
    "field", ["deployment", "schema", "tenants", "owner", "limits"]
)
def test_disallow_changed_pilot_plan(field):
    plan, report = evidence()
    report["plan"][field] = None
    assert readiness.pilot_gaps(plan, report, now=1100)


def test_disallow_after_the_fact_limits():
    plan, report = evidence()
    report["recovery_seconds"]["maximum"] = 30
    assert readiness.pilot_gaps(plan, report, now=1100) == ["recovery_seconds"]
    report["end"] = 1059
    assert readiness.pilot_gaps(plan, report, now=1100) == ["window"]


def test_template_blocks_live_approval():
    from pathlib import Path

    plan = json.loads(Path("docs/pilot-plan.example.json").read_text())
    data = json.loads(Path("docs/live-evidence.example.json").read_text())
    assert readiness.pilot_gaps(plan, data, now=1100)
