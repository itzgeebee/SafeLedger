"""Single-tenant MySQL example. Use a dedicated connection per dispatcher."""

import hmac
import json
import re
import time
from uuid import uuid4


class Orders:
    def __init__(self, connection):
        self.db = connection
        with connection.cursor() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS orders (
                id CHAR(36) PRIMARY KEY, src CHAR(36) NOT NULL, dst CHAR(36) NOT NULL,
                amount DECIMAL(18,2) NOT NULL, currency CHAR(3) NOT NULL,
                posting CHAR(36) UNIQUE, state ENUM('pending','paid') NOT NULL DEFAULT 'pending'
            ) ENGINE=InnoDB""")
            c.execute("""CREATE TABLE IF NOT EXISTS receipts (
                event_id CHAR(36) PRIMARY KEY, posting CHAR(36) NOT NULL UNIQUE
            ) ENGINE=InnoDB""")

    def create(self, src, dst, amount, currency):
        from decimal import Decimal

        if (
            not isinstance(amount, str)
            or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,2})?", amount)
            or Decimal(amount) <= 0
        ):
            raise ValueError("Invalid amount")
        order = str(uuid4())
        with self.db.cursor() as c:
            c.execute(
                "INSERT INTO orders(id,src,dst,amount,currency) VALUES(%s,%s,%s,%s,%s)",
                (order, src, dst, amount, currency),
            )
        self.db.commit()
        return order

    async def send(self, api, order):
        with self.db.cursor() as c:
            c.execute(
                "SELECT src,dst,amount,currency FROM orders WHERE id=%s AND posting IS NULL",
                (order,),
            )
            terms = c.fetchone()
        if not terms:
            raise ValueError("Missing or already linked order")
        return await api.transfer(*terms, key=order, reference=order)

    def attach(self, order, posting):
        return self._link(posting, order=order)

    def receive(self, body, headers, secret):
        stamp = headers["X-SafeLedger-Timestamp"]
        expected = hmac.digest(secret, stamp.encode() + b"." + body, "sha256").hex()
        if (
            not hmac.compare_digest(expected, headers["X-SafeLedger-Signature"])
            or abs(time.time() - int(stamp)) > 300
        ):
            raise ValueError("Untrusted event")
        event = json.loads(body)
        if event["type"] != "journal.posted":
            return False
        return self._link(event["data"]["transaction_id"], event_id=event["id"])

    def _link(self, posting, *, order=None, event_id=None):
        # Either the signed event or the HTTP receipt can arrive first.
        self.db.begin()
        try:
            with self.db.cursor() as c:
                if order:
                    c.execute(
                        "UPDATE orders SET posting=%s WHERE id=%s AND posting IS NULL",
                        (posting, order),
                    )
                else:
                    c.execute(
                        """INSERT INTO receipts(event_id,posting) VALUES(%s,%s)
                        ON DUPLICATE KEY UPDATE event_id=receipts.event_id""",
                        (event_id, posting),
                    )
                c.execute(
                    """UPDATE orders JOIN receipts USING(posting)
                    SET orders.state='paid' WHERE orders.posting=%s AND orders.state='pending'""",
                    (posting,),
                )
                changed = c.rowcount
            self.db.commit()
            return changed == 1
        except Exception:
            self.db.rollback()
            raise
