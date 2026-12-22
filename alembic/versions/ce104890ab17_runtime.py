"""Track shared limits, worker freshness and delivery generations."""

from alembic import op

revision = "ce104890ab17"
down_revision = "ab134a613c21"


def upgrade():
    op.execute("""
    CREATE TABLE worker_health (name varchar PRIMARY KEY, seen_at timestamptz NOT NULL);
    CREATE TABLE request_windows (client varchar PRIMARY KEY, window_start timestamptz NOT NULL, hits integer NOT NULL);
    ALTER TABLE outbox_events ADD generation integer NOT NULL DEFAULT 0;
    """)


def downgrade():
    op.execute("""
    ALTER TABLE outbox_events DROP COLUMN generation;
    DROP TABLE worker_health, request_windows;
    """)
