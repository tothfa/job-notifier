---
trigger: glob
globs: "**/src/services/filter_engine.py, **/src/services/notifier.py, **/src/services/telegram_bot.py, **/src/main.py"
description: "FilterEngine matching semantics, notification state machine, daily digest retries, and Telegram Bot HTML/polling rules"
---

# Notifications, FilterEngine & Telegram Bot Rules

## 1. Filter Matching Semantics (`FilterEngine._job_matches_filter`)
- **Minimum wage**: if `min_hourly_wage > 0`, compare against `job.hourly_wage_min or job.hourly_wage_max or 0`.
- **City & Remote**: if `job.is_remote` is `True`, reject only when `include_remote` is `False` (remote jobs bypass city restrictions when `include_remote` is `True`). Non-remote jobs must match at least one city in `cities` (case-insensitive substring match) when `cities` is non-empty.
- **Categories & Keywords**: `categories` match case-insensitively when specified; any match in `keywords_exclude` against `f"{job.title} {job.description or ''}".lower()` rejects the job; when `keywords_include` is non-empty, at least one keyword must match (OR logic).

## 2. Notification State Machine & Delivery Guarantees
- All job alerts must go through `FilterEngine` and record state in `notification_logs` (`UNIQUE (job_id, filter_id)`).
- Preserve status transitions across `QUEUED`, `SENDING`, `SENT`, `FAILED`, `DIGEST_FAILED`, and `SKIPPED`:
  - **Instant mode (`delivery_mode = 'instant'`)**: sends immediately via `TelegramNotifier.send_job_alert()`, logging `SENT` or `FAILED`. `_retry_failed_notifications()` retries `FAILED` rows on subsequent scrape cycles (marking inactive jobs as `SKIPPED`).
  - **Daily digest mode (`delivery_mode = 'daily'`)**: new matches are logged as `QUEUED`. `process_due_digests()` runs every minute in `Europe/Budapest` time, acquires `digest_filter_lock(filter_id)`, claims due rows into `SENDING` (`claim_digest_notifications`), re-evaluates `_job_matches_filter` against the current active filter (marking non-matching rows `SKIPPED`), and records per-chunk outcomes (`SENT` vs exponential backoff retry `60s * 2^(attempt-1)` up to 6 hours, transitioning to `DIGEST_FAILED` after 8 attempts).
- Never describe delivery as exactly-once: interrupted HTTP calls while a row is `SENDING` have unknown delivery outcomes and are rescheduled by `claim_digest_notifications()` until the 8-attempt limit.

## 3. Telegram Formatting & Bot Polling (`TelegramNotifier` & `TelegramBot`)
- Escape all external job fields and user-supplied strings with `html.escape()` before sending with `parse_mode: "HTML"`.
- Keep digest chunking at `<= 3500` UTF-16 code units (`len(message.encode("utf-16-le")) // 2`).
- Persist `telegram_update_offset` in `bot_state` via `get_update_offset()` / `save_update_offset()`.
- Preserve Hungarian user-facing command responses (`/start`, `/help`, `/filter`, `/myfilter`, `/notify`, `/stopfilter`, `/cancel`) and `/filter` wizard validation limits (max 20 cities/keywords of max 100 chars each, wage `0..1_000_000`).
- Never log raw Telegram bot tokens or full request URLs containing the token; mask chat IDs in error logs where appropriate.
