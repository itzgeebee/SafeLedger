"""Read-only operator views. Authorization is rechecked on every data request."""

from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.db import get_db
from app.middleware.auth import CurrentUser, verify_jwt
from app.middleware.rate_limit import rate_limit
from app.models import Hold, LedgerEntry, OutboxEvent, User
from app.models.ledger_entry import Journal

router = APIRouter(tags=["Operations"])
STATIC = Path(__file__).resolve().parents[2] / "operations"


@router.get("/ops", include_in_schema=False)
async def sign_in():
    return FileResponse(
        STATIC / "index.html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        },
    )


@router.get("/ops/{asset}", include_in_schema=False)
async def assets(asset: str):
    if asset not in {"console.css", "console.js"}:
        raise HTTPException(404)
    return FileResponse(STATIC / asset)


@router.get("/api/v1/operations", dependencies=[Depends(rate_limit)])
async def operations(
    response: Response,
    actor: CurrentUser = Depends(verify_jwt),
    db: AsyncSession = Depends(get_db),
    q: str = Query("", max_length=128),
):
    try:
        operator = await db.get(User, UUID(actor.user_id))
    except ValueError:
        operator = None
    if not operator or not operator.is_active or not operator.is_operator:
        raise HTTPException(403, "Operator role required")
    response.headers["Cache-Control"] = "no-store"
    tenant = db.info.get("tenant", "default")
    q = q.strip()
    try:
        identifier = UUID(q)
    except ValueError:
        identifier = None
    pending = Hold.status == "reserved"
    failed = OutboxEvent.failed_at.is_not(None)
    counts = (
        (
            await db.execute(
                select(
                    select(func.count())
                    .select_from(Journal)
                    .scalar_subquery()
                    .label("posted"),
                    select(func.count())
                    .select_from(Hold)
                    .where(pending)
                    .scalar_subquery()
                    .label("reserved"),
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(failed)
                    .scalar_subquery()
                    .label("failed"),
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.delivered_at.is_(None), ~failed)
                    .scalar_subquery()
                    .label("queued"),
                )
            )
        )
        .mappings()
        .one()
    )
    totals = await db.execute(
        select(Hold.currency, func.sum(Hold.amount))
        .where(pending)
        .group_by(Hold.currency)
        .order_by(Hold.currency)
    )
    journal = select(Journal)
    holds = select(Hold)
    failures = select(OutboxEvent).where(failed)
    if q:
        journal = journal.where(
            or_(
                Journal.reference == q,
                Journal.transaction_id == identifier if identifier else False,
            )
        )
        holds = holds.where(
            or_(
                Hold.reference == q,
                Hold.id == identifier if identifier else False,
                Hold.transaction_id == identifier if identifier else False,
            )
        )
        failures = failures.where(
            or_(
                OutboxEvent.id == identifier if identifier else False,
                OutboxEvent.payload["transaction_id"].astext == q,
                OutboxEvent.payload["hold_id"].astext == q,
            )
        )
    else:
        holds = holds.where(pending)
    postings = (
        await db.scalars(
            journal.order_by(
                Journal.created_at.desc(), Journal.transaction_id.desc()
            ).limit(25)
        )
    ).all()
    legs = {j.transaction_id: [] for j in postings}
    if legs:
        for e in await db.scalars(
            select(LedgerEntry)
            .where(LedgerEntry.transaction_id.in_(legs.keys()))
            .order_by(LedgerEntry.entry_type.desc(), LedgerEntry.id)
        ):
            legs[e.transaction_id].append(
                dict(
                    side=e.entry_type,
                    amount=str(e.amount),
                    currency=e.currency,
                    account=e.account_id,
                )
            )
    return dict(
        tenant=tenant,
        counts=dict(counts),
        held={c: str(n) for c, n in totals},
        postings=[
            dict(
                id=j.transaction_id,
                reference=j.reference,
                operation=j.operation,
                time=j.created_at,
                reversal_of=j.reversal_of,
                entries=legs[j.transaction_id],
            )
            for j in postings
        ],
        holds=[
            dict(
                id=h.id,
                reference=h.reference,
                status=h.status,
                amount=str(h.amount),
                currency=h.currency,
                time=h.created_at,
                transaction_id=h.transaction_id,
                source=h.source_account_id,
                destination=h.destination_account_id,
            )
            for h in await db.scalars(
                holds.order_by(Hold.created_at.desc(), Hold.id.desc()).limit(25)
            )
        ],
        failures=[
            dict(
                id=e.id,
                kind=e.kind,
                time=e.failed_at,
                attempts=e.attempts,
                error=e.last_error,
                transaction_id=e.payload.get("transaction_id"),
                hold_id=e.payload.get("hold_id"),
            )
            for e in await db.scalars(
                failures.order_by(
                    OutboxEvent.failed_at.desc(), OutboxEvent.id.desc()
                ).limit(25)
            )
        ],
    )
