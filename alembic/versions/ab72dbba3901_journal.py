"""Backfill journal headers and enforce immutable, balanced postings."""

from alembic import op

revision = "ab72dbba3901"
down_revision = "51e26f6f942d"


def upgrade():
    op.execute("""
    LOCK TABLE ledger_entries IN ACCESS EXCLUSIVE MODE;
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM ledger_entries GROUP BY transaction_id, currency
                 HAVING SUM(CASE WHEN entry_type='CREDIT' THEN amount ELSE -amount END) <> 0)
      THEN RAISE EXCEPTION 'Unbalanced legacy journal. Reconcile before upgrade';
      END IF;
    END $$;
    CREATE UNIQUE INDEX uq_infrastructure_currency
      ON accounts (account_type, currency) WHERE owner_id IS NULL;
    CREATE TABLE journal (
      transaction_id uuid PRIMARY KEY,
      operation varchar NOT NULL,
      actor_id varchar,
      reference varchar,
      reversal_of uuid UNIQUE REFERENCES journal(transaction_id),
      entry_count integer NOT NULL CONSTRAINT journal_min_entries CHECK (entry_count >= 2),
      created_at timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO journal(transaction_id, operation, entry_count, created_at)
      SELECT transaction_id, 'legacy', count(*), coalesce(min(created_at), now())
      FROM ledger_entries GROUP BY transaction_id;
    ALTER TABLE ledger_entries ADD CONSTRAINT ledger_journal_fk
      FOREIGN KEY (transaction_id) REFERENCES journal(transaction_id);

    CREATE FUNCTION check_posting() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (SELECT count(*) FROM ledger_entries WHERE transaction_id=NEW.transaction_id)
         <> (SELECT entry_count FROM journal WHERE transaction_id=NEW.transaction_id)
         OR EXISTS (
           SELECT 1 FROM ledger_entries WHERE transaction_id=NEW.transaction_id
           GROUP BY currency
           HAVING SUM(CASE WHEN entry_type='CREDIT' THEN amount ELSE -amount END) <> 0)
      THEN RAISE EXCEPTION 'Incomplete or unbalanced posting %', NEW.transaction_id
        USING ERRCODE='23514';
      END IF;
      RETURN NULL;
    END $$;
    CREATE FUNCTION deny_journal_change() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'Journal is append-only' USING ERRCODE='23514';
    END $$;
    """)
    for table in ("journal", "ledger_entries"):
        op.execute(f"""
        CREATE CONSTRAINT TRIGGER balanced_posting AFTER INSERT ON {table}
          DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_posting();
        CREATE TRIGGER immutable_posting BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
          FOR EACH STATEMENT EXECUTE FUNCTION deny_journal_change();
        """)


def downgrade():
    op.execute("""
    DROP INDEX uq_infrastructure_currency;
    DROP TRIGGER immutable_posting ON ledger_entries;
    DROP TRIGGER balanced_posting ON ledger_entries;
    ALTER TABLE ledger_entries DROP CONSTRAINT ledger_journal_fk;
    DROP TABLE journal;
    DROP FUNCTION check_posting();
    DROP FUNCTION deny_journal_change();
    """)
