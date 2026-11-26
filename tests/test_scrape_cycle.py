from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock

from bs4 import BeautifulSoup
import httpx
import pytest

import database
import main as main_module
from schemas import JobPostingCreate
from scrapers.base import BaseScraper
from scrapers.mads import MadsScraper
from scrapers.melodiak import MeloDiakScraper
from scrapers.minddiak import MindDiakScraper
from scrapers.muisz import MuiszScraper
from scrapers.schonherz import SchonherzScraper

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _read_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _make_job(source_code: str = "whc", external_id: str = "WHC-1") -> JobPostingCreate:
    return JobPostingCreate(
        source_code=source_code,
        external_id=external_id,
        title="Teszt diákmunka",
        category="Informatika",
        city="Budapest",
        is_remote=False,
        hourly_wage_min=2200,
        hourly_wage_max=2500,
        wage_raw_text="2200 - 2500 Ft/óra",
        description="Teszt leírás",
        url=f"https://example.invalid/{external_id}",
    )


def _bind_transport(
    monkeypatch: pytest.MonkeyPatch,
    scraper: BaseScraper,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        scraper,
        "get_http_client",
        lambda: httpx.Client(
            transport=transport,
            headers=scraper.headers,
            timeout=scraper.timeout,
            follow_redirects=True,
        ),
    )


class _StubScraper(BaseScraper):
    source_code = "stub"
    source_name = "Stub Scraper"
    base_url = "https://stub.invalid"

    def __init__(self, jobs: list[JobPostingCreate], complete: bool):
        super().__init__()
        self._jobs = jobs
        self._complete = complete

    def fetch_jobs(self) -> list[JobPostingCreate]:
        self.last_scrape_complete = self._complete
        return list(self._jobs)


# --- 11. Schönherz és MŰISZ (valamint többi scraper) last_scrape_complete tesztek ---


def test_schonherz_complete_run_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teljes, hiba nélküli Schönherz bejárásnál last_scrape_complete True lesz."""
    debrecen_city = _read_fixture("schonherz_city_debrecen.html")
    category_it = _read_fixture("schonherz_category_it.html")
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    budapest_cat = (
        '<div class="col-md-8"><h3>Support gyakornok</h3>'
        '<a href="/diakmunka/budapest/it/602-support-gyakornok">Br. 2 500 Ft/óra</a></div>'
    )

    scraper = SchonherzScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=category_it, request=request)
        if path == "/diakmunkak/debrecen/irodai":
            return httpx.Response(
                200,
                text='<html><body><div class="job-list"></div></body></html>',
                request=request,
            )
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(200, text=budapest_cat, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert {job.external_id for job in jobs} == {"SCH-501", "SCH-602"}


def test_schonherz_city_or_category_error_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schönherz város- vagy kategóriaoldali hiba esetén a részleges futás last_scrape_complete=False marad."""
    debrecen_city = _read_fixture("schonherz_city_debrecen.html")
    category_it = _read_fixture("schonherz_category_it.html")
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'

    # 1. eset: egyik város oldal 500-as hibát ad -> continue
    scraper_city_err = SchonherzScraper()

    def city_error_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(500, text="error", request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(200, text=category_it, request=request)
        raise AssertionError(f"Váratlan kérés: {path}")

    _bind_transport(monkeypatch, scraper_city_err, city_error_handler)
    jobs_city_err = scraper_city_err.fetch_jobs()

    assert len(jobs_city_err) == 1
    assert scraper_city_err.last_scrape_complete is False

    # 2. eset: egyik kategória oldal hibázik -> részleges futás
    scraper_cat_err = SchonherzScraper()

    def category_error_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=category_it, request=request)
        if path == "/diakmunkak/debrecen/irodai":
            return httpx.Response(503, text="unavailable", request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(
                200,
                text='<html><body><div class="job-list"></div></body></html>',
                request=request,
            )
        raise AssertionError(f"Váratlan kérés: {path}")

    _bind_transport(monkeypatch, scraper_cat_err, category_error_handler)
    jobs_cat_err = scraper_cat_err.fetch_jobs()

    assert len(jobs_cat_err) == 1
    assert scraper_cat_err.last_scrape_complete is False


def test_muisz_complete_run_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teljes, hiba nélküli MŰISZ bejárásnál last_scrape_complete True lesz."""
    page1_html = _read_fixture("muisz_page1.html")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(
                200,
                text="<html><body><app-job-list></app-job-list></body></html>",
                request=request,
            )
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert [job.external_id for job in jobs] == ["MUISZ-7001"]


@pytest.mark.parametrize("failure_mode", ["http_500", "network_error", "repeat_break", "max_pages"])
def test_muisz_partial_break_or_error_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """MŰISZ HTTP hiba, kivétel, ismétlődő break vagy max_pages csonkolásnál last_scrape_complete False."""
    page1_html = _read_fixture("muisz_page1.html")
    page2_unique = page1_html.replace("--7001", "--7002")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    scraper.max_pages = 2

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if failure_mode == "http_500":
            return httpx.Response(500, text="error", request=request)
        if failure_mode == "network_error":
            raise httpx.ConnectTimeout("timeout", request=request)
        if failure_mode == "repeat_break":
            return httpx.Response(200, text=page1_html, request=request)
        if failure_mode == "max_pages":
            return httpx.Response(200, text=page2_unique, request=request)
        raise AssertionError(f"Ismeretlen mód: {failure_mode}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert len(jobs) >= 1
    assert scraper.last_scrape_complete is False


def test_existing_scrapers_update_last_scrape_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Meló-Diák, Mind-Diák és MADS scraperek is helyesen kezelik a last_scrape_complete jelzőt."""
    # Meló-Diák
    melodiak = MeloDiakScraper()
    melodiak.page_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        melodiak,
        lambda req: httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "resource": [
                        {
                            "slug": "teszt-munka-123",
                            "title": "Teszt munka",
                            "payment": "Br. 2 200 Ft/óra",
                            "city_name": "Budapest",
                            "work_text": "Leírás",
                        }
                    ],
                    "pagination": {"links": {"next": None}},
                },
            },
            request=req,
        ),
    )
    assert len(melodiak.fetch_jobs()) == 1
    assert melodiak.last_scrape_complete is True

    # Mind-Diák (hiba esetén False, sikeresnél True)
    minddiak = MindDiakScraper()
    _bind_transport(
        monkeypatch,
        minddiak,
        lambda req: httpx.Response(500, text="error", request=req),
    )
    assert minddiak.fetch_jobs() == []
    assert minddiak.last_scrape_complete is False

    _bind_transport(
        monkeypatch,
        minddiak,
        lambda req: httpx.Response(
            200,
            text='<div><h3>Admin diák</h3><a href="/diakmunka/admin-budapest-321">Részletek</a></div>',
            request=req,
        ),
    )
    assert len(minddiak.fetch_jobs()) == 1
    assert minddiak.last_scrape_complete is True

    # MADS
    mads = MadsScraper()
    mads.request_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        mads,
        lambda req: httpx.Response(
            200,
            text=(
                '<div><h3>IT gyakornok</h3><span>Budapest 2 400 Ft/óra</span>'
                '<a href="/munkak/diak/it/it-gyakornok-999">Megnézem</a></div>'
            ),
            request=req,
        ),
    )
    assert len(mads.fetch_jobs()) == 1
    assert mads.last_scrape_complete is True


# --- 12. scrape_cycle C1 tesztek ---


def test_scrape_cycle_skips_deactivation_when_scrape_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hiányos futásnál (last_scrape_complete=False) a scrape_cycle NEM hívja meg a deactivate_stale_jobs-t."""
    job = _make_job("muisz", "MUISZ-1")
    stub = _StubScraper([job], complete=False)

    mock_ensure_source = MagicMock(return_value=7)
    mock_save = MagicMock(return_value=[(101, job)])
    mock_deactivate = MagicMock(return_value=0)
    mock_cleanup = MagicMock(return_value=0)
    mock_filter_engine = MagicMock()

    monkeypatch.setattr(main_module, "ensure_source_exists", mock_ensure_source)
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", mock_deactivate)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", mock_cleanup)
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_engine)

    with caplog.at_level(logging.WARNING, logger="JobNotifier"):
        main_module.scrape_cycle(scrapers=[stub])

    mock_save.assert_called_once_with(7, [job])
    mock_deactivate.assert_not_called()
    mock_filter_engine.process_new_jobs.assert_called_once_with([(101, job)])
    assert any("inaktiválása kimarad" in rec.getMessage() for rec in caplog.records)


def test_scrape_cycle_calls_deactivation_with_unique_count_when_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teljes futásnál (last_scrape_complete=True) a scrape_cycle meghívja a deactivate_stale_jobs-t egyedi darabszámmal."""
    job1 = _make_job("whc", "WHC-1")
    job2 = _make_job("whc", "WHC-2")
    job1_dup = _make_job("whc", "WHC-1")
    stub = _StubScraper([job1, job2, job1_dup], complete=True)

    mock_save = MagicMock(return_value=[(201, job1)])
    mock_deactivate = MagicMock(return_value=3)
    mock_cleanup = MagicMock(return_value=0)
    mock_filter_engine = MagicMock()

    monkeypatch.setattr(main_module, "ensure_source_exists", MagicMock(return_value=9))
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", mock_deactivate)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", mock_cleanup)
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_engine)

    main_module.scrape_cycle(scrapers=[stub])

    mock_deactivate.assert_called_once_with(9, scraped_active_count=2)
    mock_filter_engine.process_new_jobs.assert_called_once_with([(201, job1)])


# --- 13. deactivate_stale_jobs arány-védelem tesztek ---


class _FakeExecuteResult:
    def __init__(self, scalar_val: Any = None, scalars_list: list[Any] | None = None):
        self._scalar_val = scalar_val
        self._scalars_list = scalars_list if scalars_list is not None else []

    def scalar_one(self) -> Any:
        return self._scalar_val

    def scalars(self) -> "_FakeExecuteResult":
        return self

    def all(self) -> list[Any]:
        return list(self._scalars_list)


class _FakeEngine:
    def __init__(self, active_count: int, deactivated_ids: list[int]):
        self.active_count = active_count
        self.deactivated_ids = deactivated_ids
        self.executed_sql: list[tuple[str, dict[str, Any]]] = []

    @contextmanager
    def begin(self):
        conn = self
        yield conn

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeExecuteResult:
        sql = str(statement)
        self.executed_sql.append((sql, params or {}))
        if "SELECT COUNT(*) FROM job_postings" in sql:
            return _FakeExecuteResult(scalar_val=self.active_count)
        if "UPDATE job_postings" in sql:
            return _FakeExecuteResult(scalars_list=self.deactivated_ids)
        if "UPDATE notification_logs" in sql:
            return _FakeExecuteResult()
        raise AssertionError(f"Váratlan SQL lekérdezés: {sql}")


def test_deactivate_stale_jobs_ratio_guard_skips_when_under_50_percent_and_at_least_5_active(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ha legalább 5 aktív állás van és a letöltött darabszám < 50%, warninggal kihagyja a deaktiválást."""
    fake_engine = _FakeEngine(active_count=10, deactivated_ids=[1, 2, 3])
    monkeypatch.setattr(database, "engine", fake_engine)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Database"):
        deactivated = database.deactivate_stale_jobs(
            source_id=5,
            now=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc),
            scraped_active_count=4,
        )

    assert deactivated == 0
    assert len(fake_engine.executed_sql) == 1
    assert "SELECT COUNT(*) FROM job_postings" in fake_engine.executed_sql[0][0]
    assert any(
        "scraped_active_count=4" in rec.getMessage() and "active_count=10" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.parametrize(
    ("active_count", "scraped_active_count"),
    [
        (10, 5),   # pontosan 50% -> engedélyezett
        (5, 3),    # >= 50% -> engedélyezett
        (4, 1),    # aktív < 5 -> engedélyezett
        (10, None),  # visszafelé kompatibilis alapértelmezett hívás
    ],
)
def test_deactivate_stale_jobs_runs_when_ratio_or_count_threshold_allows(
    monkeypatch: pytest.MonkeyPatch,
    active_count: int,
    scraped_active_count: int | None,
) -> None:
    """50%-os vagy magasabb aránynál, illetve 5 alatti aktív darabszámnál a deaktiválás lefut."""
    fake_engine = _FakeEngine(active_count=active_count, deactivated_ids=[11, 12])
    monkeypatch.setattr(database, "engine", fake_engine)

    deactivated = database.deactivate_stale_jobs(
        source_id=5,
        now=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc),
        scraped_active_count=scraped_active_count,
    )

    assert deactivated == 2
    assert any("UPDATE job_postings" in sql for sql, _ in fake_engine.executed_sql)
    assert any("UPDATE notification_logs" in sql for sql, _ in fake_engine.executed_sql)


# --- 14. scrape_cycle I1 teszt ---


def test_scrape_cycle_notifies_new_jobs_even_if_deactivation_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ha a deactivate_stale_jobs kivételt dob, a hiba naplózódik, de az új állások értesítése lefut."""
    job = _make_job("whc", "WHC-555")
    stub = _StubScraper([job], complete=True)
    stub.source_code = "whc"
    stub.source_name = "WHC Student"

    mock_save = MagicMock(return_value=[(555, job)])
    mock_deactivate = MagicMock(side_effect=RuntimeError("DB deadlock"))
    mock_cleanup = MagicMock(return_value=0)
    mock_filter_engine = MagicMock()

    monkeypatch.setattr(main_module, "ensure_source_exists", MagicMock(return_value=42))
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", mock_deactivate)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", mock_cleanup)
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_engine)

    with caplog.at_level(logging.ERROR, logger="JobNotifier"):
        main_module.scrape_cycle(scrapers=[stub])

    mock_save.assert_called_once_with(42, [job])
    mock_deactivate.assert_called_once_with(42, scraped_active_count=1)
    mock_filter_engine.process_new_jobs.assert_called_once_with([(555, job)])
    assert any(
        "source_code=whc" in rec.getMessage()
        and "source_id=42" in rec.getMessage()
        and rec.exc_info is not None
        for rec in caplog.records
    )


# --- 15. MŰISZ hiányzó ID és Meló-Diák / scrape_cycle szabályosan üres lista tesztek ---


def test_muisz_missing_id_card_marks_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ha a MŰISZ listában egy kártyából hiányzik az azonosító, last_scrape_complete False marad."""
    valid_html = _read_fixture("muisz_page1.html")
    missing_id_card = (
        "<app-job-list-item>"
        "<h6>Azonosító nélküli diákmunka</h6>"
        '<a class="link-button" href="/hu/diakmunkaink/hiba-nelkuli-link">Részletek</a>'
        "</app-job-list-item>"
    )
    page1_html = valid_html.replace("</body>", f"{missing_id_card}</body>")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(
                200,
                text="<html><body><app-job-list></app-job-list></body></html>",
                request=request,
            )
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is False
    assert any("azonosító nélküli" in rec.getMessage() for rec in caplog.records)


def test_melodiak_valid_empty_api_response_sets_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Szabályosan üres Meló-Diák API-válasz esetén üres lista és last_scrape_complete=True tér vissza."""
    scraper = MeloDiakScraper()
    scraper.page_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "resource": [],
                    "pagination": {"links": {"next": None}},
                },
            },
            request=req,
        ),
    )

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True


@pytest.mark.parametrize(
    ("status_code", "payload", "raw_text"),
    [
        (
            200,
            {"success": False, "data": {"resource": [], "pagination": {"links": {"next": None}}}},
            None,
        ),
        (
            200,
            {"success": True, "data": {"pagination": {"links": {"next": None}}}},
            None,
        ),
        (
            200,
            {"success": True, "data": {"resource": [], "pagination": {"links": {}}}},
            None,
        ),
        (200, None, "<html>Nem JSON karbantartási oldal</html>"),
        (500, None, "Internal Server Error"),
    ],
)
def test_melodiak_invalid_api_response_raises_and_keeps_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    payload: dict[str, Any] | None,
    raw_text: str | None,
) -> None:
    """Hibás vagy váratlan Meló-Diák API-válasz kivételt dob és last_scrape_complete False marad."""
    scraper = MeloDiakScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if payload is not None:
            return httpx.Response(status_code, json=payload, request=request)
        return httpx.Response(status_code, text=raw_text or "", request=request)

    _bind_transport(monkeypatch, scraper, handler)

    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        scraper.fetch_jobs()

    assert scraper.last_scrape_complete is False


def test_scrape_cycle_empty_complete_list_deactivates_below_threshold_and_guards_above(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Üres, de teljes futásnál a scrape_cycle nem ment, de meghívja a deactivate_stale_jobs(scraped_active_count=0)-t."""
    # 1. eset: <5 aktív állás -> a maradék elavult hirdetések lezáródnak
    stub_small = _StubScraper([], complete=True)
    stub_small.source_code = "melodiak"
    stub_small.source_name = "Meló-Diák Iskolaszövetkezet"
    fake_engine_small = _FakeEngine(active_count=3, deactivated_ids=[1, 2, 3])
    mock_save_small = MagicMock()
    mock_filter_small = MagicMock()

    monkeypatch.setattr(database, "engine", fake_engine_small)
    monkeypatch.setattr(main_module, "ensure_source_exists", MagicMock(return_value=11))
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save_small)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", database.deactivate_stale_jobs)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", MagicMock(return_value=0))
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_small)

    main_module.scrape_cycle(scrapers=[stub_small])

    mock_save_small.assert_not_called()
    assert any("UPDATE job_postings" in sql for sql, _ in fake_engine_small.executed_sql)
    assert any("UPDATE notification_logs" in sql for sql, _ in fake_engine_small.executed_sql)
    mock_filter_small.process_new_jobs.assert_called_once_with([])

    # 2. eset: >=5 aktív állás -> arány-védelem megakadályozza a tömeges inaktiválást
    stub_large = _StubScraper([], complete=True)
    stub_large.source_code = "melodiak"
    stub_large.source_name = "Meló-Diák Iskolaszövetkezet"
    fake_engine_large = _FakeEngine(active_count=5, deactivated_ids=[1, 2, 3, 4, 5])
    mock_save_large = MagicMock()

    monkeypatch.setattr(database, "engine", fake_engine_large)
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save_large)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Database"):
        main_module.scrape_cycle(scrapers=[stub_large])

    mock_save_large.assert_not_called()
    assert not any("UPDATE job_postings" in sql for sql, _ in fake_engine_large.executed_sql)
    assert any(
        "scraped_active_count=0" in rec.getMessage() and "active_count=5" in rec.getMessage()
        for rec in caplog.records
    )


def test_scrape_cycle_empty_incomplete_list_skips_save_and_deactivation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Üres és hiányos (last_scrape_complete=False) futásnál se mentés, se deaktiválás nem fut."""
    stub = _StubScraper([], complete=False)
    mock_save = MagicMock()
    mock_deactivate = MagicMock()
    mock_filter_engine = MagicMock()

    monkeypatch.setattr(main_module, "ensure_source_exists", MagicMock(return_value=15))
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", mock_deactivate)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", MagicMock(return_value=0))
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_engine)

    with caplog.at_level(logging.WARNING, logger="JobNotifier"):
        main_module.scrape_cycle(scrapers=[stub])

    mock_save.assert_not_called()
    mock_deactivate.assert_not_called()
    mock_filter_engine.process_new_jobs.assert_called_once_with([])
    assert any("inaktiválása kimarad" in rec.getMessage() for rec in caplog.records)


# --- 16. Karbantartási / váratlan HTML oldal felismerése (MADS, Schönherz, MŰISZ) ---


def test_mads_maintenance_html_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MADS karbantartási vagy csupasz HTML válasz esetén (1. vagy 2. oldalon) last_scrape_complete False marad."""
    maintenance_html = "<html><body><h1>Karbantartás alatt</h1><p>Kérjük, próbálja később.</p></body></html>"

    # 1. eset: 1. oldalon karbantartási oldal
    scraper_p1 = MadsScraper()
    scraper_p1.request_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        scraper_p1,
        lambda req: httpx.Response(200, text=maintenance_html, request=req),
    )
    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Mads"):
        jobs_p1 = scraper_p1.fetch_jobs()

    assert jobs_p1 == []
    assert scraper_p1.last_scrape_complete is False
    assert any("Váratlan MADS oldal struktúra" in rec.getMessage() for rec in caplog.records)

    # 2. eset: érvényes 1. oldal + karbantartási 2. oldal
    caplog.clear()
    page1_html = (
        '<html><body><div><h3>IT gyakornok</h3><span>Budapest 2 400 Ft/óra</span>'
        '<a href="/munkak/diak/it/it-gyakornok-999">Megnézem</a></div>'
        '<a rel="next" href="/munkak/diak?page=2">Következő oldal</a></body></html>'
    )
    scraper_p2 = MadsScraper()
    scraper_p2.request_delay_seconds = 0

    def handler_p2(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=maintenance_html, request=request)
        raise AssertionError(f"Váratlan MADS kérés: {request.url}")

    _bind_transport(monkeypatch, scraper_p2, handler_p2)
    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Mads"):
        jobs_p2 = scraper_p2.fetch_jobs()

    assert [job.external_id for job in jobs_p2] == ["MADS-999"]
    assert scraper_p2.last_scrape_complete is False
    assert any("2. oldal" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "empty_html",
    [
        '<html><body><form action="/munkak/diak"></form><p>Nincs találat.</p></body></html>',
        '<html><body><nav><a href="/munkak/diak">Diákmunkák</a></nav><p>Jelenleg nincs elérhető diákmunka.</p></body></html>',
    ],
)
def test_mads_valid_empty_no_results_page_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
    empty_html: str,
) -> None:
    """Érvényes üres MADS 'nincs találat' oldal esetén üres lista és last_scrape_complete=True tér vissza."""
    scraper = MadsScraper()
    scraper.request_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(200, text=empty_html, request=req),
    )

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True


def test_schonherz_maintenance_html_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Schönherz karbantartási HTML válasz esetén város- és kategóriaoldalon is last_scrape_complete False marad."""
    maintenance_html = "<html><body><h1>Karbantartás alatt</h1><p>Hamarosan visszatérünk.</p></body></html>"
    debrecen_city = _read_fixture("schonherz_city_debrecen.html")
    category_it = _read_fixture("schonherz_category_it.html")
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'

    # 1. eset: város oldalon karbantartási HTML (0 kategória link)
    scraper_city = SchonherzScraper()

    def city_maintenance_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=maintenance_html, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(200, text=category_it, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper_city, city_maintenance_handler)
    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Schonherz"):
        jobs_city = scraper_city.fetch_jobs()

    assert [job.external_id for job in jobs_city] == ["SCH-501"]
    assert scraper_city.last_scrape_complete is False
    assert any("nem tartalmazott kategória linket" in rec.getMessage() for rec in caplog.records)

    # 2. eset: érvényes város oldalak + karbantartási kategória oldal (HTTP 200, várt struktúra nélkül)
    caplog.clear()
    scraper_cat = SchonherzScraper()

    def category_maintenance_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=category_it, request=request)
        if path == "/diakmunkak/debrecen/irodai":
            return httpx.Response(200, text=maintenance_html, request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(
                200,
                text='<html><body><div class="job-list"></div></body></html>',
                request=request,
            )
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper_cat, category_maintenance_handler)
    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Schonherz"):
        jobs_cat = scraper_cat.fetch_jobs()

    assert [job.external_id for job in jobs_cat] == ["SCH-501"]
    assert scraper_cat.last_scrape_complete is False
    assert any("Váratlan Schönherz kategória oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "maintenance_page2",
    [
        "<html><body><h1>Karbantartás alatt</h1></body></html>",
        "<html><body><app-root><h1>Karbantartás alatt</h1></app-root></body></html>",
        '<html><body><app-root><header><a href="/hu/diakmunkaink">Diákmunkáink</a></header><h1>Karbantartás alatt</h1></app-root></body></html>',
    ],
)
def test_muisz_maintenance_page2_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    maintenance_page2: str,
) -> None:
    """MŰISZ érvényes 1. oldal + karbantartási 2. oldal esetén visszaadja az 1. oldal hirdetését, de last_scrape_complete False."""
    page1_html = _read_fixture("muisz_page1.html")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=maintenance_page2, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


# --- 17. Konténeren belüli karbantartási / hibaüzenet felismerése és regressziós tesztek ---


@pytest.mark.parametrize(
    "container_html",
    [
        '<html><body><div class="job-list"><h2>Karbantartás alatt</h2><p>Kérjük, próbálja később.</p></div></body></html>',
        '<html><body><form action="/munkak/diak"></form><div class="job-list"><p>Átmenetileg nem elérhető, hiba történt.</p></div></body></html>',
    ],
)
def test_mads_maintenance_inside_job_list_container_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    container_html: str,
) -> None:
    """MADS 1. oldali job-list konténeren belüli karbantartási üzenetnél 0 állás és last_scrape_complete=False."""
    scraper = MadsScraper()
    scraper.request_delay_seconds = 0
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(200, text=container_html, request=req),
    )

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Mads"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MADS oldal struktúra" in rec.getMessage() for rec in caplog.records)


def test_schonherz_maintenance_inside_category_job_list_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Schönherz érvényes városoldalak után a kategóriaoldal job-list konténerében lévő karbantartási üzenetnél last_scrape_complete=False."""
    debrecen_city = _read_fixture("schonherz_city_debrecen.html")
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    category_maintenance = (
        '<html><body><div class="job-list">'
        "<h1>Karbantartás alatt</h1><p>Az oldal átmenetileg nem elérhető.</p>"
        "</div></body></html>"
    )
    empty_category = '<html><body><div class="job-list"></div></body></html>'

    scraper = SchonherzScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=category_maintenance, request=request)
        if path in ("/diakmunkak/debrecen/irodai", "/diakmunkak/budapest/it"):
            return httpx.Response(200, text=empty_category, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Schonherz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert any(
        "Váratlan Schönherz kategória oldal struktúra" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.parametrize(
    "page2_html",
    [
        "<html><body><app-job-list><p>Karbantartás alatt, kérjük térjen vissza később.</p></app-job-list></body></html>",
        '<html><body><div class="job-list"><h2>503 Service Unavailable</h2><p>Technikai hiba történt.</p></div></body></html>',
    ],
)
def test_muisz_maintenance_inside_page2_container_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page2_html: str,
) -> None:
    """MŰISZ érvényes 1. oldal után a 2. oldal konténerében lévő karbantartási üzenetnél 1 állás és last_scrape_complete=False."""
    page1_html = _read_fixture("muisz_page1.html")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=page2_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "sample",
    [
        "KARBANTARTÁS ALATT",
        "rendszer karbantartas miatt nem mukodik",
        "Karbantartási munkálatok folynak",
        "Site under MAINTENANCE",
        "Átmenetileg\n\tnem\xa0elérhető",
        "Váratlan HIBA TÖRTÉNT az oldal betöltésekor",
        "503 Service Unavailable",
        "502 Bad Gateway",
        "504 Gateway Timeout",
        "403 Access Denied",
        "500 Internal Server Error",
        "Temporarily Unavailable",
        "Szerverhiba miatt a lista nem tölthető be",
        "Szerver hiba",
        "Technikai hiba lépett fel",
        "Karbantart&aacute;s alatt",
        '<html><body><div class="job-list"><p>Karbantart&aacute;s alatt</p></div></body></html>',
    ],
)
def test_base_scraper_has_maintenance_or_error_text_detects_patterns(sample: str) -> None:
    """A BaseScraper.has_maintenance_or_error_text ékezet- és kis/nagybetű-függetlenül felismeri a hibamintákat."""
    assert BaseScraper.has_maintenance_or_error_text(sample) is True


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "Nincs találat.",
        "Jelenleg nincs elérhető diákmunka.",
        "Jelenleg nincs aktív diákmunka.",
        '<html><body><div class="job-list"></div></body></html>',
        "<html><body><app-job-list></app-job-list></body></html>",
        (
            '<html><head><style>.err::after { content: "Karbantartás alatt"; }</style>'
            '<script>const msg = "Internal Server Error";</script></head>'
            '<body><div class="job-list"><p>Nincs találat.</p></div>'
            "<!-- Service Unavailable --><template><p>Bad Gateway</p></template></body></html>"
        ),
    ],
)
def test_base_scraper_has_maintenance_or_error_text_ignores_non_visible_and_empty_states(
    sample: str,
) -> None:
    """A segédfüggvény figyelmen kívül hagyja a script/style/template/komment elemeket és a valódi üres állapotokat."""
    assert BaseScraper.has_maintenance_or_error_text(sample) is False


def test_base_scraper_has_maintenance_or_error_text_does_not_mutate_soup() -> None:
    """BeautifulSoup átadásakor a látható szöveg kinyerése nem módosítja a DOM fát."""
    soup = BeautifulSoup(
        '<html><body><script>const err = "Karbantartás alatt";</script><div class="job-list"></div></body></html>',
        "lxml",
    )

    assert BaseScraper.has_maintenance_or_error_text(soup) is False
    assert soup.find("script") is not None


def test_maintenance_word_in_valid_job_cards_keeps_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 'karbantartás' szót tartalmazó valódi álláskártyák mindhárom scrapernél sikeres, teljes futást adnak."""
    # 1. MADS
    mads = MadsScraper()
    mads.request_delay_seconds = 0
    mads_html = (
        '<html><body><div class="job-list">'
        "<h3>Gépészeti karbantartás diákmunka</h3>"
        "<span>Budapest 2 400 Ft/óra - Épületek karbantartása és ellenőrzése.</span>"
        '<a href="/munkak/diak/muszaki/gepeszeti-karbantartas-888">Megnézem</a>'
        "</div></body></html>"
    )
    _bind_transport(
        monkeypatch,
        mads,
        lambda req: httpx.Response(200, text=mads_html, request=req),
    )
    mads_jobs = mads.fetch_jobs()
    assert [job.external_id for job in mads_jobs] == ["MADS-888"]
    assert "karbantartás" in mads_jobs[0].title.lower()
    assert mads.last_scrape_complete is True

    # 2. Schönherz
    schonherz = SchonherzScraper()
    schonherz_debrecen_city = '<html><body><a href="/diakmunkak/debrecen/it">IT</a></body></html>'
    schonherz_budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    schonherz_cat_with_maintenance_job = (
        '<html><body><div class="job-list"><div class="col-md-8">'
        "<h3>IT rendszer karbantartás gyakornok</h3>"
        '<div class="text"><span>Szerverek karbantartása és üzemeltetése.</span></div>'
        '<a href="/diakmunka/debrecen/it/509-it-rendszer-karbantartas">Br. 2 500 Ft/óra</a>'
        "</div></div></body></html>"
    )
    schonherz_empty_cat = '<html><body><div class="job-list"></div></body></html>'

    def schonherz_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=schonherz_debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=schonherz_budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=schonherz_cat_with_maintenance_job, request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(200, text=schonherz_empty_cat, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, schonherz, schonherz_handler)
    schonherz_jobs = schonherz.fetch_jobs()
    assert [job.external_id for job in schonherz_jobs] == ["SCH-509"]
    assert "karbantartás" in schonherz_jobs[0].title.lower()
    assert schonherz.last_scrape_complete is True

    # 3. MŰISZ
    muisz = MuiszScraper()
    muisz.page_delay_seconds = 0
    muisz_page1 = (
        "<html><body><app-job-list><app-job-list-item>"
        "<h6>Épület karbantartás támogató diák</h6>"
        '<div class="WageBox">Br. 2 200 Ft/óra</div>'
        '<div class="JobInfoRow">'
        '<span class="JobPropertyTitle">Helyszín:</span>'
        '<span class="JobPropertyValue">Budapest</span>'
        "</div>"
        '<div class="JobInfoRow">'
        '<span class="JobPropertyTitle">Feladat:</span>'
        '<span class="JobPropertyValue">Napi karbantartási feladatok</span>'
        "</div>"
        '<a class="link-button" href="/hu/diakmunkaink/epulet-karbantartas--7099">Részletek</a>'
        "</app-job-list-item></app-job-list></body></html>"
    )
    muisz_page2 = "<html><body><app-job-list></app-job-list></body></html>"

    def muisz_handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=muisz_page1, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=muisz_page2, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, muisz, muisz_handler)
    muisz_jobs = muisz.fetch_jobs()
    assert [job.external_id for job in muisz_jobs] == ["MUISZ-7099"]
    assert "karbantartás" in muisz_jobs[0].title.lower()
    assert muisz.last_scrape_complete is True


# --- 18. Rejtett elemek, betöltési hibaüzenetek és részleges betöltés alert bannerei ---


def test_mads_loading_error_in_container_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MADS 1. oldali listakonténer betöltési hibaüzenete esetén 0 állás és last_scrape_complete=False."""
    scraper = MadsScraper()
    scraper.request_delay_seconds = 0
    error_html = (
        '<html><body><div class="job-list">'
        "<p>A hirdetések betöltése sikertelen. Kérjük, próbálja később.</p>"
        "</div></body></html>"
    )
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(200, text=error_html, request=req),
    )

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Mads"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MADS oldal struktúra" in rec.getMessage() for rec in caplog.records)


def test_schonherz_loading_error_in_category_container_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Schönherz kategóriaoldali listakonténer betöltési hibaüzenete esetén last_scrape_complete=False."""
    debrecen_city = _read_fixture("schonherz_city_debrecen.html")
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    error_category = (
        '<html><body><div class="job-list">'
        "<p>A hirdetések betöltése sikertelen. Kérjük, próbálja később.</p>"
        "</div></body></html>"
    )
    empty_category = '<html><body><div class="job-list"></div></body></html>'

    scraper = SchonherzScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=error_category, request=request)
        if path in ("/diakmunkak/debrecen/irodai", "/diakmunkak/budapest/it"):
            return httpx.Response(200, text=empty_category, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Schonherz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert any(
        "Váratlan Schönherz kategória oldal struktúra" in rec.getMessage()
        for rec in caplog.records
    )


def test_muisz_loading_error_in_page2_container_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MŰISZ 2. oldal listakonténer betöltési hibaüzeneténél az 1. oldal állása megmarad, de last_scrape_complete=False."""
    page1_html = _read_fixture("muisz_page1.html")
    page2_html = (
        "<html><body><app-job-list>"
        "<p>A hirdetések betöltése sikertelen. Kérjük, próbálja később.</p>"
        "</app-job-list></body></html>"
    )
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=page2_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


def test_mads_partial_load_with_role_alert_keeps_job_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MADS részleges betöltésnél (1 érvényes állás + role='alert') az állás megmarad, last_scrape_complete=False."""
    scraper = MadsScraper()
    scraper.request_delay_seconds = 0
    partial_html = (
        '<html><body><div class="job-list">'
        "<div><h3>Backend gyakornok</h3><span>Budapest 2 600 Ft/óra</span>"
        '<a href="/munkak/diak/it/backend-gyakornok-901">Megnézem</a></div>'
        '<div role="alert">A további hirdetések betöltése sikertelen. Kérjük, próbálja később.</div>'
        "</div></body></html>"
    )
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(200, text=partial_html, request=req),
    )

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Mads"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MADS-901"]
    assert scraper.last_scrape_complete is False
    assert any("hibaüzenet banner" in rec.getMessage() for rec in caplog.records)


def test_schonherz_partial_load_with_role_alert_keeps_job_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Schönherz részleges betöltésnél (1 érvényes állás + role='alert') az állás megmarad, last_scrape_complete=False."""
    debrecen_city = '<html><body><a href="/diakmunkak/debrecen/it">IT</a></body></html>'
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    partial_category = (
        '<html><body><div class="job-list">'
        '<div class="col-md-8"><h3>Python fejlesztő gyakornok</h3>'
        '<div class="text"><span>Webes alkalmazások fejlesztése.</span></div>'
        '<a href="/diakmunka/debrecen/it/510-python-fejleszto-gyakornok">Br. 2 700 Ft/óra</a></div>'
        '<div role="alert">A további hirdetések betöltése sikertelen. Kérjük, próbálja később.</div>'
        "</div></body></html>"
    )
    empty_category = '<html><body><div class="job-list"></div></body></html>'

    scraper = SchonherzScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path == "/diakmunkak/debrecen/it":
            return httpx.Response(200, text=partial_category, request=request)
        if path == "/diakmunkak/budapest/it":
            return httpx.Response(200, text=empty_category, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Schonherz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["SCH-510"]
    assert scraper.last_scrape_complete is False
    assert any("hibaüzenet banner" in rec.getMessage() for rec in caplog.records)


def test_muisz_partial_load_with_role_alert_keeps_job_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MŰISZ részleges betöltésnél (1 érvényes állás + role='alert') az állás megmarad, last_scrape_complete=False."""
    page1_html = (
        "<html><body><app-job-list>"
        "<app-job-list-item>"
        "<h6>Adminisztratív diákmunka</h6>"
        '<div class="WageBox">Br. 2 300 Ft/óra</div>'
        '<div class="JobInfoRow">'
        '<span class="JobPropertyTitle">Helyszín:</span>'
        '<span class="JobPropertyValue">Budapest</span>'
        "</div>"
        '<a class="link-button" href="/hu/diakmunkaink/admin-diakmunka--7101">Részletek</a>'
        "</app-job-list-item>"
        '<div role="alert">A további hirdetések betöltése sikertelen. Kérjük, próbálja később.</div>'
        "</app-job-list></body></html>"
    )
    page2_html = "<html><body><app-job-list></app-job-list></body></html>"

    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=page2_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7101"]
    assert scraper.last_scrape_complete is False
    assert any("hibaüzenet banner" in rec.getMessage() for rec in caplog.records)


def test_mads_valid_empty_container_with_hidden_error_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Szabályosan üres MADS listakonténer mellett rejtett hibaüzenet ignorálódik és last_scrape_complete=True."""
    scraper = MadsScraper()
    scraper.request_delay_seconds = 0
    empty_html = (
        '<html><body><div class="job-list"><p>Nincs találat.</p></div>'
        "<div hidden>Internal Server Error</div></body></html>"
    )
    _bind_transport(
        monkeypatch,
        scraper,
        lambda req: httpx.Response(200, text=empty_html, request=req),
    )

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True


def test_schonherz_valid_empty_category_with_hidden_error_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Szabályosan üres Schönherz kategóriaoldalon a rejtett hibaüzenet ignorálódik és last_scrape_complete=True."""
    debrecen_city = '<html><body><a href="/diakmunkak/debrecen/it">IT</a></body></html>'
    budapest_city = '<html><body><a href="/diakmunkak/budapest/it">IT</a></body></html>'
    empty_with_hidden_err = (
        '<html><body><div class="job-list"></div>'
        "<div hidden>Internal Server Error</div></body></html>"
    )
    scraper = SchonherzScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/diakmunkak/debrecen":
            return httpx.Response(200, text=debrecen_city, request=request)
        if path == "/diakmunkak/budapest":
            return httpx.Response(200, text=budapest_city, request=request)
        if path in ("/diakmunkak/debrecen/it", "/diakmunkak/budapest/it"):
            return httpx.Response(200, text=empty_with_hidden_err, request=request)
        raise AssertionError(f"Váratlan Schönherz kérés: {path}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True


def test_muisz_valid_empty_page2_with_hidden_error_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MŰISZ érvényes 1. oldal után az üres 2. oldalon lévő rejtett hibaüzenet ignorálódik és last_scrape_complete=True."""
    page1_html = _read_fixture("muisz_page1.html")
    page2_html = (
        "<html><body><app-job-list></app-job-list>"
        "<div hidden>Internal Server Error</div></body></html>"
    )
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=page2_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is True


def test_muisz_valid_empty_page1_with_hidden_error_sets_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Szabályosan üres MŰISZ 1. oldal rejtett hibaüzenettel üres listát ad vissza és last_scrape_complete=True."""
    page1_html = (
        "<html><body><app-job-list><p>Nincs találat.</p></app-job-list>"
        "<div hidden>Internal Server Error</div></body></html>"
    )
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True
    assert requested_queries == [b""]


@pytest.mark.parametrize(
    "page1_html",
    [
        "<html><body><h1>Karbantartás alatt</h1><p>Kérjük, próbálja később.</p></body></html>",
        "<html><body><app-job-list><p>Karbantartás alatt, kérjük térjen vissza később.</p></app-job-list></body></html>",
    ],
)
def test_muisz_maintenance_page1_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page1_html: str,
) -> None:
    """MŰISZ 1. oldali látható karbantartási oldal esetén 0 állás, last_scrape_complete=False és warning napló."""
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert requested_queries == [b""]
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "page1_html",
    [
        "<html><body><app-job-filter><form><input name='q'></form></app-job-filter><p>Betöltés folyamatban…</p></body></html>",
        "<html><body><app-job-filter><form><input name='q'></form></app-job-filter><app-job-list></app-job-list></body></html>",
        "<html><body><app-job-filter></app-job-filter><app-job-list><p>Loading...</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Nincs találat.</p><p>Betöltés folyamatban…</p></app-job-list></body></html>",
    ],
)
def test_muisz_spa_loading_or_shell_page1_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page1_html: str,
) -> None:
    """MŰISZ 1. oldali SPA töltési állapot vagy kifejezett üresállapot nélküli shell esetén last_scrape_complete=False."""
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert requested_queries == [b""]
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "page1_html",
    [
        "<html><body><app-job-filter><p>Jelenleg nincs kiválasztott helyszín</p></app-job-filter><app-job-list></app-job-list></body></html>",
        '<html><body><div class="filter-panel"><p>Jelenleg nincs kiválasztott helyszín</p></div><app-job-list></app-job-list></body></html>',
        "<html><body><form><p>Jelenleg nincs kiválasztott helyszín</p></form><app-job-list></app-job-list></body></html>",
        '<html><body><div id="szűrő"><p>Jelenleg nincs kiválasztott helyszín</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div class="search-box"><p>Jelenleg nincs kiválasztott helyszín</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div id="kereső"><p>Jelenleg nincs kiválasztott helyszín</p></div><app-job-list></app-job-list></body></html>',
        "<html><body><div><p>Jelenleg nincs kiválasztott helyszín</p></div></body></html>",
    ],
)
def test_muisz_filter_panel_placeholder_page1_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page1_html: str,
) -> None:
    """MŰISZ 1. oldali 'Jelenleg nincs kiválasztott helyszín' szöveg (szűrőpanelben és csupasz div-ben is) nem érvényes üresállapot."""
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert requested_queries == [b""]
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "page1_html",
    [
        "<html><body><form><p>Nincs találat.</p></form><app-job-list></app-job-list></body></html>",
        "<html><body><form><p>Jelenleg nincs elérhető diákmunka.</p></form><app-job-list></app-job-list></body></html>",
        "<html><body><select><option>Nincs találat.</option></select><app-job-list></app-job-list></body></html>",
        "<html><body><select><option>Jelenleg nincs elérhető diákmunka.</option></select><app-job-list></app-job-list></body></html>",
        "<html><body><label>Nincs találat.</label><app-job-list></app-job-list></body></html>",
        "<html><body><label>Jelenleg nincs elérhető diákmunka.</label><app-job-list></app-job-list></body></html>",
        "<html><body><nav><p>Nincs találat.</p></nav><app-job-list></app-job-list></body></html>",
        "<html><body><header><p>Jelenleg nincs elérhető diákmunka.</p></header><app-job-list></app-job-list></body></html>",
        "<html><body><footer><p>Nincs találat.</p></footer><app-job-list></app-job-list></body></html>",
        '<html><body><div class="filter-panel"><p>Nincs találat.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div class="filter-panel"><p>Jelenleg nincs elérhető diákmunka.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div id="szuro-panel"><p>Nincs találat.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div id="szűrő"><p>Jelenleg nincs elérhető diákmunka.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div class="search-panel"><p>Nincs találat.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div id="kereso"><p>Jelenleg nincs elérhető diákmunka.</p></div><app-job-list></app-job-list></body></html>',
        '<html><body><div id="kereső"><p>Nincs találat.</p></div><app-job-list></app-job-list></body></html>',
        "<html><body><app-job-filter><p>Nincs találat.</p></app-job-filter><app-job-list></app-job-list></body></html>",
        "<html><body><app-job-filter><p>Jelenleg nincs elérhető diákmunka.</p></app-job-filter><app-job-list></app-job-list></body></html>",
        "<html><body><header><p>Karbantartás alatt</p></header><app-job-list><p>Nincs találat.</p></app-job-list></body></html>",
    ],
)
def test_muisz_empty_marker_inside_filter_form_or_nav_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page1_html: str,
) -> None:
    """Szűrő-, űrlap- vagy navigációs elemben lévő üresállapot-szöveg (illetve ott látható hibaüzenet) nem ad fals pozitívat."""
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is False
    assert requested_queries == [b""]
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


def test_muisz_has_explicit_empty_state_does_not_mutate_dom() -> None:
    """A MuiszScraper._has_explicit_empty_state(soup) nem módosítja a DOM-fát, a szűrőelemek megmaradnak."""
    filter_only_html = (
        "<html><body>"
        "<nav><p>Nincs találat.</p></nav>"
        "<app-job-filter>"
        "<form><label>Helyszín</label><select><option>Jelenleg nincs kiválasztott helyszín</option></select></form>"
        "</app-job-filter>"
        '<div class="filter-panel"><p>Jelenleg nincs elérhető diákmunka.</p></div>'
        '<div id="szűrő"><p>Nincs találat.</p></div>'
        "<app-job-list></app-job-list>"
        "</body></html>"
    )
    soup_false = BeautifulSoup(filter_only_html, "lxml")
    before_false = str(soup_false)

    assert MuiszScraper._has_explicit_empty_state(soup_false) is False
    assert str(soup_false) == before_false
    assert soup_false.find("nav") is not None
    assert soup_false.find("app-job-filter") is not None
    assert soup_false.find("form") is not None
    assert soup_false.select_one(".filter-panel") is not None
    assert soup_false.find(id="szűrő") is not None

    with_real_empty_html = (
        "<html><body>"
        "<app-job-filter><p>Jelenleg nincs kiválasztott helyszín</p></app-job-filter>"
        '<div class="search-box"><form><input name="q"></form></div>'
        "<app-job-list><p>Nincs találat.</p></app-job-list>"
        "</body></html>"
    )
    soup_true = BeautifulSoup(with_real_empty_html, "lxml")
    before_true = str(soup_true)

    assert MuiszScraper._has_explicit_empty_state(soup_true) is True
    assert str(soup_true) == before_true
    assert soup_true.find("app-job-filter") is not None
    assert soup_true.select_one(".search-box") is not None
    assert soup_true.find("form") is not None


@pytest.mark.parametrize(
    "page1_html",
    [
        (
            "<html><body>"
            "<app-job-filter><p>Jelenleg nincs kiválasztott helyszín</p></app-job-filter>"
            "<app-job-list><p>Nincs találat.</p></app-job-list>"
            "<div hidden>Internal Server Error</div>"
            "</body></html>"
        ),
        (
            "<html><body>"
            '<div class="filter-panel"><form><select><option>Összes</option></select></form></div>'
            "<app-job-list><p>Jelenleg nincs elérhető diákmunka.</p></app-job-list>"
            "</body></html>"
        ),
        "<html><body><app-job-list><p>Jelenleg nincs meghirdetett diákmunka.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Jelenleg nincs nyitott pozíció.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Jelenleg nincs állás a kiválasztott feltételekkel.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Jelenleg nincs munka ebben a kategóriában.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Jelenleg nincs hirdetés.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Nem található diákmunka.</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Nincs megjeleníthető állás.</p></app-job-list></body></html>",
    ],
)
def test_muisz_valid_empty_page1_variants_set_last_scrape_complete_true(
    monkeypatch: pytest.MonkeyPatch,
    page1_html: str,
) -> None:
    """A lista-területen megjelenő valódi üresállapot-üzenetek (szűrőpanel és rejtett hiba mellett is) last_scrape_complete=True értéket adnak."""
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0
    requested_queries: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_queries.append(request.url.query)
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert jobs == []
    assert scraper.last_scrape_complete is True
    assert requested_queries == [b""]


@pytest.mark.parametrize(
    "page2_html",
    [
        "<html><body><app-job-list><p>Betöltés folyamatban…</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Loading...</p></app-job-list></body></html>",
        "<html><body><app-job-list><p>Loading…</p></app-job-list></body></html>",
    ],
)
def test_muisz_spa_loading_page2_keeps_last_scrape_complete_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    page2_html: str,
) -> None:
    """MŰISZ érvényes 1. oldal után a 2. oldalon látható SPA töltési üzenetnél 1 állás és last_scrape_complete=False."""
    page1_html = _read_fixture("muisz_page1.html")
    scraper = MuiszScraper()
    scraper.page_delay_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.query == b"":
            return httpx.Response(200, text=page1_html, request=request)
        if request.url.query == b"page=2":
            return httpx.Response(200, text=page2_html, request=request)
        raise AssertionError(f"Váratlan MŰISZ kérés: {request.url}")

    _bind_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Muisz"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["MUISZ-7001"]
    assert scraper.last_scrape_complete is False
    assert any("Váratlan MŰISZ oldal struktúra" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "sample",
    [
        "betoltes folyamatban",
        "Betöltés folyamatban…",
        "toltes folyamatban",
        "Töltés folyamatban…",
        "Loading...",
        "Loading…",
    ],
)
def test_base_scraper_has_maintenance_or_error_text_detects_spa_loading_patterns(
    sample: str,
) -> None:
    """A has_maintenance_or_error_text felismeri a látható SPA töltési szövegeket (ékezettel és ellipszissel is)."""
    assert BaseScraper.has_maintenance_or_error_text(sample) is True


@pytest.mark.parametrize(
    "hidden_html",
    [
        '<html><body><p>Nincs találat.</p><div hidden>betoltes folyamatban</div></body></html>',
        '<html><body><p>Nincs találat.</p><div hidden>Betöltés folyamatban…</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: none">toltes folyamatban</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: none">Töltés folyamatban…</div></body></html>',
        '<html><body><p>Nincs találat.</p><div aria-hidden="true">Loading...</div></body></html>',
        '<html><body><p>Nincs találat.</p><div aria-hidden="true">Loading…</div></body></html>',
    ],
)
def test_base_scraper_has_maintenance_or_error_text_ignores_hidden_spa_loading_patterns(
    hidden_html: str,
) -> None:
    """A has_maintenance_or_error_text figyelmen kívül hagyja a rejtett SPA töltési elemeket."""
    assert BaseScraper.has_maintenance_or_error_text(hidden_html) is False


@pytest.mark.parametrize(
    "hidden_html",
    [
        '<html><body><p>Nincs találat.</p><div hidden><p>Internal Server Error</p></div></body></html>',
        '<html><body><p>Nincs találat.</p><div hidden="hidden">Karbantartás alatt</div></body></html>',
        '<html><body><p>Nincs találat.</p><div aria-hidden="true"><span>Hiba történt</span></div></body></html>',
        '<html><body><p>Nincs találat.</p><div aria-hidden=" TRUE ">Betöltése sikertelen</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: none">Internal Server Error</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="DISPLAY : NONE !important;">Service Unavailable</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: /* hidden */ none !important">Hiba történt</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="visibility: hidden">Bad Gateway</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: block; display: none">Szerverhiba</div></body></html>',
        '<html><body><p>Nincs találat.</p><div style="display: none !important; display: block">Szerverhiba</div></body></html>',
    ],
)
def test_base_scraper_extract_visible_text_ignores_hidden_elements(
    hidden_html: str,
) -> None:
    """Az extract_visible_text kihagyja a hidden, aria-hidden='true' és display:none/visibility:hidden elemeket."""
    soup = BeautifulSoup(hidden_html, "lxml")

    assert BaseScraper.extract_visible_text(soup) == "Nincs találat."
    assert BaseScraper.has_maintenance_or_error_text(soup) is False
    assert soup.find("div") is not None


@pytest.mark.parametrize(
    "visible_html",
    [
        '<html><body><div aria-hidden="false">Internal Server Error</div></body></html>',
        '<html><body><div style="display: block">Internal Server Error</div></body></html>',
        '<html><body><div style="display: none; display: block">Internal Server Error</div></body></html>',
        '<html><body><div style="visibility: hidden; visibility: visible">Hiba történt</div></body></html>',
        '<html><body><div style="/* display: none */ color: red;">Betöltése sikertelen</div></body></html>',
        '<html><body><div style="--display: none; content: \'display: none\';">Betöltése sikertelen</div></body></html>',
    ],
)
def test_base_scraper_extract_visible_text_keeps_visible_elements(
    visible_html: str,
) -> None:
    """Az extract_visible_text megtartja az aria-hidden='false', felülírt display:block és nem-rejtő style elemeket."""
    soup = BeautifulSoup(visible_html, "lxml")

    assert BaseScraper.extract_visible_text(soup) != ""
    assert BaseScraper.has_maintenance_or_error_text(soup) is True


@pytest.mark.parametrize(
    "sample",
    [
        "A hirdetések betöltése sikertelen. Kérjük, próbálja később.",
        "A hirdetesek betoltese sikertelen",
        "Nem sikerült betölteni az álláslistát.",
        "nem sikerult betolteni",
        "Sikertelen betöltés",
        "sikertelen betoltes",
        "Az oldal nem tölthető be",
        "nem toltheto be",
        "Kérjük, próbálja meg később!",
        "Probalja ujra kesobb",
        "Kérjük, próbálja meg újra!",
        "Próbáld később!",
        "Próbáld meg később!",
        "Próbáld újra!",
        "Próbáld meg újra!",
        "Failed to load listings",
        "Unable to load jobs",
        "Could not load more items",
        "Error loading results",
        "Please try again later.",
    ],
)
def test_base_scraper_has_maintenance_or_error_text_detects_loading_error_patterns(
    sample: str,
) -> None:
    """A has_maintenance_or_error_text felismeri a magyar (ékezetes és ékezet nélküli) és angol betöltési hibákat."""
    assert BaseScraper.has_maintenance_or_error_text(sample) is True


@pytest.mark.parametrize(
    "empty_text",
    [
        "Nincs találat.",
        "Jelenleg nincs elérhető diákmunka.",
        "Jelenleg nincs aktív diákmunka.",
        "Nem található diákmunka.",
        "Nincs megjeleníthető",
    ],
)
def test_base_scraper_has_maintenance_or_error_text_preserves_valid_empty_states(
    empty_text: str,
) -> None:
    """A valódi üres állapot szövegek továbbra sem adnak fals pozitív hibajelzést."""
    assert BaseScraper.has_maintenance_or_error_text(empty_text) is False


@pytest.mark.parametrize(
    "banner_html",
    [
        '<html><body><div role="alert">A hirdetések betöltése sikertelen.</div></body></html>',
        '<html><body><div role="ALERT">Internal Server Error</div></body></html>',
        '<html><body><div class="alert">Hiba történt az oldal betöltésekor.</div></body></html>',
        '<html><body><div class="alert-danger">Nem sikerült betölteni a listát.</div></body></html>',
        '<html><body><div class="alert-warning">Kérjük, próbálja meg később.</div></body></html>',
        '<html><body><p class="error">Failed to load jobs</p></body></html>',
        '<html><body><span class="error-message">Sikertelen betöltés</span></body></html>',
    ],
)
def test_base_scraper_has_alert_or_error_banner_detects_visible_error_banners(
    banner_html: str,
) -> None:
    """A has_alert_or_error_banner felismeri a látható alert/error elemekben lévő hibaüzeneteket."""
    assert BaseScraper.has_alert_or_error_banner(banner_html) is True


@pytest.mark.parametrize(
    "ignored_html",
    [
        "",
        "   ",
        '<html><body><div class="alert alert-info">Új diákigazolvány kedvezmény!</div></body></html>',
        '<html><body><div role="alert">Új diákmunkák érkeztek!</div></body></html>',
        '<html><body><p>A hirdetések betöltése sikertelen.</p></body></html>',
        '<html><body><div role="alert" hidden>Internal Server Error</div></body></html>',
        '<html><body><div class="alert" aria-hidden="true">Hiba történt</div></body></html>',
        '<html><body><div class="error" style="display: none">Betöltése sikertelen</div></body></html>',
        '<html><body><div class="error-message" style="visibility: hidden">Failed to load</div></body></html>',
        '<html><body><div hidden><div role="alert">Internal Server Error</div></div></body></html>',
        '<html><body><template><div class="alert">Hiba történt</div></template></body></html>',
        '<html><body><div style="display: none"><p class="error">Betöltése sikertelen</p></div></body></html>',
        '<html><body><div aria-hidden="true"><div class="alert-danger">Hiba történt</div></div></body></html>',
        '<html><body><div class="alert-warning"><span hidden>Internal Server Error</span><span>Info</span></div></body></html>',
    ],
)
def test_base_scraper_has_alert_or_error_banner_ignores_hidden_and_non_error_banners(
    ignored_html: str,
) -> None:
    """A has_alert_or_error_banner ignorálja a rejtett, rejtett szülőben lévő és nem-hiba alert elemeket."""
    assert BaseScraper.has_alert_or_error_banner(ignored_html) is False


def test_base_scraper_has_alert_or_error_banner_handles_direct_tag_argument() -> None:
    """Közvetlen alert Tag átadásakor is figyelembe veszi a saját és szülő láthatóságot, DOM-mutáció nélkül."""
    visible_soup = BeautifulSoup(
        '<section><div role="alert">A hirdetések betöltése sikertelen.</div></section>',
        "lxml",
    )
    visible_alert = visible_soup.select_one('[role="alert"]')
    assert visible_alert is not None
    assert BaseScraper.has_alert_or_error_banner(visible_alert) is True

    info_soup = BeautifulSoup(
        '<div class="alert alert-info">Új diákigazolvány kedvezmény!</div>',
        "lxml",
    )
    info_alert = info_soup.select_one(".alert")
    assert info_alert is not None
    assert BaseScraper.has_alert_or_error_banner(info_alert) is False

    hidden_parent_soup = BeautifulSoup(
        '<div hidden><div role="alert">Internal Server Error</div></div>',
        "lxml",
    )
    hidden_parent_alert = hidden_parent_soup.select_one('[role="alert"]')
    assert hidden_parent_alert is not None
    assert BaseScraper.has_alert_or_error_banner(hidden_parent_alert) is False
    assert hidden_parent_soup.find("div", attrs={"hidden": True}) is not None

    template_soup = BeautifulSoup(
        '<template><div class="alert">Hiba történt</div></template>',
        "lxml",
    )
    template_tag = template_soup.find("template")
    assert template_tag is not None
    template_alert = template_tag.find("div", class_="alert")
    assert template_alert is not None
    assert BaseScraper.has_alert_or_error_banner(template_alert) is False

    display_none_soup = BeautifulSoup(
        '<div style="display: none"><p class="error">Betöltése sikertelen</p></div>',
        "lxml",
    )
    display_none_error = display_none_soup.select_one(".error")
    assert display_none_error is not None
    assert BaseScraper.has_alert_or_error_banner(display_none_error) is False

