from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import database
from schemas import JobPostingCreate
from scrapers.whc import WhcScraper
import services.filter_engine as filter_engine_module
from services.filter_engine import FilterEngine

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeResult:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        scalars_list: list[Any] | None = None,
        scalar_val: Any = None,
        rowcount: int | None = 0,
    ):
        self._rows = rows if rows is not None else []
        self._scalars_list = scalars_list if scalars_list is not None else []
        self._scalar_val = scalar_val
        self.rowcount = rowcount

    def mappings(self) -> "_FakeResult":
        return self

    def scalars(self) -> "_FakeResult":
        return self

    def one(self) -> dict[str, Any]:
        assert len(self._rows) == 1
        return self._rows[0]

    def first(self) -> Any:
        if self._rows:
            return self._rows[0]
        return None

    def all(self) -> list[Any]:
        if self._scalars_list:
            return list(self._scalars_list)
        return list(self._rows)

    def __iter__(self):
        return iter(self.all())

    def scalar_one(self) -> Any:
        return self._scalar_val


class _StatefulFakeEngine:
    """Állapotot tartó, memóriabeli SQLAlchemy engine-helyettesítő életciklus és gazdagítás tesztekhez."""

    def __init__(
        self,
        *,
        filters: list[dict[str, Any]] | None = None,
        jobs: list[dict[str, Any]] | None = None,
        notification_logs: list[dict[str, Any]] | None = None,
        source_codes: dict[int, str] | None = None,
    ):
        self.filters: dict[int, dict[str, Any]] = {
            f["id"]: dict(f) for f in (filters or [])
        }
        self.jobs_by_id: dict[int, dict[str, Any]] = {}
        self.jobs_by_fp: dict[str, dict[str, Any]] = {}
        self._next_job_id = 1
        for job in jobs or []:
            row = dict(job)
            self.jobs_by_id[row["id"]] = row
            self.jobs_by_fp[row["fingerprint"]] = row
            self._next_job_id = max(self._next_job_id, row["id"] + 1)
        self.notification_logs: dict[tuple[int, int], dict[str, Any]] = {
            (log["job_id"], log["filter_id"]): dict(log)
            for log in (notification_logs or [])
        }
        self.source_codes: dict[int, str] = dict(source_codes or {10: "whc"})
        self.executed_sql: list[tuple[str, Any]] = []

    @contextmanager
    def begin(self):
        yield self

    @contextmanager
    def connect(self):
        yield self

    def execute(self, statement: Any, params: Any = None) -> _FakeResult:
        sql = str(statement)
        self.executed_sql.append((sql, params))

        # 1. save_scraped_jobs atomi upsert
        if "INSERT INTO job_postings" in sql:
            assert "WITH prev" not in sql
            assert "enriched_transition" in sql
            assert isinstance(params, dict)
            fp = params["fingerprint"]
            existing = self.jobs_by_fp.get(fp)
            if existing is None:
                job_id = self._next_job_id
                self._next_job_id += 1
                row = {
                    "id": job_id,
                    "source_id": params["source_id"],
                    "external_id": params["external_id"],
                    "fingerprint": fp,
                    "title": params["title"],
                    "category": params["category"],
                    "city": params["city"],
                    "is_remote": params["is_remote"],
                    "hourly_wage_min": params["hourly_wage_min"],
                    "hourly_wage_max": params["hourly_wage_max"],
                    "wage_raw_text": params["wage_raw_text"],
                    "description": params["description"],
                    "url": params["url"],
                    "raw_metadata": json.loads(params["raw_metadata"]),
                    "details_fetched": bool(params["details_fetched"]),
                    "enriched_transition": False,
                    "is_active": True,
                    "deactivated_at": None,
                }
                self.jobs_by_id[job_id] = row
                self.jobs_by_fp[fp] = row
                return _FakeResult(
                    rows=[{"id": job_id, "is_new": True, "newly_enriched": False}]
                )

            prev_details_fetched = bool(existing["details_fetched"])
            incoming_details_fetched = bool(params["details_fetched"])
            preserve_enriched = prev_details_fetched and not incoming_details_fetched
            if not preserve_enriched:
                existing["title"] = params["title"]
                existing["category"] = params["category"]
                existing["city"] = params["city"]
                existing["is_remote"] = params["is_remote"]
                existing["hourly_wage_min"] = params["hourly_wage_min"]
                existing["hourly_wage_max"] = params["hourly_wage_max"]
                existing["wage_raw_text"] = params["wage_raw_text"]
                existing["description"] = params["description"]
                existing["raw_metadata"] = json.loads(params["raw_metadata"])
            existing["url"] = params["url"]
            existing["enriched_transition"] = (
                not prev_details_fetched
            ) and incoming_details_fetched
            existing["details_fetched"] = prev_details_fetched or incoming_details_fetched
            existing["is_active"] = True
            existing["deactivated_at"] = None
            return _FakeResult(
                rows=[
                    {
                        "id": existing["id"],
                        "is_new": False,
                        "newly_enriched": existing["enriched_transition"],
                    }
                ]
            )

        if "UPDATE sources SET last_scraped_at" in sql:
            return _FakeResult(rowcount=1)

        # 2. FilterEngine aktív szűrők
        if "FROM saved_filters" in sql and "WHERE is_active = TRUE" in sql:
            rows = [dict(f) for f in self.filters.values() if f.get("is_active", True)]
            return _FakeResult(rows=rows)

        # 3. FilterEngine _retry_failed_notifications
        if "WHERE nl.status = 'FAILED' AND f.is_active = TRUE" in sql:
            rows = []
            for (job_id, filter_id), log in self.notification_logs.items():
                f = self.filters.get(filter_id)
                job = self.jobs_by_id.get(job_id)
                if log["status"] == "FAILED" and f and f.get("is_active") and job:
                    rows.append(
                        {
                            "job_id": job_id,
                            "filter_id": filter_id,
                            "job_is_active": job["is_active"],
                            "external_id": job["external_id"],
                            "title": job["title"],
                            "category": job.get("category"),
                            "city": job.get("city"),
                            "is_remote": job.get("is_remote", False),
                            "hourly_wage_min": job.get("hourly_wage_min"),
                            "hourly_wage_max": job.get("hourly_wage_max"),
                            "wage_raw_text": job.get("wage_raw_text"),
                            "description": job.get("description"),
                            "url": job["url"],
                            "raw_metadata": job.get("raw_metadata") or {},
                            "source_code": self.source_codes.get(job["source_id"], "whc"),
                        }
                    )
            return _FakeResult(rows=rows)

        # 4. FilterEngine _has_notification_record
        if "SELECT 1 FROM notification_logs" in sql:
            key = (params["job_id"], params["filter_id"])
            return _FakeResult(rows=[{"exists": 1}] if key in self.notification_logs else [])

        # 5. FilterEngine _log_notification
        if "INSERT INTO notification_logs" in sql:
            key = (params["job_id"], params["filter_id"])
            existing_log = self.notification_logs.get(key)
            sent_at = existing_log["sent_at"] if existing_log else None
            if params["status"] == "SENT":
                sent_at = datetime.now(timezone.utc)
            self.notification_logs[key] = {
                "job_id": params["job_id"],
                "filter_id": params["filter_id"],
                "status": params["status"],
                "sent_at": sent_at,
                "error_message": params["error"],
                "attempt_count": existing_log["attempt_count"] if existing_log else 0,
                "next_attempt_at": None,
            }
            return _FakeResult(rowcount=1)

        # 6. deactivate_stale_jobs
        if "SELECT COUNT(*) FROM job_postings" in sql:
            count = sum(
                1
                for j in self.jobs_by_id.values()
                if j["source_id"] == params["source_id"] and j["is_active"]
            )
            return _FakeResult(scalar_val=count)

        if "UPDATE job_postings" in sql and "SET is_active = FALSE" in sql:
            deactivated_ids = []
            for j in self.jobs_by_id.values():
                if (
                    j["source_id"] == params["source_id"]
                    and j["is_active"]
                    and j["last_seen_at"] < params["cutoff"]
                ):
                    j["is_active"] = False
                    j["deactivated_at"] = params["now"]
                    deactivated_ids.append(j["id"])
            return _FakeResult(scalars_list=deactivated_ids)

        if "UPDATE notification_logs" in sql and "WHERE job_id = ANY(:job_ids)" in sql:
            job_ids = set(params["job_ids"])
            updated = 0
            for (job_id, _), log in self.notification_logs.items():
                if job_id in job_ids and log["status"] in ("QUEUED", "FAILED"):
                    log["status"] = "SKIPPED"
                    log["next_attempt_at"] = None
                    log["error_message"] = "Job posting expired before delivery."
                    updated += 1
            return _FakeResult(rowcount=updated)

        # 7. claim_digest_notifications
        if "FROM notification_logs" in sql and "status = 'SENDING'" in sql and "SELECT job_id" in sql:
            rows = [
                {"job_id": job_id, "attempt_count": log["attempt_count"]}
                for (job_id, fid), log in self.notification_logs.items()
                if fid == params["filter_id"] and log["status"] == "SENDING"
            ]
            return _FakeResult(rows=rows)

        if "UPDATE notification_logs nl" in sql and "j.is_active = FALSE" in sql:
            updated = 0
            for (job_id, fid), log in self.notification_logs.items():
                job = self.jobs_by_id[job_id]
                if fid == params["filter_id"] and log["status"] == "QUEUED" and not job["is_active"]:
                    log["status"] = "SKIPPED"
                    log["next_attempt_at"] = None
                    log["error_message"] = "Job posting expired before delivery."
                    updated += 1
            return _FakeResult(rowcount=updated)

        if "FOR UPDATE OF nl" in sql:
            rows = []
            for (job_id, fid), log in self.notification_logs.items():
                f = self.filters.get(fid)
                job = self.jobs_by_id.get(job_id)
                if (
                    fid == params["filter_id"]
                    and log["status"] == "QUEUED"
                    and (log.get("next_attempt_at") is None or log["next_attempt_at"] <= params["now"])
                    and f
                    and f.get("is_active")
                    and f.get("delivery_mode") == "daily"
                    and job
                    and job["is_active"]
                ):
                    rows.append(
                        {
                            "job_id": job_id,
                            "attempt_count": log["attempt_count"],
                            "external_id": job["external_id"],
                            "title": job["title"],
                            "category": job.get("category"),
                            "city": job.get("city"),
                            "is_remote": job.get("is_remote", False),
                            "hourly_wage_min": job.get("hourly_wage_min"),
                            "hourly_wage_max": job.get("hourly_wage_max"),
                            "wage_raw_text": job.get("wage_raw_text"),
                            "description": job.get("description"),
                            "url": job["url"],
                            "raw_metadata": job.get("raw_metadata") or {},
                            "source_code": self.source_codes.get(job["source_id"], "whc"),
                        }
                    )
            return _FakeResult(rows=rows)

        if "SET status = 'SENDING', attempt_count = attempt_count + 1" in sql:
            log = self.notification_logs[(params["job_id"], params["filter_id"])]
            if log["status"] == "QUEUED":
                log["status"] = "SENDING"
                log["attempt_count"] += 1
                log["next_attempt_at"] = None
                log["error_message"] = None
            return _FakeResult(rowcount=1)

        raise AssertionError(f"Váratlan SQL lekérdezés: {sql}")


def _make_whc_card(offer_id: str, slug: str, title: str, lead: str) -> str:
    return (
        '<div class="job-card">'
        f'<h3><a href="/student/jobs/{slug}-{offer_id}">{title}</a></h3>'
        '<div class="meta-location">Budapest</div>'
        f'<div class="info"><p>{lead}</p></div>'
        '<div class="meta-category-info"><a data-type="tag" href="/t">Informatika</a></div>'
        "</div>"
    )


def _make_whc_detail(title: str, wage_line: str) -> str:
    return (
        "<!DOCTYPE html><html><body>"
        '<section class="job-details-section">'
        '<div class="job-head-card">'
        f"<h1>{title}</h1>"
        '<div class="meta-location">Budapest</div>'
        '<div class="info"><p>Részletes leírás.</p></div>'
        "</div>"
        '<div class="job-info">'
        "<h2>Amit kínálunk</h2>"
        f"<ul><li>{wage_line}</li></ul>"
        "</div>"
        "</section>"
        "</body></html>"
    )


def test_two_cycle_whc_enrichment_re_evaluates_filters_without_duplicate_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kétciklusos WHC gazdagítás: az utólag gazdagított állás újraértékelődik duplikált riasztás nélkül."""
    page1_html = (
        _make_whc_card(
            "95001",
            "elso-budapest",
            "Első állás",
            "Alap leírás bruttó 2 300 Ft/óra.",
        )
        + _make_whc_card(
            "95002",
            "masodik-budapest",
            "Második állás",
            "Alapadat bér bruttó 2 100 Ft/óra.",
        )
    )
    scraper = WhcScraper(max_detail_fetches_per_cycle=1)
    scraper.request_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=page1_html, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        if request.url.path == "/student/jobs/elso-budapest-95001":
            return httpx.Response(
                200,
                text=_make_whc_detail("Első állás", "Bruttó 2 300 Ft/óra"),
                request=request,
            )
        if request.url.path == "/student/jobs/masodik-budapest-95002":
            return httpx.Response(
                200,
                text=_make_whc_detail("Második állás gazdagítva", "Bruttó 2 800 Ft/óra"),
                request=request,
            )
        raise AssertionError(f"Váratlan kérés: {url}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        scraper,
        "get_http_client",
        lambda: httpx.Client(transport=transport, follow_redirects=False),
    )

    fake_engine = _StatefulFakeEngine(
        filters=[
            {
                "id": 1,
                "name": "2000 Ft-os szűrő",
                "telegram_chat_id": "1001",
                "cities": ["Budapest"],
                "categories": None,
                "include_remote": True,
                "min_hourly_wage": 2000,
                "keywords_include": None,
                "keywords_exclude": None,
                "delivery_mode": "instant",
                "is_active": True,
            },
            {
                "id": 2,
                "name": "2500 Ft-os szűrő",
                "telegram_chat_id": "2002",
                "cities": ["Budapest"],
                "categories": None,
                "include_remote": True,
                "min_hourly_wage": 2500,
                "keywords_include": None,
                "keywords_exclude": None,
                "delivery_mode": "instant",
                "is_active": True,
            },
        ]
    )
    monkeypatch.setattr(database, "engine", fake_engine)
    monkeypatch.setattr(filter_engine_module, "engine", fake_engine)

    sent_alerts: list[tuple[str, str, int | None]] = []
    engine_service = FilterEngine()
    monkeypatch.setattr(
        engine_service.notifier,
        "send_job_alert",
        lambda job, chat_id: sent_alerts.append((chat_id, job.external_id, job.hourly_wage_min)) or True,
    )

    # 1. ciklus: WHC-95002 kereten túli -> details_fetched=False, 2100 Ft -> csak a 2000 Ft-os szűrő értesít
    cycle1_jobs = scraper.fetch_jobs()
    cycle1_by_id = {job.external_id: job for job in cycle1_jobs}
    assert cycle1_by_id["WHC-95001"].details_fetched is True
    assert cycle1_by_id["WHC-95002"].details_fetched is False
    assert cycle1_by_id["WHC-95002"].hourly_wage_min == 2100

    returned_c1 = database.save_scraped_jobs(source_id=10, jobs=cycle1_jobs)
    assert {job.external_id for _, job in returned_c1} == {"WHC-95001", "WHC-95002"}
    engine_service.process_new_jobs(returned_c1)

    job2_id = next(jid for jid, job in returned_c1 if job.external_id == "WHC-95002")
    assert fake_engine.jobs_by_id[job2_id]["enriched_transition"] is False
    assert [a for a in sent_alerts if a[1] == "WHC-95002"] == [("1001", "WHC-95002", 2100)]
    assert fake_engine.notification_logs[(job2_id, 1)]["status"] == "SENT"
    assert (job2_id, 2) not in fake_engine.notification_logs

    # 2. ciklus: WHC-95002 gazdagodik -> details_fetched=True, 2800 Ft -> újraértékelés csak 2500 Ft-os szűrőnek
    cycle2_jobs = scraper.fetch_jobs()
    cycle2_by_id = {job.external_id: job for job in cycle2_jobs}
    assert cycle2_by_id["WHC-95002"].details_fetched is True
    assert cycle2_by_id["WHC-95002"].hourly_wage_min == 2800

    returned_c2 = database.save_scraped_jobs(source_id=10, jobs=cycle2_jobs)
    assert [job.external_id for _, job in returned_c2] == ["WHC-95002"]
    assert fake_engine.jobs_by_id[job2_id]["enriched_transition"] is True
    engine_service.process_new_jobs(returned_c2)

    assert [a for a in sent_alerts if a[1] == "WHC-95002"] == [
        ("1001", "WHC-95002", 2100),
        ("2002", "WHC-95002", 2800),
    ]
    assert fake_engine.notification_logs[(job2_id, 1)]["status"] == "SENT"
    assert fake_engine.notification_logs[(job2_id, 2)]["status"] == "SENT"

    # 3. ciklus: már mindkettő gazdagított -> save_scraped_jobs üres listával tér vissza, nincs új üzenet
    alerts_before_c3 = len(sent_alerts)
    cycle3_jobs = scraper.fetch_jobs()
    returned_c3 = database.save_scraped_jobs(source_id=10, jobs=cycle3_jobs)
    assert returned_c3 == []
    assert fake_engine.jobs_by_id[job2_id]["enriched_transition"] is False
    engine_service.process_new_jobs(returned_c3)
    assert len(sent_alerts) == alerts_before_c3

    # Visszaminősítés-védelem ellenőrzése: egy későbbi details_fetched=False upsert nem írja felül a gazdagított adatokat
    downgraded = cycle1_by_id["WHC-95002"].model_copy(update={"title": "Alap cím visszaminősítve"})
    assert database.save_scraped_jobs(source_id=10, jobs=[downgraded]) == []
    stored_job2 = fake_engine.jobs_by_id[job2_id]
    assert stored_job2["enriched_transition"] is False
    assert stored_job2["details_fetched"] is True
    assert stored_job2["hourly_wage_min"] == 2800
    assert stored_job2["title"] == "Második állás gazdagítva"


def test_details_fetched_schema_and_upsert_sql_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ellenőrzi a details_fetched + enriched_transition sémát, a backfillt és az atomi PG16 upsert SQL-t."""
    init_sql = (REPO_ROOT / "sql" / "init.sql").read_text(encoding="utf-8")
    assert "details_fetched BOOLEAN NOT NULL DEFAULT TRUE" in init_sql
    assert "enriched_transition BOOLEAN NOT NULL DEFAULT FALSE" in init_sql

    # JobPostingCreate alapértelmezett mező és változatlan fingerprint
    job_true = JobPostingCreate(
        source_code="whc",
        external_id="WHC-123",
        title="Teszt",
        url="https://whc.hu/student/jobs/teszt-123",
    )
    job_false = job_true.model_copy(update={"details_fetched": False})
    assert job_true.details_fetched is True
    assert job_true.fingerprint == job_false.fingerprint

    # ensure_runtime_schema SQL ellenőrzése
    recorded_ddl: list[str] = []

    class _SchemaRecorder:
        @contextmanager
        def begin(self):
            yield self

        def execute(self, statement: Any, params: Any = None) -> _FakeResult:
            recorded_ddl.append(str(statement))
            return _FakeResult()

    monkeypatch.setattr(database, "engine", _SchemaRecorder())
    database.ensure_runtime_schema()

    details_idx = next(
        (
            idx
            for idx, stmt in enumerate(recorded_ddl)
            if "ALTER TABLE job_postings" in stmt
            and "ADD COLUMN IF NOT EXISTS details_fetched BOOLEAN NOT NULL DEFAULT TRUE" in stmt
        ),
        None,
    )
    transition_idx = next(
        (
            idx
            for idx, stmt in enumerate(recorded_ddl)
            if "ALTER TABLE job_postings" in stmt
            and "ADD COLUMN IF NOT EXISTS enriched_transition BOOLEAN NOT NULL DEFAULT FALSE" in stmt
        ),
        None,
    )
    backfill_idx = next(
        (
            idx
            for idx, stmt in enumerate(recorded_ddl)
            if "UPDATE job_postings" in stmt
            and "SET details_fetched = FALSE" in stmt
            and "WHERE details_fetched IS TRUE" in stmt
            and "AND raw_metadata IS NOT NULL" in stmt
            and "AND raw_metadata->>'detail_enriched' = 'false'" in stmt
        ),
        None,
    )
    assert details_idx is not None
    assert transition_idx is not None
    assert backfill_idx is not None
    assert backfill_idx > details_idx
    assert backfill_idx > transition_idx

    # save_scraped_jobs atomi upsert + visszaminősítés-védelem SQL ellenőrzése
    fake_engine = _StatefulFakeEngine()
    monkeypatch.setattr(database, "engine", fake_engine)
    database.save_scraped_jobs(source_id=10, jobs=[job_false])

    upsert_sql, upsert_params = fake_engine.executed_sql[0]
    assert upsert_params["details_fetched"] is False
    assert "WITH prev" not in upsert_sql
    assert "enriched_transition = (NOT job_postings.details_fetched AND EXCLUDED.details_fetched)" in upsert_sql
    assert "details_fetched = job_postings.details_fetched OR EXCLUDED.details_fetched" in upsert_sql
    assert "WHEN job_postings.details_fetched AND NOT EXCLUDED.details_fetched" in upsert_sql
    assert "RETURNING id, (xmax = 0) AS is_new, enriched_transition AS newly_enriched" in upsert_sql


def test_cleanup_expired_jobs_enforces_90_day_cutoff_and_sending_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup_expired_jobs 90 napos határral, is_active=FALSE és SENDING védelemmel töröl."""
    executed: list[tuple[str, dict[str, Any]]] = []

    class _CleanupEngine:
        def __init__(self, rowcount: int | None):
            self._rowcount = rowcount

        @contextmanager
        def begin(self):
            yield self

        def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            executed.append((str(statement), params or {}))
            return _FakeResult(rowcount=self._rowcount)

    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    expected_cutoff = now - timedelta(days=90)

    monkeypatch.setattr(database, "engine", _CleanupEngine(rowcount=7))
    deleted = database.cleanup_expired_jobs(retention_days=90, now=now)

    assert deleted == 7
    sql, params = executed[0]
    assert params["cutoff"] == expected_cutoff
    assert "DELETE FROM job_postings" in sql
    assert "is_active = FALSE" in sql
    assert "COALESCE(deactivated_at, last_seen_at) < :cutoff" in sql
    assert "NOT EXISTS" in sql
    assert "nl.status = 'SENDING'" in sql

    monkeypatch.setattr(database, "engine", _CleanupEngine(rowcount=None))
    assert database.cleanup_expired_jobs(retention_days=90, now=now) == 0


def test_deactivate_stale_jobs_transitions_queued_and_failed_to_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Elavult állás inaktiválásakor a QUEUED és FAILED értesítések SKIPPED státuszra váltanak."""
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    stale_job = JobPostingCreate(
        source_code="whc",
        external_id="WHC-STALE",
        title="Elavult állás",
        url="https://whc.hu/student/jobs/elavult-1",
    )
    fake_engine = _StatefulFakeEngine(
        jobs=[
            {
                "id": 101,
                "source_id": 10,
                "external_id": stale_job.external_id,
                "fingerprint": stale_job.fingerprint,
                "title": stale_job.title,
                "url": stale_job.url,
                "is_active": True,
                "last_seen_at": now - timedelta(minutes=180),
                "deactivated_at": None,
                "details_fetched": True,
            }
        ],
        notification_logs=[
            {"job_id": 101, "filter_id": 1, "status": "QUEUED", "sent_at": None, "error_message": None, "attempt_count": 0, "next_attempt_at": None},
            {"job_id": 101, "filter_id": 2, "status": "FAILED", "sent_at": None, "error_message": "hiba", "attempt_count": 1, "next_attempt_at": None},
            {"job_id": 101, "filter_id": 3, "status": "SENT", "sent_at": now, "error_message": None, "attempt_count": 1, "next_attempt_at": None},
            {"job_id": 101, "filter_id": 4, "status": "SENDING", "sent_at": None, "error_message": None, "attempt_count": 1, "next_attempt_at": None},
        ],
    )
    monkeypatch.setattr(database, "engine", fake_engine)

    deactivated = database.deactivate_stale_jobs(source_id=10, grace_minutes=120, now=now)

    assert deactivated == 1
    assert fake_engine.jobs_by_id[101]["is_active"] is False
    assert fake_engine.notification_logs[(101, 1)]["status"] == "SKIPPED"
    assert fake_engine.notification_logs[(101, 2)]["status"] == "SKIPPED"
    assert fake_engine.notification_logs[(101, 3)]["status"] == "SENT"
    assert fake_engine.notification_logs[(101, 4)]["status"] == "SENDING"


def test_claim_digest_notifications_marks_inactive_queued_skipped_and_claims_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim_digest_notifications az inaktív állások QUEUED sorait SKIPPED-re állítja és csak az aktívakat foglalja le."""
    now = datetime(2026, 11, 26, 19, 0, tzinfo=timezone.utc)
    inactive_job = JobPostingCreate(
        source_code="whc",
        external_id="WHC-OLD",
        title="Lejárt állás",
        url="https://whc.hu/student/jobs/lejart-1",
    )
    active_job = JobPostingCreate(
        source_code="whc",
        external_id="WHC-ACT",
        title="Aktív állás",
        url="https://whc.hu/student/jobs/aktiv-2",
    )
    fake_engine = _StatefulFakeEngine(
        filters=[{"id": 5, "is_active": True, "delivery_mode": "daily"}],
        jobs=[
            {
                "id": 201,
                "source_id": 10,
                "external_id": inactive_job.external_id,
                "fingerprint": inactive_job.fingerprint,
                "title": inactive_job.title,
                "url": inactive_job.url,
                "is_active": False,
                "details_fetched": True,
            },
            {
                "id": 202,
                "source_id": 10,
                "external_id": active_job.external_id,
                "fingerprint": active_job.fingerprint,
                "title": active_job.title,
                "url": active_job.url,
                "is_active": True,
                "details_fetched": True,
            },
        ],
        notification_logs=[
            {"job_id": 201, "filter_id": 5, "status": "QUEUED", "sent_at": None, "error_message": None, "attempt_count": 0, "next_attempt_at": None},
            {"job_id": 202, "filter_id": 5, "status": "QUEUED", "sent_at": None, "error_message": None, "attempt_count": 0, "next_attempt_at": None},
        ],
    )
    monkeypatch.setattr(database, "engine", fake_engine)

    claimed = database.claim_digest_notifications(filter_id=5, now=now)

    assert [job_id for job_id, _ in claimed] == [202]
    assert fake_engine.notification_logs[(201, 5)]["status"] == "SKIPPED"
    assert fake_engine.notification_logs[(201, 5)]["error_message"] == "Job posting expired before delivery."
    assert fake_engine.notification_logs[(202, 5)]["status"] == "SENDING"
    assert fake_engine.notification_logs[(202, 5)]["attempt_count"] == 1


def test_retry_failed_notifications_marks_inactive_job_skipped_without_telegram_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A _retry_failed_notifications az inaktív állás FAILED naplóját Telegram hívás nélkül SKIPPED-re állítja."""
    inactive_job = JobPostingCreate(
        source_code="whc",
        external_id="WHC-DEAD",
        title="Lejárt FAILED állás",
        city="Budapest",
        hourly_wage_min=2500,
        url="https://whc.hu/student/jobs/lejart-3",
    )
    active_job = JobPostingCreate(
        source_code="whc",
        external_id="WHC-LIVE",
        title="Aktív FAILED állás",
        city="Budapest",
        hourly_wage_min=2500,
        url="https://whc.hu/student/jobs/aktiv-4",
    )
    instant_filter = {
        "id": 7,
        "name": "Azonnali szűrő",
        "telegram_chat_id": "7777",
        "cities": ["Budapest"],
        "categories": None,
        "include_remote": True,
        "min_hourly_wage": 2000,
        "keywords_include": None,
        "keywords_exclude": None,
        "delivery_mode": "instant",
        "is_active": True,
    }
    fake_engine = _StatefulFakeEngine(
        filters=[instant_filter],
        jobs=[
            {
                "id": 301,
                "source_id": 10,
                "external_id": inactive_job.external_id,
                "fingerprint": inactive_job.fingerprint,
                "title": inactive_job.title,
                "city": inactive_job.city,
                "hourly_wage_min": inactive_job.hourly_wage_min,
                "url": inactive_job.url,
                "is_active": False,
                "details_fetched": True,
            },
            {
                "id": 302,
                "source_id": 10,
                "external_id": active_job.external_id,
                "fingerprint": active_job.fingerprint,
                "title": active_job.title,
                "city": active_job.city,
                "hourly_wage_min": active_job.hourly_wage_min,
                "url": active_job.url,
                "is_active": True,
                "details_fetched": True,
            },
        ],
        notification_logs=[
            {"job_id": 301, "filter_id": 7, "status": "FAILED", "sent_at": None, "error_message": "Telegram API hiba", "attempt_count": 1, "next_attempt_at": None},
            {"job_id": 302, "filter_id": 7, "status": "FAILED", "sent_at": None, "error_message": "Telegram API hiba", "attempt_count": 1, "next_attempt_at": None},
        ],
    )
    monkeypatch.setattr(database, "engine", fake_engine)
    monkeypatch.setattr(filter_engine_module, "engine", fake_engine)

    sent_ids: list[str] = []
    engine_service = FilterEngine()
    monkeypatch.setattr(
        engine_service.notifier,
        "send_job_alert",
        lambda job, chat_id: sent_ids.append(job.external_id) or True,
    )

    engine_service._retry_failed_notifications([instant_filter])

    assert sent_ids == ["WHC-LIVE"]
    assert fake_engine.notification_logs[(301, 7)]["status"] == "SKIPPED"
    assert fake_engine.notification_logs[(301, 7)]["error_message"] == "Job posting expired before delivery."
    assert fake_engine.notification_logs[(302, 7)]["status"] == "SENT"
