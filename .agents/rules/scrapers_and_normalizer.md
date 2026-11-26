---
trigger: glob
globs: "**/src/scrapers/**/*.py, **/src/services/normalizer.py, **/src/main.py"
description: "Scraper adapter architecture, pagination safety, external ID stability, source fault isolation, and Hungarian job normalization rules"
---

# Scrapers & Hungarian Job Normalizer Rules

## 1. Scraper Contract & Identity Stability
- Every scraper in `src/scrapers/` MUST inherit from `BaseScraper` (`src/scrapers/base.py`), define `source_code`, `source_name`, and `base_url`, use `self.get_http_client()`, and return `list[JobPostingCreate]`.
- Register active scrapers in `scrape_cycle()` inside `src/main.py`. Keep extraction pure: scrapers must never write to the database or trigger notifications directly.
- Never alter established `source_code` values or `external_id` prefixes, as doing so changes `fingerprint` and causes duplicate notifications for existing jobs:
  - Schönherz: `source_code = "schonherz"`, `external_id = "SCH-<id>"`
  - Meló-Diák: `source_code = "melodiak"`, `external_id = "MD-<id_or_slug>"`
  - Mind-Diák: `source_code = "minddiak"`, `external_id = "MDK-<id>"`
  - MADS: `source_code = "mads"`, `external_id = "MADS-<id>"`
  - MŰISZ: `source_code = "muisz"`, `external_id = "MUISZ-<id>"`
  - WHC Student: `source_code = "whc"`, `external_id = "WHC-<id>"`

## 2. Defensive Scraping & Pagination Safety
- Do not rely on volatile or generated CSS hash classes; use semantic HTML elements, stable URL regex patterns, JSON-LD (`application/ld+json`), SSR tags (`app-job-list-item`), or REST API payloads.
- Enforce bounded pagination (`max_pages`), track visited URLs/IDs (`seen_urls`, `visited_pages`, `seen_ids`) to detect pagination loops, and keep inter-page request delays (`0.2s`).
- Validate next-page URLs against trusted hostnames and ports (`web-api.melodiak.hu`, `mads.hu`, `whc.hu` on port `None` or `443`) before following pagination links.
- Maintain per-scraper `try/except` isolation in `scrape_cycle()` so an HTTP or parsing failure in one source never prevents the remaining scrapers, `process_new_jobs()`, or `cleanup_expired_jobs()` from executing.

## 3. Hungarian Normalization (`JobNormalizer`)
- Always pass scraped wages, cities, and remote indicators through `JobNormalizer` (`src/services/normalizer.py`):
  - `parse_wage()`: handles spaces, non-breaking spaces (`\xa0`), and dot thousand separators (`2 200`, `1.950`), extracting 4-digit HUF hourly rates (`1000`–`9999`) into `(hourly_wage_min, hourly_wage_max)`.
  - `clean_city()`: strips leading 4-digit Hungarian postal codes, splits on `[,/|-]`, normalizes any `"Budapest..."` district string to `"Budapest"`, and title-cases city names.
  - `detect_remote()`: matches Hungarian and English telework keywords (`home office`, `home-office`, `távmunka`, `remote`, `otthonról`, `otthoni munka`, `online végezhető`).
