---
trigger: glob
globs: "**/sql/*.sql, **/src/database.py, **/src/schemas.py, **/src/config.py"
description: "PostgreSQL 16 schema invariants, dual DDL updates, job deduplication/lifecycle, SQLAlchemy Core conventions, and advisory locking rules"
---

# Database & Schema Rules

## 1. Dual Schema Maintenance (`sql/init.sql` & `ensure_runtime_schema()`)
- There is no migration framework (e.g., Alembic). `sql/init.sql` runs only when initializing a fresh PostgreSQL volume (`pgdata`).
- Every DDL change (tables, columns, constraints, partial indexes, or views such as `v_source_statistics`) MUST be added both to `sql/init.sql` for fresh installs and to `ensure_runtime_schema()` in `src/database.py` using idempotent statements (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `CREATE OR REPLACE VIEW`).
- `verify_db_connection()` checks `SELECT COUNT(*) FROM sources;` before `ensure_runtime_schema()` runs; do not treat `ensure_runtime_schema()` as a full database bootstrap.

## 2. Job Identity, Upsert & Lifecycle Invariants
- **Fingerprint**: `JobPostingCreate.fingerprint` (`src/schemas.py`) MUST remain the deterministic SHA-256 hex digest of UTF-8 `f"{self.source_code}:{self.external_id}"` using Pydantic v2 `@computed_field`.
- **Upsert & New Detection**: Keep `ON CONFLICT (fingerprint) DO UPDATE` in `save_scraped_jobs()` with `is_active = TRUE`, `deactivated_at = NULL`, `last_seen_at = CURRENT_TIMESTAMP`, and `RETURNING id, (xmax = 0) AS is_new`. Only rows with `is_new == True` may be forwarded to `FilterEngine.process_new_jobs()`.
- **Stale Deactivation**: `deactivate_stale_jobs(source_id, grace_minutes=120)` marks active jobs unseen beyond the grace period as `is_active = FALSE, deactivated_at = :now` and transitions their pending `QUEUED` or `FAILED` rows in `notification_logs` to `SKIPPED`.
- **Retention Cleanup**: `cleanup_expired_jobs(retention_days=90)` deletes inactive jobs where `COALESCE(deactivated_at, last_seen_at) < :cutoff`, guarded by `NOT EXISTS (... status = 'SENDING')` so active digest deliveries are not interrupted.

## 3. SQLAlchemy Core & Concurrency Conventions
- Reuse the shared `engine` from `src/database.py` (constructed via `settings.database_url` using `sqlalchemy.engine.URL.create("postgresql+psycopg", ...)`).
- Write all queries with `sqlalchemy.text()` and bound `:parameters`; never interpolate raw strings into SQL.
- Always use `with engine.begin() as conn:` for writes/locks and `with engine.connect() as conn:` for read-only queries.
- Preserve uniqueness on `job_postings(fingerprint)`, `job_postings(source_id, external_id)`, and `notification_logs(job_id, filter_id)`.
- Serialize per-chat and per-filter mutations with PostgreSQL transaction advisory locks:
  - `pg_advisory_xact_lock(hashtext(:chat_id))` when creating, updating, or disabling a chat's filter.
  - `pg_advisory_xact_lock(1, :filter_id)` / `pg_try_advisory_xact_lock(1, :filter_id)` (via `digest_filter_lock`) plus `FOR UPDATE` row locks when claiming digest notifications or changing filter delivery preferences.
