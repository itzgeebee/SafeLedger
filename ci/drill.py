"""Run with python -m ci.drill on a disposable local PostgreSQL cluster."""

import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
from statistics import median, quantiles
from time import perf_counter
from uuid import uuid4

from sqlalchemy.engine import make_url


def command(*args):
    subprocess.run(args, check=True)


async def exercise():
    from sqlalchemy import select, text

    from app.db.db import AsyncSessionLocal as sessions
    from app.db.db import engine
    from app.infrastructure.repositories.balance_repo import BalanceRepository
    from app.maintenance import SCAN
    from app.models import Account
    from app.schemas.hold import CaptureRequest
    from app.schemas.transfer import TransferRequest
    from app.services.balance_service import BalanceService
    from app.services.holds import HoldService
    from app.services.transfer_service import TransferService
    from app.tests.test_payments import owner, terms
    from app.tests.test_posting_integrity import funded_accounts

    async with sessions.begin() as db:
        src, dst = await funded_accounts(db)
        for account in await db.scalars(select(Account.id).with_for_update()):
            await BalanceRepository(db).initialize(account, "NGN")
        service = HoldService(db, owner(src))
        hold = await service.reserve(terms(src, dst), "order")
        await service.finish(
            hold.id, capture=True, key="first", request=CaptureRequest(amount="10.00")
        )
    gate = asyncio.Semaphore(8)

    async def post(i):
        async with gate:
            start = perf_counter()
            async with sessions.begin() as db:
                await TransferService(db, actor=owner(src)).execute(
                    payload=TransferRequest(
                        source_account_id=src,
                        destination_account_id=dst,
                        amount="0.10",
                        currency="NGN",
                    ),
                    idempotency_key=str(i),
                )
            return 1000 * (perf_counter() - start)

    start = perf_counter()
    times = await asyncio.gather(*(post(i) for i in range(100)))
    print(
        f"8 clients, 100 postings, {100 / (perf_counter() - start):.1f} TPS, p95 {quantiles(times, n=20)[18]:.2f} ms"
    )
    async with sessions.begin() as db:
        service = BalanceService(db)
        assert await service.snapshot(src, "NGN") == (80, 50)
        assert await service.snapshot(dst, "NGN") == (20, 0)
        assert not (await db.execute(SCAN)).all()
        await db.execute(
            text(
                "CREATE TEMP TABLE ledger_entries (LIKE public.ledger_entries INCLUDING INDEXES) ON COMMIT DROP"
            )
        )
        for n in [100, 10000, 100000]:
            account = uuid4()
            await db.execute(
                text(
                    """INSERT INTO ledger_entries(id,transaction_id,account_id,amount,entry_type,currency,created_at)
            SELECT gen_random_uuid(),gen_random_uuid(),:a,1,CASE WHEN i%2=0 THEN 'CREDIT' ELSE 'DEBIT' END,'NGN',now() FROM generate_series(1,:n) i"""
                ),
                dict(a=account, n=n),
            )
            await db.execute(text("ANALYZE ledger_entries"))
            assert await service.snapshot(account, "NGN") == (0, 0)
            samples = []
            for _ in range(15):
                start = perf_counter()
                await service.snapshot(account, "NGN")
                samples.append(1000 * (perf_counter() - start))
            print(n, "entries, median ms", round(median(samples), 2))
    if seconds := os.getenv("P6_SECONDS"):
        from ci.recovery import exercise as recovery

        await recovery(sessions, src, dst, int(seconds))
    await engine.dispose()


def snapshot(name, prefix=()):
    result = {}
    for table in (
        "tenant_binding",
        "accounts",
        "journal",
        "ledger_entries",
        "balances",
        "holds",
        "hold_captures",
        "idempotency_keys",
        "outbox_events",
    ):
        result[table] = subprocess.check_output(
            [
                *prefix,
                "psql",
                "-U",
                os.environ["PGUSER"],
                "-qXAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                name,
                "-c",
                f"""SET TIME ZONE 'UTC'; SELECT to_jsonb(t)::text FROM {table} t
                    ORDER BY to_jsonb(t)::text COLLATE "C" """,
            ]
        )
        assert result[table].strip(), table
    return result


def main():
    url = make_url(os.environ["DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1"} or not url.username:
        raise ValueError("Only disposable local PostgreSQL is supported")
    os.environ.update(
        PGHOST=url.host,
        PGPORT=str(url.port or 5432),
        PGUSER=url.username,
        PGPASSWORD=url.password or "",
        PGDATABASE="postgres",
    )
    source = "drill_" + uuid4().hex
    target = source + "_restore"
    created = []
    try:
        for name in (source, target):
            command("createdb", name)
            created.append(name)
        os.environ["DATABASE_URL"] = url.set(database=source).render_as_string(
            hide_password=False
        )
        import sys

        for rev in ["ab134a613c21", "head"]:
            command(sys.executable, "-m", "alembic", "upgrade", rev)
        command(sys.executable, "-m", "alembic", "check")
        asyncio.run(exercise())
        # CI uses the server's own utilities so archive SQL matches the server.
        prefix = []
        if container := os.getenv("DRILL_POSTGRES_CONTAINER"):
            prefix = ["docker", "exec", "-i", container]
        with tempfile.TemporaryFile() as archive:
            subprocess.run(
                [*prefix, "pg_dump", "-U", url.username, "-Fc", source],
                stdout=archive,
                check=True,
            )
            if clean := os.getenv("P6_EMPTY_POSTGRES"):
                remote = ["docker", "exec", "-i", clean]
                command(*remote, "createdb", "-U", url.username, target)
                archive.seek(0)
                started = perf_counter()
                subprocess.run(
                    [
                        *remote,
                        "pg_restore",
                        "-U",
                        url.username,
                        "-e",
                        "-1",
                        "-d",
                        target,
                    ],
                    stdin=archive,
                    check=True,
                )
                before, after = snapshot(source), snapshot(target, remote)
                for table, data in before.items():
                    assert data == after[table], f"Restore mismatch in {table}"
                assert not subprocess.check_output(
                    [
                        *remote,
                        "psql",
                        "-U",
                        url.username,
                        "-qXAt",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-d",
                        target,
                    ],
                    input=Path("app/db/reconcile.sql").read_bytes(),
                ).strip()
                print(
                    "Clean cluster restore verified in",
                    round(perf_counter() - started, 3),
                    "seconds",
                )
                command(*remote, "dropdb", "-U", url.username, target)
            archive.seek(0)
            start = perf_counter()
            subprocess.run(
                [
                    *prefix,
                    "pg_restore",
                    "-U",
                    url.username,
                    "--exit-on-error",
                    "--single-transaction",
                    "-d",
                    target,
                ],
                stdin=archive,
                check=True,
            )
            assert snapshot(source) == snapshot(target)
            assert not subprocess.check_output(
                [
                    "psql",
                    "-qXAt",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-d",
                    target,
                    "-f",
                    "app/db/reconcile.sql",
                ]
            ).strip()
            print(
                f"Restore verified across nine tables in {perf_counter() - start:.2f}s"
            )
    finally:
        for name in created:
            command("dropdb", name)


if __name__ == "__main__":
    main()
