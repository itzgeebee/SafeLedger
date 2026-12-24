"""Async wallet client. Use one instance per tenant and credential."""

import re
from datetime import datetime
from decimal import Context, Decimal
from uuid import UUID

import httpx


class UnknownOutcome(httpx.TransportError):
    """A write may have committed. Recover with the original request and key."""

    category = "unknown_outcome"


class LedgerError(Exception):
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        self.category = {
            400: "validation",
            422: "validation",
            401: "authorization",
            403: "authorization",
            409: "conflict",
            429: "rate_limit",
        }.get(
            self.status,
            "unknown_outcome" if self.status >= 500 or self.status == 408 else "http",
        )
        self.code = response.headers.get("x-safeledger-error")
        if self.code == "INSUFFICIENT_FUNDS":
            self.category = "funds"
        self.request_id = response.headers.get("x-request-id")
        try:
            self.detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            self.detail = "Unexpected response"
        super().__init__(f"SafeLedger HTTP {self.status}: {self.detail}")


def _money(value: Decimal | str) -> str:
    if not isinstance(value, (Decimal, str)):
        raise TypeError("Use Decimal or a decimal string")
    if isinstance(value, str) and not re.fullmatch(
        r"[0-9]{1,16}(?:\.[0-9]{1,2})?", value
    ):
        raise ValueError("Expected an unsigned fixed-point decimal string")
    amount = Decimal(value)
    if (
        not amount.is_finite()
        or amount.is_signed()
        or amount.as_tuple().exponent < -2
        or amount.adjusted() > 15
    ):
        raise ValueError(
            "Expected a finite monetary amount with at most two decimal places"
        )
    return format(amount, "f")


def _key(value):
    if (
        not isinstance(value, str)
        or not value
        or value.strip() != value
        or len(value) > 128
        or not value.isascii()
        or not value.isprintable()
    ):
        raise ValueError("Invalid idempotency key")
    return value


def _validate_receipt(data, path, terms):
    def require(ok):
        if not ok:
            raise ValueError("Malformed or mismatched receipt")

    transfer = path in ("transfers", "transfers/receipt")
    for field in (
        "source_account_id",
        "destination_account_id",
        "transaction_id" if transfer else "id",
    ):
        require(
            isinstance(data.get(field), str) and str(UUID(data[field])) == data[field]
        )
        if field in terms:
            require(data[field] == terms[field])
    require(
        isinstance(data.get("created_at"), str)
        and datetime.fromisoformat(data["created_at"]).tzinfo is not None
    )
    require(
        isinstance(data.get("currency"), str)
        and data["currency"] == terms.get("currency", data["currency"])
        and len(data["currency"]) == 3
    )
    for name in (
        ("amount", "fee_amount")
        if transfer
        else ("amount", "captured_amount", "remaining_amount")
    ):
        require(isinstance(data.get(name), str))
        value = Decimal(_money(data[name]))
        if name in terms and not path.endswith("/capture"):
            require(value == Decimal(terms[name]))
    require(Decimal(data["amount"]) > 0)
    if transfer:
        require(data.get("status") == "SUCCESS")
        return
    status = data.get("status")
    require(status in ("reserved", "released", "captured", "expired"))
    if path.startswith("holds/") and path != "holds/receipt":
        require(data["id"] == path.split("/")[1])
    captured = Decimal(data["captured_amount"])
    total = Decimal(data["amount"])
    require(
        (captured == total if status == "captured" else captured < total)
        and Decimal(data["remaining_amount"])
        == (Context(prec=38).subtract(total, captured) if status == "reserved" else 0)
    )
    if path.endswith("/capture/receipt"):
        require(status in ("captured", "reserved") and captured > 0)
        require(
            isinstance(data.get("transaction_id"), str)
            and str(UUID(data["transaction_id"])) == data["transaction_id"]
        )
    if path.endswith("/capture"):
        require(
            status in ("reserved", "captured")
            and captured > 0
            and captured >= Decimal(terms.get("amount", "0"))
        )
    elif path.endswith("/release"):
        require(status == "released")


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
        if "Idempotency-Key" in kwargs.get("headers", {}):
            _key(kwargs["headers"]["Idempotency-Key"])
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            if method == "GET":
                raise
            raise UnknownOutcome(
                "Write outcome unknown",
                request=httpx.Request(method, self._http.base_url.join(path)),
            ) from exc
        if not response.is_success:
            raise LedgerError(response)
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Malformed receipt")
            if (
                method == "POST"
                or path == "transfers/receipt"
                or path.startswith("holds/")
            ):
                _validate_receipt(data, path, kwargs.get("json") or {})
            return data
        except ValueError as exc:
            if method == "GET":
                raise
            raise UnknownOutcome(
                "Unreadable write receipt", request=response.request
            ) from exc

    async def receipt(self, key: str) -> dict:
        result = await self._request(
            "GET", "transfers/receipt", headers={"Idempotency-Key": _key(key)}
        )
        for field in ("amount", "fee_amount"):
            result[field] = Decimal(result[field])
        return result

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
        _key(key)
        if not re.fullmatch("[A-Z]{3}", currency):
            raise ValueError("Expected uppercase currency")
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
            if (
                Context(prec=38).add(
                    Decimal(body["amount"]), Decimal(body["fee_amount"])
                )
                >= 10**16
            ):
                raise ValueError("Total debit exceeds NUMERIC(18,2)")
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

    async def hold_receipt(self, key: str) -> dict:
        return await self._lookup_hold("holds/receipt", key)

    async def capture_receipt(self, hold_id: UUID | str, key: str) -> dict:
        return await self._lookup_hold(
            f"holds/{UUID(str(hold_id))}/capture/receipt", key
        )

    async def _lookup_hold(self, path, key):
        result = await self._request(
            "GET", path, headers={"Idempotency-Key": _key(key)}
        )
        for field in ("amount", "captured_amount", "remaining_amount"):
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
            headers={"Idempotency-Key": _key(key)} if key is not None else {},
            json={"amount": _money(amount)} if amount is not None else None,
        )

    async def release(self, hold_id: UUID | str) -> dict:
        return await self._hold(hold_id, "/release")
