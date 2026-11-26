# Agent Instructions — Diákmunka-értesítő (job-notifier)

## 1. Tech Stack
- **Runtime & DB**: Python 3.12 (`python:3.12-slim`), PostgreSQL 16 (`postgres:16-alpine`), Adminer (`adminer:latest` on local port `8080`).
- **Dependencies (`requirements.txt` minimums, no lockfile)**:
  - `psycopg[binary]>=3.2.0`, `sqlalchemy>=2.0.30` (Core / `sqlalchemy.text` SQL only, no ORM)
  - `pydantic>=2.7.0`, `pydantic-settings>=2.2.0`, `python-dotenv>=1.0.1`
  - `httpx>=0.27.0`, `beautifulsoup4>=4.12.0`, `lxml>=5.2.0`
  - `apscheduler>=3.10.4` (`BlockingScheduler`, `Europe/Budapest` timezone)

## 2. Repository Structure
- `src/main.py`: Entry point, 10-min `scrape_cycle()` (scrape, upsert, stale deactivation, 90-day cleanup), 1-min `digest_cycle()`, Telegram polling thread, graceful `SIGTERM` shutdown.
- `src/config.py`: Import-time `Settings` (`.env`) and `URL.create()` PostgreSQL connection URL.
- `src/schemas.py`: `JobPostingCreate` Pydantic v2 model with SHA-256 `fingerprint` (`source_code:external_id`).
- `src/database.py`: Shared SQLAlchemy `engine`, `ensure_runtime_schema()`, job upserts, stale deactivation (`deactivate_stale_jobs`), retention cleanup (`cleanup_expired_jobs`), saved filters, digest claims, advisory locks, and `bot_state` offset storage.
- `src/scrapers/`: `BaseScraper` (`base.py`) and 6 adapters (`schonherz.py`, `melodiak.py`, `minddiak.py`, `mads.py`, `muisz.py`, `whc.py`).
- `src/services/normalizer.py`: `JobNormalizer` for Hungarian wages, cities, and remote detection.
- `src/services/filter_engine.py`: `FilterEngine` matching, instant alerts/retries, and daily digest orchestration.
- `src/services/notifier.py`: `TelegramNotifier` Bot API HTTP client, HTML escaping, and 3500 UTF-16 unit digest chunking.
- `src/services/telegram_bot.py`: `TelegramBot` long polling and in-memory `/filter` wizard.
- `sql/init.sql`: Fresh-volume DDL (tables `sources`, `job_postings`, `saved_filters`, `notification_logs`, `bot_state`, indexes, and view `v_source_statistics`).
- `docker/Dockerfile`, `docker-compose.yml`: Non-root (`appuser`, UID 10001) container build and Compose stack.
- `.github/workflows/ci.yml`, `VERSION`, `README.md`, `.env.example`: CI workflow, release version (`0.x.y`), docs, env template.
- Local/untracked files outside production image: `src/simulate_e2e_test.py` (untracked, destructive), `src/discover.py`, `src/inspect_targets.py`, `src/.github/` (git-ignored tooling), `tests/` (- `requirements-dev.txt`, `pyproject.toml`: Developer test dependencies (`pytest`) and test configuration (`pythonpath = [“src”]`).
- `tests/`: Committed `pytest` unit and behavioural test suite (`conftest.py`, `test_*.py`, `fixtures/`).
- Local/untracked files outside the production image: `src/simulate_e2e_test.py` (untracked, destructive), `src/discover.py`, `src/inspect_targets.py`, `src/.github/` (tools ignored by Git)).

## 3. Build, Run & Verification Commands
Run all commands from the repository root:

```sh
# Local virtualenv setup (production + test dependencies)
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

# Unit & behavioral tests (offline, mocked I/O) + syntax check
python3 -m compileall -q src tests
.venv/bin/pytest

# Non-destructive Docker Compose validation (without printing secrets or overwriting .env)
DB_USER=ci_user DB_PASSWORD=ci-only-placeholder-not-a-secret \
DB_NAME=ci_database DB_HOST=postgres \
TELEGRAM_BOT_TOKEN=123456789012345678901234567890 \
docker compose --env-file .env.example config --quiet

# Version consistency check (VERSION must be 0.x.y and match README.md)
python3 -c 'import re,pathlib; v=pathlib.Path("VERSION").read_text().strip(); assert re.fullmatch(r"0\.\d+\.\d+",v) and f"**Verzió:** `{v}`" in pathlib.Path("README.md").read_text()'

# Redacted secret scan (CI Gitleaks check)
docker run --rm --volume "$PWD:/repo:ro" ghcr.io/gitleaks/gitleaks:v8.30.1 dir --redact /repo

# Full service lifecycle (scrapes live sources and sends real Telegram messages immediately)
docker compose up -d --build
docker compose ps
docker compose logs -f bot-service
docker compose down
```

## 4. Global Guardrails & Prohibitions
- **Inspect `git status` first**: Preserve unrelated local modifications (including `adminer` in `docker-compose.yml`), untracked scripts, and git-ignored tools.
- **Protect secrets**: Never commit, print, or expose `.env`, database passwords, private keys, DB dumps, or Telegram URLs containing bot tokens.
- **Never run `src/simulate_e2e_test.py` for verification**: It deletes today's `job_postings` (cascading to `notification_logs`) and sends live Telegram alerts.
- **No live runs for routine checks**: Do not start `python3 src/main.py` or `docker compose up` just to verify syntax, schema, or documentation edits.
- **Protect `pgdata`**: Never run `docker compose down -v` or delete `pgdata` during ordinary validation.
- **Keep artifacts & metadata synced**: Synchronize `VERSION` (`0.x.y`) with `**Verzió:**` in `README.md`; update the explicit top-level `COPY src/*.py` list in `docker/Dockerfile` whenever adding top-level modules under `src/`.
- **Mandatory & honest verification**: For any changes to business logic, scrapers, filters or databases, you must write or update `pytest` tests in the `tests/` folder and run the `.venv/bin/pytest` command. Never claim that a test has run if the command has not actually been executed (linters such as `ruff`/`mypy` are still not configured).
