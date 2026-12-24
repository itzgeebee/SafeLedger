"""Installed host only. Preserve the same command across upgrades and rollback."""

import asyncio
import importlib.util
import sys
from dataclasses import replace
from decimal import Decimal
from importlib.metadata import version
from uuid import UUID

from safeledger_engine import Engine, Transfer
from safeledger_postgres import Actor, PostgresStore
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main(url, expected, phase):
    assert not importlib.util.find_spec("app") and not importlib.util.find_spec(
        "fastapi"
    )
    assert version("safeledger-engine") == version("safeledger-postgres") == expected
    pool = create_async_engine(url)
    sessions = async_sessionmaker(pool, expire_on_commit=False)
    actor = Actor(str(UUID(int=1)), frozenset({"transfers:read", "transfers:write"}))
    cmd = Transfer(
        tenant="default",
        actor=UUID(int=1),
        source=UUID(int=1),
        destination=UUID(int=2),
        amount=Decimal("2.00"),
        fee=Decimal("0.25"),
        currency="NGN",
        key="pilot",
    )
    async with sessions.begin() as db:
        store = PostgresStore(db, actor, "default")
        result = await Engine(store).post(cmd)
        if phase == "seed":
            await db.execute(
                text("INSERT INTO pilot_order VALUES ('pilot',:id)"),
                {"id": result.transaction_id},
            )
            hold = await store.reserve(
                cmd.source, cmd.destination, Decimal("3"), "NGN", key="reserve"
            )
            await store.capture(hold.id, Decimal("1"), key="capture")
        hold = await store.receipt("reserve")
        original = await store.receipt("capture", hold_id=hold.id)
        assert await store.capture(hold.id, Decimal("1"), key="capture") == original
        assert original.remaining_amount == 2
        assert (
            await db.scalar(text("SELECT posting FROM pilot_order WHERE id='pilot'"))
            == result.transaction_id
        )
    if phase == "upgrade":
        from safeledger_engine.records import decode, encode
        from safeledger_postgres import transaction

        async with transaction(sessions, actor, "default") as store:
            assert await Engine(store).lookup(decode(encode(cmd))) == result
    if phase != "seed":
        async with sessions.begin() as db:
            store = PostgresStore(db, actor, "default")
            new = await store.post(replace(cmd, key="candidate"))
            if phase == "upgrade":
                await db.execute(
                    text(
                        "insert into pilot_order values ('candidate', :id) on conflict do nothing"
                    ),
                    {"id": new.transaction_id},
                )
            assert (
                await db.scalar(
                    text("select posting from pilot_order where id='candidate'")
                )
                == new.transaction_id
            )
    extra = int(phase != "seed")
    async with sessions.begin() as db:
        assert await db.scalar(text("select count(*) from journal")) == 3 + extra
        assert (
            await db.scalar(text("select count(*) from ledger_entries"))
            == 7 + 3 * extra
        )
        assert await db.scalar(text("select count(*) from outbox_events")) == 5 + extra
    await pool.dispose()
    print(phase, expected, result.transaction_id, original.transaction_id)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
