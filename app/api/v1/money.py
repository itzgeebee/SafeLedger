"""Preserve fixed-point tokens before FastAPI validates payment bodies."""

import json

from fastapi import Request
from fastapi.routing import APIRoute


class _Number(str):
    """A numeric JSON token, distinct from a quoted string."""


def _payment_object(fields: dict) -> dict:
    for name, value in fields.items():
        if isinstance(value, _Number):
            # Keep numeric dates and other non-money fields on normal JSON semantics.
            fields[name] = (
                str(value) if name in {"amount", "fee_amount"} else json.loads(value)
            )
    return fields


class PaymentRequest(Request):
    async def json(self):
        if not hasattr(self, "_json"):
            self._json = json.loads(
                await self.body(),
                parse_int=_Number,
                parse_float=_Number,
                parse_constant=_Number,
                object_hook=_payment_object,
            )
        return self._json


class PaymentRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if not self.body_field:
            return handler

        async def exact_body(request: Request):
            return await handler(PaymentRequest(request.scope, request.receive))

        return exact_body
