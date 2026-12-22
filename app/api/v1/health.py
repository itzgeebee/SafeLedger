from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.db import get_db
from app.runtime import check_schema

router = APIRouter(tags=["Health"])


@router.get("/health")
async def health():
    """Basic health check - confirms app is running."""
    return {"status": "ok"}


@router.get("/health/ready")
async def readiness(db: AsyncSession = Depends(get_db)):
    await check_schema(db)
    return {"status": "ok", "database": "connected"}
