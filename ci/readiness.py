"""Check a pilot evidence record. An operator still reviews every linked record."""

import json
import math
import sys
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
                not all(
                    type(v) in (int, float) and math.isfinite(v) and v >= 0
                    for v in values
                )
                or values[0] > values[1]
            ):
                missing.append(name)
    return missing


if __name__ == "__main__":
    outstanding = gaps(json.loads(Path(sys.argv[1]).read_text()))
    if outstanding:
        raise SystemExit("Live use blocked pending " + ", ".join(outstanding))
    print("Evidence fields complete. Human review required before live use.")
