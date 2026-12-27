"""Check a pilot evidence record. An operator still reviews every linked record."""

import json
from pathlib import Path

REVIEWS = (
    "customer_workload",
    "failover",
    "point_in_time_restore",
    "incident_response",
    "alert_delivery",
    "independent_review",
    "tenant_contention",
)
METRICS = ("api_p99_ms", "webhook_p99_ms", "recovery_seconds", "data_loss_seconds")


def gaps(record):
    missing = []
    for name in (*REVIEWS, *METRICS):
        item = record.get(name)
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item[key].strip()
            for key in ("reviewer", "evidence")
        ):
            missing.append(name)
            continue
        if name in REVIEWS:
            if item.get("passed") is not True:
                missing.append(name)
        else:
            values = [item.get("observed"), item.get("maximum")]
            if (
                not all(type(v) in (int, float) and 0 <= v < 1e15 for v in values)
                or values[0] > values[1]
            ):
                missing.append(name)
    return missing


def pilot_gaps(plan, report, *, now):
    """Compare a measured run with a separately supplied, pre-agreed plan."""
    import re

    if not isinstance(plan, dict) or not isinstance(report, dict):
        return ["format"]

    def positive(x):
        return type(x) in (int, float) and 0 < x < 1e15

    def label(x):
        return isinstance(x, str) and bool(x.strip())

    tenants = plan.get("tenants")
    limits = plan.get("limits")
    if not (
        report.get("plan") == plan
        and label(plan.get("revision"))
        and re.fullmatch("[0-9a-f]{40}", plan["revision"])
        and all(label(plan.get(k)) for k in ("deployment", "owner", "schema"))
        and isinstance(tenants, dict)
        and len(tenants) >= 2
        and all(label(k) and positive(v) for k, v in tenants.items())
        and isinstance(limits, dict)
        and set(limits) == set(METRICS)
        and all(type(x) in (int, float) and 0 <= x < 1e15 for x in limits.values())
    ):
        return ["plan"]
    start, end = report.get("start"), report.get("end")
    if not (
        all(
            positive(x)
            for x in (
                start,
                end,
                plan.get("approved_at"),
                plan.get("expires"),
                plan.get("duration"),
            )
        )
        and plan["approved_at"] <= start < end <= now < plan["expires"]
        and end - start >= plan["duration"]
        and label(report.get("run"))
    ):
        return ["window"]
    missing = gaps(report)
    for key in (*REVIEWS, *METRICS):
        if key in missing:
            continue
        item = report[key]
        if (
            item.get("run") != report["run"]
            or not re.fullmatch(r"https://[^/\s]+/\S+", item["evidence"])
            or key in METRICS
            and item["maximum"] != limits[key]
            or key == "independent_review"
            and item["reviewer"].strip().casefold() == plan["owner"].strip().casefold()
        ):
            missing.append(key)
    return missing


if __name__ == "__main__":
    import argparse
    import time

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    outstanding = pilot_gaps(
        json.loads(args.plan.read_text()),
        json.loads(args.report.read_text()),
        now=time.time(),
    )
    if outstanding:
        raise SystemExit("Live use blocked pending " + ", ".join(outstanding))
    print("Evidence fields complete. Human review required before live use.")
