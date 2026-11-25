---
trigger: model_decision
description: "Verification procedures, CI pipeline checks, isolated behavioral testing with mocked external calls, and safety rules for testing changes"
---

# Testing & Verification Rules

## 1. Standard CI Verification Pipeline
No committed unit test suite (`pytest`) or static linter (`ruff`, `flake8`, `mypy`) is configured in the repository (`tests/` contains only local `__pycache__` bytecode). Always verify changes using the project's actual checks:
- **After Python changes**: run `python3 -m compileall -q src`.
- **After Dockerfile, dependency, or module-layout changes**: run `docker build --file docker/Dockerfile --tag job-notifier:ci .`.
- **After `docker-compose.yml` or `.env.example` changes**: run Compose validation with placeholder variables:
  ```sh
  DB_USER=ci_user DB_PASSWORD=ci-only-placeholder-not-a-secret \
  DB_NAME=ci_database DB_HOST=postgres \
  TELEGRAM_BOT_TOKEN=123456789012345678901234567890 \
  docker compose --env-file .env.example config --quiet
  ```
- **After `VERSION` or `README.md` edits**: verify `VERSION` matches `0.\d+\.\d+` and `**Verzió:** \`<VERSION>\`` in `README.md`.
- **Before finalizing changes**: inspect `git diff` and `git status` for accidental secrets, debug artifacts, or unintended edits.

## 2. Isolated Behavioral & Schema Testing
- **Behavioral changes (scrapers, normalizer, filter engine, notifier, bot)**: verify logic using one-off Python commands or scratch scripts with synthetic `JobPostingCreate` inputs and `unittest.mock` (`patch`, `MagicMock`) for `httpx.Client`, database functions, and `TelegramNotifier`. Never hit live job websites or the live Telegram API for automated verification.
- **Database schema changes (`sql/init.sql` & `ensure_runtime_schema()`)**: when verifying against PostgreSQL, use an isolated/disposable test database or container to test both (1) fresh initialization via `sql/init.sql` and (2) incremental upgrade via `ensure_runtime_schema()`. Never wipe or drop the persistent `pgdata` volume.
- **Forbidden verification scripts**: NEVER execute `src/simulate_e2e_test.py` (it deletes today's `job_postings` and sends real Telegram notifications) or `python3 src/main.py` against production credentials as a test.
