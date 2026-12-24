# Business integrations

For a shared PostgreSQL transaction see [host recovery](P10.md).
Install `safeledger-postgres==0.5.0` for embedding or `safeledger-client==0.5.0`
for HTTP. Review [the payment input rules](P12.md) before upgrading.
For cross-language records use [the v1 transfer schema](../contracts/transfer-v1.schema.json).
 HTTP clients
can recover the current reservation with `hold_receipt(key)` and an original
capture with `capture_receipt(hold_id, key)`. The TypeScript equivalents are
`holdReceipt` and `captureReceipt`. These calls introduced in v0.4.0 require transfers:read
and the original tenant and owner. Preserve the original terms on retry.

## Database and routing

A tenant has its own users, credentials, accounts, journal, holds, idempotency
records, audits and outbox. The API shares a process, signing secret and IP
rate limiter across tenants. Use separate deployments for independent trust
boundaries. Tenant names select a configured database. They do not grant access.

1. Back up each database. Pause the API and workers. Set `DATABASE_URL` to one
   PostgreSQL asyncpg URL at a time. Run `alembic upgrade head` and
   `alembic check` per database. Use `app/db/seed_accounts.sql` on new databases.
   Revision `e0f53ac127d4` binds each database to `default` initially.
2. Keep the original database bound to `default`. For a new business, create
   a fresh database and a dedicated role. In that new database only, set the
   binding before enabling traffic. Example for a tenant named `west`:

   ```sql
   UPDATE tenant_binding SET name = 'west'
   WHERE singleton AND name = 'default'
   RETURNING name;
   ```

   Verify that exactly one row changed. Keep binding changes and operator
   grants restricted to the provisioning role. Never reuse a tenant name for
   another business or repoint an active database.
3. Restore the API's `DATABASE_URL` to the default database. Supply the optional
   `TENANT_DATABASES` environment variable through your secret store. Example
   shape with placeholder URLs:

   ```json
   {"west":"postgresql+asyncpg://west_app@db.example/west"}
   ```

   Use lowercase names starting with a letter and up to 48 characters
   including digits, underscores and hyphens. Budget for one pool per tenant
   per API process. Use a strong, unique `SECRET_KEY` and `ENV=production`.
4. Start the API. Check `GET /health/ready` with `X-Tenant-ID: west` and
   repeat for every tenant. The header defaults to `default` when omitted.
   Unknown or repeated selectors return 400. A mismatched binding returns 503.
   Login tokens carry the tenant. Older unscoped tokens work only on default.
5. Run [one outbox worker configuration](PAYMENTS.md) per tenant with its own
   `DATABASE_URL`, `OUTBOX_TENANT`, `OUTBOX_URL` and `OUTBOX_SECRET`. The worker
   checks its binding before delivering. A worker does not fan out across the
   API's tenant map.

Registration remains self-service in each configured database. Restrict
registration at ingress for invitation-only deployments. Maintain the same
tenant header throughout authentication and all subsequent API calls. Serve
the API and dashboard over HTTPS. Downgrading removes the bindings, operator
flags and API keys. Stop traffic first and plan to reissue credentials.

## Issue and revoke keys

Use the owner's login JWT as a bearer token for these routes. Include the
tenant selector. An API key cannot issue or revoke keys.

| Method and path | Behavior |
| --- | --- |
| POST /api/v1/api-keys | Return the credential once with its ID and metadata |
| GET /api/v1/api-keys | List only the owner's metadata, including expiry and revocation |
| DELETE /api/v1/api-keys/{id} | Revoke the key. Repeating deletion returns 204 |

Example request body:

```json
{"label":"Orders","scopes":["accounts:read","transfers:read","transfers:write"],"expires_in_days":30}
```

The owner can delegate only scopes already granted. Select only those needed.
Expiry defaults to 90 days and accepts 1–365 days. Store the returned
`secret` in a secret manager immediately. Only a tenant-bound digest is kept.
Issuance and revocation are audited. Rotate by issuing a replacement, switching
the integration and revoking the old ID. Revocation applies to new requests.
Logout invalidates the login session separately.

| Scope | Operations |
| --- | --- |
| accounts:read | Read the owner's accounts and balances |
| transfers:read | Read account statements and individual holds |
| transfers:write | Submit transfers, reserve funds, capture and release |

Send `Authorization: Bearer <secret>` and the matching tenant header. Keys
inherit owner boundaries and cannot access reversals, account administration,
authentication management or the operations dashboard. Invalid, expired,
revoked or disabled-owner keys return 401. Missing permissions return 403.
Keys for the same owner share that owner's idempotency namespace.

## Operator access

Open `/ops` to sign in with tenant name, email and password. The sign-in page
is public. The dashboard and event redelivery API requires an active user with the operator
flag in the selected database. Registration never grants this flag.

A database administrator can grant a reviewed user access after confirming the
tenant and user ID. With psql variables set to the intended values:

```sql
UPDATE users SET is_operator = true
WHERE id = :'user_id'::uuid AND is_active
  AND EXISTS (SELECT 1 FROM tenant_binding WHERE name = :'tenant')
RETURNING id, is_operator;
```

Check that exactly one intended row changed. Set the flag to false to remove
access. The dashboard checks it on every refresh and keeps the session token
in page memory. Operator access allows viewing other users' financial activity
in this tenant. It does not grant additional posting privileges.

The cards show tenant-wide totals. Each tab displays up to 25 records.
Select an ID for details. Search by exact reference or transaction, hold or
event UUID. A reference filters postings and holds. Failed event lookup uses
event, transaction or hold IDs. Clear the search to return to recent activity.
Refresh for updated values. Counts and rows can change between queries.
