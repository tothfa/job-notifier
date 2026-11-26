---
trigger: glob
globs: "src/**/*.py, tests/**/*.py, sql/init.sql"
description: "Pytest unit testing standards, fixture isolation, CI verification pipeline, and strict safety rules."
---

# Testing & Verification Rules

## 1. Committed Pytest Suite (`tests/`)
Every new feature, scraper, and bug fix must include **version-controlled, deterministic `pytest` tests** in the `tests/` directory — do not rely on disposable scratch scripts for final verification.
- **Execution:** Always run tests using the local virtual environment: `.venv/bin/pytest` (alongside `python3 -m compileall -q src tests`).
- **Structure & Documentation:**
  - Name test modules following the convention `tests/test_<module>.py`.
  - Store static HTML/JSON samples under `tests/fixtures/` (keep fixtures minimal, anonymized, and realistic).
  - Include a concise docstring on every test function stating the target input and edge case being verified.
- **Required Coverage for New Code & Bug Fixes:**
  - *Scrapers:* empty responses, missing HTML/JSON fields, malformed wages, duplicate listings, HTTP 404/410 responses, pagination and request-budget limits, and redirects to external hosts.
  - *Business Logic / `main.py`:* incomplete scrape runs must not deactivate stale jobs, database errors must not silently drop notifications, and output must preserve `html.escape()` and UTF-16 chunking constraints.

## 2. Strict Isolation & Safety Rules
- **No Live Network or API Calls:** Automated tests must never send live HTTP requests to job portals or the Telegram API. Always mock the I/O layer using `unittest.mock` (`patch`, `MagicMock`), `httpx.MockTransport`, or `monkeypatch`.
- **Protected Environment Variables:** `tests/conftest.py` overrides database and Telegram environment variables. Tests must never load `.env` or reference real credentials.
- **Database Testing (`sql/init.sql` & `ensure_runtime_schema()`):** Mock the SQLAlchemy `engine` in unit tests. Live PostgreSQL schema verification must only run against a disposable test database or temporary container; never wipe or delete the persistent `pgdata` volume (`docker compose down -v` is strictly prohibited).
- **Forbidden Scripts:** NEVER execute `src/simulate_e2e_test.py` or `python3 src/main.py` as part of automated testing.

## 3. Additional CI Checks (When Applicable)
- **After `Dockerfile`, `requirements.txt`, or top-level module changes:** run `docker build --file docker/Dockerfile --tag job-notifier:ci .`.
- **After `docker-compose.yml` or `.env.example` changes:** validate with placeholder environment variables (`docker compose --env-file .env.example config --quiet`).
- **After `VERSION` or `README.md` edits:** verify that `VERSION` matches `0.\d+\.\d+` and aligns with `**Verzió:** \`<VERSION>\`` in `README.md`.