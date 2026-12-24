# SafeLedger PostgreSQL adapter

Install `safeledger-postgres==0.5.0` from PyPI or use matching release wheels.
Use `transaction` to share an order commit and `PostgresStore.lookup` to recover a transfer.

```sh
python -m pip install ./safeledger_engine-0.5.0-*.whl ./safeledger_postgres-0.5.0-*.whl
```

The adapter uses SQLAlchemy async sessions, asyncpg and Pydantic. It does not
require the web server or JWT settings. Hosts must authenticate callers,
derive scopes and tenant names from trusted configuration, apply migrations
and run the outbox and maintenance services separately. A receipt becomes
durable when the host commits. Use synthetic funds during evaluation.

The repository directory is a build template. Use ci/adapter.py from the
repository root to assemble a source distribution with the posting modules.
