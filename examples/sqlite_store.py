"""Synthetic transfers only. The trusted host supplies identity and a local file."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from safeledger_engine import Conflict, Receipt, Transfer
from safeledger_engine.records import decode, encode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    tenant TEXT, id TEXT, owner TEXT NOT NULL, currency TEXT NOT NULL,
    balance INTEGER NOT NULL CHECK(typeof(balance)='integer' AND balance BETWEEN 0 AND 999999999999999999),
    is_fee INTEGER NOT NULL, PRIMARY KEY(tenant,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS fee_account ON accounts(tenant,currency) WHERE is_fee=1;
CREATE TABLE IF NOT EXISTS receipts (
    tenant TEXT, actor TEXT, key TEXT, id TEXT UNIQUE NOT NULL, terms TEXT NOT NULL,
    PRIMARY KEY(tenant,actor,key)
);
CREATE TABLE IF NOT EXISTS journal (
    receipt TEXT REFERENCES receipts(id), account TEXT NOT NULL, minor INTEGER NOT NULL,
    PRIMARY KEY(receipt,account)
);
"""


@dataclass(frozen=True)
class SQLiteStore:
    path: Path
    tenant: str
    actor: UUID
    fee_account: UUID

    def initialize(self, accounts: dict[UUID, tuple[UUID, str, int]]) -> None:
        """Seed disposable balances once, before starting writers."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_SCHEMA)
            db.executemany(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?)",
                [
                    (
                        self.tenant,
                        str(uid),
                        str(owner),
                        currency,
                        balance,
                        uid == self.fee_account,
                    )
                    for uid, (owner, currency, balance) in accounts.items()
                ],
            )

    async def post(self, command: Transfer) -> Receipt:
        result = await asyncio.to_thread(self._execute, command, True)
        if result is None:
            raise RuntimeError("Missing posting result")
        return result

    async def lookup(self, command: Transfer) -> Receipt | None:
        return await asyncio.to_thread(self._execute, command, False)

    def _execute(self, command: Transfer, write: bool) -> Receipt | None:
        if (command.tenant, command.actor) != (self.tenant, self.actor):
            raise PermissionError("Outside host scope")
        scope = (self.tenant, str(self.actor), command.key)
        terms = encode(command)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            # Serialize even the first read of an unused posting key.
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            prior = db.execute(
                "SELECT id, terms FROM receipts WHERE tenant=? AND actor=? AND key=?",
                scope,
            ).fetchone()
            if prior:
                saved = decode(json.loads(prior[1]))
                if saved != command:
                    raise Conflict("Changed terms")
                return Receipt(UUID(prior[0]), saved)
            if not write:
                return None

            uid = uuid4()
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?)",
                (*scope, str(uid), json.dumps(terms)),
            )
            for line in command.lines:
                account = str(line.account or self.fee_account)
                row = db.execute(
                    "SELECT owner,currency,balance,is_fee FROM accounts WHERE tenant=? AND id=?",
                    (self.tenant, account),
                ).fetchone()
                if (
                    not row
                    or row[1] != command.currency
                    or bool(row[3]) != (line.account is None)
                ):
                    raise ValueError("Invalid account, currency or fee route")
                if line.minor < 0 and row[0] != str(self.actor):
                    raise PermissionError("Source ownership required")
                if row[2] + line.minor < 0:
                    raise ValueError("Insufficient funds")
                db.execute(
                    "UPDATE accounts SET balance=balance+? WHERE tenant=? AND id=?",
                    (line.minor, self.tenant, account),
                )
                db.execute(
                    "INSERT INTO journal VALUES (?,?,?)",
                    (str(uid), account, line.minor),
                )
            return Receipt(uid, command)
