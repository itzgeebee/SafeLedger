"""Track partial captures, time-bound reservations and open reconciliation alerts."""

from alembic import op

revision = "ab134a613c21"
down_revision = "e0f53ac127d4"


def upgrade():
    op.execute("""
    DROP TRIGGER enqueue_hold ON holds;
    ALTER FUNCTION publish_hold() RENAME TO publish_hold_v1;
    ALTER TABLE holds ADD captured_amount numeric(18,2) NOT NULL DEFAULT 0,
      ADD expires_at timestamptz, DROP CONSTRAINT hold_state;
    UPDATE holds SET captured_amount=amount WHERE status='captured';
    ALTER TABLE holds ADD CONSTRAINT hold_state CHECK(
      status IN ('reserved','captured','released','expired') AND captured_amount BETWEEN 0 AND amount
      AND (status='captured')=(captured_amount=amount)
      AND (captured_amount>0)=(transaction_id IS NOT NULL));
    CREATE INDEX ix_hold_expiry ON holds(expires_at) WHERE status='reserved';
    CREATE TABLE hold_captures (
      hold_id uuid REFERENCES holds(id), request_key varchar(128),
      requested numeric(18,2), response jsonb NOT NULL,
      transaction_id uuid UNIQUE NOT NULL REFERENCES journal(transaction_id),
      PRIMARY KEY(hold_id,request_key)
    );
    CREATE TABLE balance_alerts (
      account_id uuid, currency varchar(3), ledger_balance numeric NOT NULL,
      cached_balance numeric, detected_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY(account_id,currency)
    );
    CREATE FUNCTION publish_hold() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE event_kind text := NEW.status;
            delta numeric := 0;
    BEGIN
      IF TG_OP='INSERT' THEN
        IF NEW.status <> 'reserved' OR NEW.captured_amount<>0 THEN
          RAISE EXCEPTION 'Hold must start reserved';
        END IF;
      ELSIF TG_OP='DELETE' OR OLD.status <> 'reserved'
         OR (to_jsonb(NEW) - 'status' - 'transaction_id' - 'captured_amount') IS DISTINCT FROM
            (to_jsonb(OLD) - 'status' - 'transaction_id' - 'captured_amount') THEN
        RAISE EXCEPTION 'Invalid hold transition';
      ELSE
        delta := NEW.captured_amount-OLD.captured_amount;
        IF NEW.status IN ('reserved','captured') THEN
          IF delta<=0 OR NEW.transaction_id IS NOT DISTINCT FROM OLD.transaction_id THEN
            RAISE EXCEPTION 'Invalid capture';
          END IF;
          IF NEW.status='reserved' THEN event_kind := 'partially_captured'; END IF;
        ELSIF delta<>0 OR NEW.transaction_id IS DISTINCT FROM OLD.transaction_id
          OR (NEW.status='expired' AND (NEW.expires_at IS NULL OR NEW.expires_at>clock_timestamp())) THEN
          RAISE EXCEPTION 'Invalid release';
        END IF;
      END IF;
      INSERT INTO outbox_events(kind,payload) VALUES ('hold.' || event_kind,
        jsonb_build_object('hold_id',NEW.id,'transaction_id',NEW.transaction_id,
          'amount',NEW.amount::text,'currency',NEW.currency,'expires_at',NEW.expires_at,
          'captured_amount',NEW.captured_amount::text,'capture_delta',delta::text,
          'remaining_amount',CASE WHEN NEW.status='reserved'
            THEN (NEW.amount-NEW.captured_amount)::text ELSE '0.00' END));
      RETURN NEW;
    END $$;
    CREATE TRIGGER enqueue_hold AFTER INSERT OR UPDATE OR DELETE ON holds
      FOR EACH ROW EXECUTE FUNCTION publish_hold();
    """)


def downgrade():
    op.execute("""
    LOCK TABLE holds, hold_captures, balance_alerts IN ACCESS EXCLUSIVE MODE;
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM holds WHERE expires_at IS NOT NULL
          OR captured_amount NOT IN (0,amount)) OR EXISTS (SELECT 1 FROM hold_captures)
          OR EXISTS (SELECT 1 FROM balance_alerts)
      THEN RAISE EXCEPTION 'Cannot discard hold history or outstanding alerts';
      END IF;
    END $$;
    DROP TABLE balance_alerts, hold_captures;
    DROP TRIGGER enqueue_hold ON holds;
    DROP FUNCTION publish_hold();
    ALTER TABLE holds DROP CONSTRAINT hold_state, DROP COLUMN captured_amount, DROP COLUMN expires_at,
      ADD CONSTRAINT hold_state CHECK(status IN ('reserved','captured','released')
        AND (status='captured')=(transaction_id IS NOT NULL));
    ALTER FUNCTION publish_hold_v1() RENAME TO publish_hold;
    CREATE TRIGGER enqueue_hold AFTER INSERT OR UPDATE OR DELETE ON holds
      FOR EACH ROW EXECUTE FUNCTION publish_hold();
    """)
