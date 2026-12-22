-- Read-only. A healthy ledger returns no rows.
WITH totals AS (
    SELECT account_id, currency,
           SUM(CASE WHEN entry_type = 'CREDIT' THEN amount ELSE -amount END) AS expected
    FROM ledger_entries GROUP BY account_id, currency
)
SELECT account_id, currency, COALESCE(expected, 0) AS ledger_balance,
       balance AS cached_balance
FROM totals FULL JOIN balances USING (account_id, currency)
WHERE balance IS DISTINCT FROM COALESCE(expected, 0)
ORDER BY account_id, currency;
