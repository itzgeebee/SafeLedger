from sqlalchemy import select

from ..models import TenantBinding


async def check_binding(db, tenant):
    if (await db.execute(select(TenantBinding.name))).scalar_one() != tenant:
        raise PermissionError("Tenant binding mismatch")
    db.info["tenant"] = tenant
