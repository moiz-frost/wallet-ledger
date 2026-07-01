-- Defense-in-depth: the ledger is append-only. Even a buggy or compromised app must not be
-- able to rewrite or erase financial history. Enforce it at the database, not just in code.
--
-- Run once as the DB owner/superuser. The RUNTIME app connects as wallet_app; MIGRATIONS run
-- as a separate privileged role (they may ALTER tables, which wallet_app must not).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wallet_app') THEN
        CREATE ROLE wallet_app LOGIN PASSWORD 'change-me';  -- set via secret in real deploys
    END IF;
END $$;

GRANT CONNECT ON DATABASE wallet_ledger TO wallet_app;
GRANT USAGE ON SCHEMA public TO wallet_app;

-- Default: normal CRUD on every table.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO wallet_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO wallet_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO wallet_app;

-- Exception: ledger_entries is append-only — read + insert only, never update/delete/truncate.
REVOKE UPDATE, DELETE, TRUNCATE ON ledger_entries FROM wallet_app;
GRANT SELECT, INSERT ON ledger_entries TO wallet_app;
