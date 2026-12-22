from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entry_type import EntryType
from app.domain.exceptions import (
    DuplicateTransactionError,
    InvalidReversalError,
    UnauthorizedActionError,
)
from app.domain.ledger import Ledger
from app.infrastructure.repositories.accounts_repo import AccountsRepository
from app.infrastructure.repositories.idempotency_repo import IdempotencyRepository
from app.infrastructure.repositories.ledger_query_repo import LedgerQueryRepository
from app.infrastructure.repositories.ledger_repo import LedgerRepository
from app.middleware.auth import CurrentUser
from app.schemas.transfer import TransferResponse
from app.services.balance_service import BalanceService
from app.services.idempotency_service import IdempotencyService


class ReversalService:
    def __init__(self, session: AsyncSession, *, actor: CurrentUser):
        self.actor = actor
        self.session = session

        self.accounts_repo = AccountsRepository(session)
        self.ledger_repo = LedgerRepository(session)
        self.query_repo = LedgerQueryRepository(session)
        self.idempotency_repo = IdempotencyRepository(session)
        self.idempotency_service = IdempotencyService(self.idempotency_repo)
        self.balance_service = BalanceService(session)

    async def execute(
        self,
        *,
        original_transaction_id: UUID,
        idempotency_key: str,
    ) -> TransferResponse:
        response, _ = await self.execute_with_outcome(
            original_transaction_id=original_transaction_id,
            idempotency_key=idempotency_key,
        )
        return response

    async def execute_with_outcome(
        self,
        *,
        original_transaction_id: UUID,
        idempotency_key: str,
    ) -> tuple[TransferResponse, bool]:
        """Return the result and whether it was replayed, for audit attribution."""
        if not self.actor.has_scope("transfers:reverse"):
            raise UnauthorizedActionError("Reversal scope required")
        scope = f"reversal:{self.actor.user_id}"
        payload = {"original_transaction_id": str(original_transaction_id)}

        # -----------------------------
        # Perform all operations within a single DB transaction
        # to ensure ACID properties for reversals.
        # -----------------------------

        # Standardize transaction initiation.
        use_nested = getattr(self.session, "in_transaction", lambda: False)()
        tx_context = self.session.begin_nested() if use_nested else self.session.begin()

        async with tx_context:
            # Check idempotency inside transaction for safety
            existing = await self.idempotency_service.check_or_fail(
                key=idempotency_key,
                scope=scope,
                payload=payload,
            )

            if existing and existing.response_body:
                return TransferResponse.model_validate_json(
                    existing.response_body
                ), True

            # Fetch original transaction
            original_tx = await self.query_repo.get_transaction(original_transaction_id)

            # Check if this transaction was already reversed
            # by looking for a reversal idempotency key with this transaction ID
            existing_reversal = await self.idempotency_repo.get_existing(
                key=f"reversal:{original_transaction_id}",
                scope="reversal_check",
            )
            if existing_reversal:
                raise InvalidReversalError(
                    f"Transaction {original_transaction_id} has already been reversed"
                )

            # Generate reversal transaction
            reversal_tx = Ledger.reversal(original_tx)

            # Collect all account IDs involved in the reversal
            account_ids = list({entry.account_id for entry in reversal_tx.entries})
            account_ids = sorted(account_ids, key=lambda x: str(x))

            # Lock accounts to prevent concurrent modifications
            locked_accounts = await self.accounts_repo.get_accounts_for_update(
                account_ids
            )

            # A concurrent reversal may have committed while we waited.
            if await self.idempotency_repo.get_existing(
                key=f"reversal:{original_transaction_id}", scope="reversal_check"
            ):
                replay = await self.idempotency_service.check_or_fail(
                    key=idempotency_key,
                    scope=scope,
                    payload=payload,
                )
                if replay and replay.response_body:
                    return TransferResponse.model_validate_json(
                        replay.response_body
                    ), True
                raise InvalidReversalError("Transaction has already been reversed")

            # Validate that the account being debited has sufficient funds
            for entry in reversal_tx.entries:
                if entry.entry_type == EntryType.DEBIT:
                    acc = locked_accounts.get(entry.account_id)
                    await self.balance_service.ensure_sufficient_funds(
                        account_id=entry.account_id,
                        currency=entry.currency,
                        required_amount=entry.amount,
                        account_type=acc.account_type if acc else "USER",
                    )

            # Reserve idempotency key before persisting
            reservation = await self.idempotency_service.record(
                key=idempotency_key,
                scope=scope,
                payload=payload,
                response_body=None,
            )

            record, created = reservation
            if not created:
                if record.response_body:
                    return TransferResponse.model_validate_json(
                        record.response_body
                    ), True
                raise DuplicateTransactionError(
                    "Idempotency key already reserved by another in-flight transaction"
                )

            # A fee refunds from the system account. Query order is undefined.
            debits = [
                leg for leg in reversal_tx.entries if leg.entry_type == EntryType.DEBIT
            ]
            credits = [
                leg for leg in reversal_tx.entries if leg.entry_type == EntryType.CREDIT
            ]
            principal = [
                leg
                for leg in debits
                if len(debits) == 1
                or locked_accounts[leg.account_id].account_type != "SYSTEM"
            ]
            if len(credits) != 1 or len(principal) != 1:
                raise InvalidReversalError("Ambiguous principal or fee legs")
            source_account_id = principal[0].account_id
            destination_account_id = credits[0].account_id
            amount = principal[0].amount
            fee_amount = credits[0].amount - amount

            # Persist reversal ledger entries
            await self.ledger_repo.persist_transaction(
                reversal_tx,
                actor_id=self.actor.user_id,
                operation="reversal",
                reversal_of=original_transaction_id,
            )

            response = TransferResponse(
                transaction_id=reversal_tx.transaction_id,
                source_account_id=source_account_id,
                destination_account_id=destination_account_id,
                amount=amount,
                fee_amount=fee_amount,
                currency=original_tx.entries[0].currency,
                status="REVERSED",
                created_at=datetime.now(UTC),
            )

            # Mark original transaction as reversed to prevent double-reversal
            await self.idempotency_repo.store_new(
                key=f"reversal:{original_transaction_id}",
                scope="reversal_check",
                payload={"reversal_tx_id": str(reversal_tx.transaction_id)},
                response_body=None,
            )

            # Update idempotency record with final response
            await self.idempotency_service.record(
                key=idempotency_key,
                scope=scope,
                payload=payload,
                response_body=response.model_dump_json(),
            )

        return response, False
