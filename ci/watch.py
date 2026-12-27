"""Run independently of the ledger workers. One scheduled probe per tenant."""

import argparse
import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

import httpx
from sqlalchemy import text


async def snapshot(db, tenant, max_age=120):
    from app.db.tenants import check_binding
    from app.runtime import health

    await check_binding(db, tenant)
    workers = await health(db)
    row = (await db.execute(text("""
        SELECT (SELECT count(*) FROM balance_alerts) AS drift,
        (SELECT extract(epoch FROM seen_at)::float FROM worker_health
            WHERE name='reconcile') AS last_scan,
        extract(epoch FROM statement_timestamp())::float AS sampled,
        count(*) FILTER (WHERE failed_at IS NOT NULL) AS failed,
        count(*) FILTER (WHERE failed_at IS NULL) AS queued,
        greatest(0,extract(epoch FROM statement_timestamp() -
            min(created_at) FILTER (WHERE failed_at IS NULL)))::float AS oldest
        FROM outbox_events WHERE delivered_at IS NULL
    """))).mappings().one()
    alarms = {k for k, v in workers.items() if not v["healthy"]}
    if row["last_scan"] is None or not 0 <= row["sampled"] - row["last_scan"] <= 180:
        alarms.add("maintenance")
    if row["oldest"] > max_age:
        alarms.add("backlog")
    for key in ("drift", "failed"):
        if row[key]:
            alarms.add(key)
    return dict(row, workers=workers, tenant=tenant, alarms=sorted(alarms))


class Monitor:
    """Single poller. Persist edges before sending. Receiver deduplicates by ID and state."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS incidents(
              id TEXT PRIMARY KEY, tenant TEXT, reason TEXT, opened REAL,
              responder TEXT, acknowledged REAL, resolved REAL,
              notified INTEGER DEFAULT 0, cleared INTEGER DEFAULT 0)""")

    def ack(self, ident, responder):
        if not responder.strip():
            raise ValueError("Missing responder")
        with closing(sqlite3.connect(self.path)) as db, db:
            if not db.execute(
                "UPDATE incidents SET responder=?, acknowledged=? WHERE id=? AND acknowledged IS NULL",
                (responder, time.time(), ident),
            ).rowcount:
                raise ValueError("Unknown or already acknowledged incident")

    def poll(self, tenant, alarms, send):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE")
                active = {
                    r["reason"]: r["id"]
                    for r in db.execute(
                        "SELECT reason,id FROM incidents WHERE tenant=? AND resolved IS NULL",
                        (tenant,),
                    )
                }
                for reason in set(alarms) - active.keys():
                    db.execute(
                        "INSERT INTO incidents(id,tenant,reason,opened) VALUES (?,?,?,?)",
                        (uuid4().hex, tenant, reason, time.time()),
                    )
                for reason in active.keys() - set(alarms):
                    db.execute(
                        "UPDATE incidents SET resolved=? WHERE id=?",
                        (time.time(), active[reason]),
                    )
            for row in db.execute(
                "SELECT * FROM incidents WHERE tenant=? AND (notified=0 OR (resolved IS NOT NULL AND cleared=0)) ORDER BY opened",
                (tenant,),
            ).fetchall():
                event = {k: row[k] for k in ("id", "tenant", "reason", "opened")}
                if not row["notified"]:
                    send(dict(event, state="open"))
                    with db:
                        db.execute(
                            "UPDATE incidents SET notified=1 WHERE id=?", (row["id"],)
                        )
                if row["resolved"] is not None and not row["cleared"]:
                    send(
                        dict(
                            event,
                            state="resolved",
                            resolved=row["resolved"],
                            responder=row["responder"],
                            acknowledged=row["acknowledged"],
                        )
                    )
                    with db:
                        db.execute(
                            "UPDATE incidents SET cleared=1 WHERE id=?", (row["id"],)
                        )


async def probe(tenant):
    from app.db.db import AsyncSessionLocal

    async with asyncio.timeout(10), AsyncSessionLocal() as db:
        return await snapshot(db, tenant)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tenant")
    mode.add_argument("--ack", nargs=2, metavar=("ID", "RESPONDER"))
    args = parser.parse_args()
    monitor = Monitor(args.state)
    if args.ack:
        monitor.ack(*args.ack)
    else:
        url = httpx.URL(os.environ["ALERT_URL"])
        if url.scheme != "https" or not url.host or url.userinfo:
            raise ValueError("Expected an independent HTTPS receiver")

        def send(event):
            httpx.post(
                url,
                json=event,
                headers={"Authorization": "Bearer " + os.environ["ALERT_TOKEN"]},
                timeout=5,
                trust_env=False,
            ).raise_for_status()

        try:
            sample = asyncio.run(probe(args.tenant))
        except Exception:
            # An unavailable DB cannot prove that earlier alarms cleared.
            with closing(sqlite3.connect(args.state)) as db:
                prior = [
                    r[0]
                    for r in db.execute(
                        "SELECT reason FROM incidents WHERE tenant=? AND resolved IS NULL",
                        (args.tenant,),
                    )
                ]
            monitor.poll(args.tenant, [*prior, "probe"], send)
            raise
        print(json.dumps(sample))
        monitor.poll(args.tenant, sample["alarms"], send)
