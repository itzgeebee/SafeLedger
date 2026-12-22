"""Bind each database to a tenant and add scoped integrations and operator access."""

from alembic import op

revision = "e0f53ac127d4"
down_revision = "cfa126a84903"


def upgrade():
    op.execute("""
    CREATE TABLE tenant_binding (
      singleton boolean PRIMARY KEY CONSTRAINT one_tenant CHECK (singleton),
      name varchar(48) NOT NULL
    );
    INSERT INTO tenant_binding VALUES (true,'default');
    ALTER TABLE users ADD COLUMN is_operator boolean NOT NULL DEFAULT false;
    CREATE TABLE api_keys (
      id uuid PRIMARY KEY,
      owner_id uuid NOT NULL REFERENCES users(id),
      label varchar(64) NOT NULL,
      digest varchar(64) NOT NULL UNIQUE,
      scopes varchar[] NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now(),
      expires_at timestamptz NOT NULL,
      revoked_at timestamptz
    );
    CREATE INDEX ix_api_keys_owner_id ON api_keys(owner_id);
    """)


def downgrade():
    op.execute("""
    DROP TABLE api_keys;
    ALTER TABLE users DROP COLUMN is_operator;
    DROP TABLE tenant_binding;
    """)
