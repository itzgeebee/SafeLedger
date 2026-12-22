"""Async wallet client. Use one instance per tenant and credential."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

import httpx


class LedgerError(Exception):
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        self.request_id = response.headers.get("x-request-id")
        try:
            self.detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            self.detail = "Unexpected response"
        super().__init__(f"SafeLedger HTTP {self.status}: {self.detail}")


def _money(value: Decimal | str) -> str:
    if not isinstance(value, (Decimal, str)):
        raise TypeError("Use Decimal or a decimal string")
    amount = Decimal(value)
    if (
        not amount.is_finite()
        or amount.as_tuple().exponent < -2
        or amount.adjusted() > 15
    ):
        raise ValueError(
            "Expected a finite monetary amount with at most two decimal places"
        )
    return format(amount, "f")


class Client:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        tenant: str = "default",
        timeout: float = 15,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        url = httpx.URL(base_url)
        if not url.host or url.userinfo or url.query or url.fragment or url.path != "/":
            raise ValueError("Use an origin without a path, query or credentials")
        if url.scheme != "https" and not (
            url.scheme == "http" and url.host in {"127.0.0.1", "localhost", "::1"}
        ):
            raise ValueError("HTTPS required outside loopback")
        if not api_key.startswith("sl_"):
            raise ValueError("Expected a SafeLedger API key")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api/v1/",
            timeout=timeout,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": f"Bearer {api_key}", "X-Tenant-ID": tenant},
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    async def aclose(self):
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        response = await self._http.request(method, path, **kwargs)
        if not response.is_success:
            raise LedgerError(response)
        return response.json()

    async def balance(self, account_id: UUID | str) -> dict:
        result = await self._request("GET", f"accounts/{UUID(str(account_id))}/balance")
        for name in ("balance", "book_balance", "available_balance", "held_balance"):
            result[name] = Decimal(result[name])
        return result

    async def statement(
        self,
        account_id: UUID | str,
        *,
        cursor: UUID | str | None = None,
        limit: int = 50,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict:
        params = {"limit": str(limit)}
        if cursor:
            params["cursor"] = str(cursor)
        for key, stamp in (("start", start), ("end", end)):
            if stamp is not None:
                params[key] = stamp.isoformat()
        result = await self._request(
            "GET", f"accounts/{UUID(str(account_id))}/statement", params=params
        )
        for entry in result["entries"]:
            entry["amount"] = Decimal(entry["amount"])
        return result

    async def _payment(
        self,
        path,
        source,
        destination,
        amount,
        currency,
        key,
        reference,
        fee=None,
        expires_at=None,
    ):
        if not key or not key.strip():
            raise ValueError("An idempotency key is required")
        body = {
            "source_account_id": str(UUID(str(source))),
            "destination_account_id": str(UUID(str(destination))),
            "amount": _money(amount),
            "currency": currency,
            "reference": reference,
        }
        if expires_at is not None:
            body["expires_at"] = expires_at
        if fee is not None:
            body["fee_amount"] = _money(fee)
        result = await self._request(
            "POST", path, headers={"Idempotency-Key": key}, json=body
        )
        for field in ("amount", "fee_amount", "captured_amount", "remaining_amount"):
            if field in result:
                result[field] = Decimal(result[field])
        return result

    async def transfer(
        self,
        source: UUID | str,
        destination: UUID | str,
        amount: Decimal | str,
        currency: str,
        *,
        key: str,
        reference: str | None = None,
        fee: Decimal | str = "0.00",
    ) -> dict:
        return await self._payment(
            "transfers", source, destination, amount, currency, key, reference, fee
        )

    async def reserve(
        self,
        source: UUID | str,
        destination: UUID | str,
        amount: Decimal | str,
        currency: str,
        *,
        key: str,
        reference: str | None = None,
        expires_at: str | None = None,
    ) -> dict:
        return await self._payment(
            "holds",
            source,
            destination,
            amount,
            currency,
            key,
            reference,
            expires_at=expires_at,
        )

    async def _hold(self, hold_id, action="", **options):
        result = await self._request(
            "POST" if action else "GET",
            f"holds/{UUID(str(hold_id))}{action}",
            **options,
        )
        for field in ("amount", "captured_amount", "remaining_amount"):
            if field in result:
                result[field] = Decimal(result[field])
        return result

    async def hold(self, hold_id: UUID | str) -> dict:
        return await self._hold(hold_id)

    async def capture(
        self,
        hold_id: UUID | str,
        *,
        amount: Decimal | str | None = None,
        key: str | None = None,
    ) -> dict:
        if amount is not None and (not key or not key.strip()):
            raise ValueError("Amount-based capture requires an idempotency key")
        return await self._hold(
            hold_id,
            "/capture",
            headers={"Idempotency-Key": key} if key else {},
            json={"amount": _money(amount)} if amount is not None else None,
        )

    async def release(self, hold_id: UUID | str) -> dict:
        return await self._hold(hold_id, "/release")
