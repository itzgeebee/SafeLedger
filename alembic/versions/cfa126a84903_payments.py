"""Reserve funds and publish journal and hold changes atomically."""

from alembic import op

revision = "cfa126a84903"
down_revision = "ab72dbba3901"


def upgrade():
    op.execute("""
    CREATE TABLE holds (
      id uuid PRIMARY KEY, owner_id varchar NOT NULL, request_key varchar(128) NOT NULL,
      source_account_id uuid NOT NULL REFERENCES accounts(id),
      destination_account_id uuid NOT NULL REFERENCES accounts(id),
      amount numeric(18,2) NOT NULL, currency varchar(3) NOT NULL,
      reference varchar(128), status varchar NOT NULL,
      transaction_id uuid UNIQUE REFERENCES journal(transaction_id),
      created_at timestamptz NOT NULL DEFAULT now(),
      CONSTRAINT uq_hold_request UNIQUE(owner_id,request_key),
      CONSTRAINT hold_terms CHECK(amount>0 AND source_account_id<>destination_account_id),
      CONSTRAINT hold_state CHECK(status IN ('reserved','captured','released')
        AND (status='captured')=(transaction_id IS NOT NULL))
    );
    CREATE INDEX ix_open_holds ON holds(source_account_id,currency) WHERE status='reserved';
    CREATE INDEX ix_statement ON ledger_entries(account_id,created_at,id);
    CREATE TABLE outbox_events (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(), kind varchar NOT NULL,
      payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
      attempts integer NOT NULL DEFAULT 0, next_attempt timestamptz NOT NULL DEFAULT now(),
      delivered_at timestamptz, failed_at timestamptz, last_error varchar
    );
    CREATE INDEX ix_outbox_due ON outbox_events(next_attempt,id)
      WHERE delivered_at IS NULL AND failed_at IS NULL;

    CREATE FUNCTION publish_posting() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      INSERT INTO outbox_events(kind,payload) VALUES ('journal.posted',
        jsonb_build_object('transaction_id',NEW.transaction_id,'operation',NEW.operation,
                           'reversal_of',NEW.reversal_of));
      RETURN NEW;
    END $$;
    CREATE TRIGGER enqueue_posting AFTER INSERT ON journal
      FOR EACH ROW EXECUTE FUNCTION publish_posting();

    CREATE FUNCTION publish_hold() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='INSERT' THEN
        IF NEW.status <> 'reserved' THEN RAISE EXCEPTION 'Hold must start reserved'; END IF;
      ELSIF TG_OP='DELETE' OR OLD.status <> 'reserved' OR NEW.status='reserved'
         OR (to_jsonb(NEW) - 'status' - 'transaction_id') IS DISTINCT FROM
            (to_jsonb(OLD) - 'status' - 'transaction_id') THEN
        RAISE EXCEPTION 'Invalid hold transition';
      END IF;
      INSERT INTO outbox_events(kind,payload) VALUES ('hold.' || NEW.status,
        jsonb_build_object('hold_id',NEW.id,'transaction_id',NEW.transaction_id,
                           'amount',NEW.amount::text,'currency',NEW.currency));
      RETURN NEW;
    END $$;
    CREATE TRIGGER enqueue_hold AFTER INSERT OR UPDATE OR DELETE ON holds
      FOR EACH ROW EXECUTE FUNCTION publish_hold();
    """)


def downgrade():
    op.execute("""
    LOCK TABLE holds, outbox_events IN ACCESS EXCLUSIVE MODE;
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM holds WHERE status='reserved')
         OR EXISTS (SELECT 1 FROM outbox_events WHERE delivered_at IS NULL)
      THEN RAISE EXCEPTION 'Resolve pending holds and undelivered events before downgrade';
      END IF;
    END $$;
    DROP TRIGGER enqueue_posting ON journal;
    DROP TABLE holds;
    DROP FUNCTION publish_hold();
    DROP FUNCTION publish_posting();
    DROP TABLE outbox_events;
    DROP INDEX ix_statement;
    """)
