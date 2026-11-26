from pathlib import Path
import logging
from typing import Callable
from unittest.mock import MagicMock

import httpx
import pytest

import main as main_module
from scrapers.whc import (
    FALLBACK_CANONICAL_CITIES,
    WhcScraper,
    _CardSummary,
    _DetailData,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _read_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _make_card_html(
    offer_id: str,
    slug: str = "diakmunka",
    title: str = "Diákmunka ajánlat",
    location: str = "Budapest",
    lead: str = "Rugalmas diákmunka bruttó 2 200 Ft/óra bérezéssel.",
    tags: tuple[str, ...] = ("Informatika",),
    whc_ref: str | None = None,
    path_prefix: str = "/student/jobs/",
) -> str:
    tag_html = "".join(
        f'<a data-type="tag" href="/?job_filters_keywords=t">{tag}</a>'
        for tag in tags
    )
    ref_html = f"<span>{whc_ref}</span>" if whc_ref else ""
    loc_html = f'<div class="meta-location">{location}</div>' if location else ""
    lead_html = f"<p>{lead}</p>" if lead else ""
    return (
        '<div class="job-card">'
        f'<h3><a href="{path_prefix}{slug}-{offer_id}">{title}</a></h3>'
        f"{loc_html}"
        f'<div class="info">{lead_html}</div>'
        f'<div class="meta-category-info">{ref_html}{tag_html}</div>'
        "</div>"
    )


def _make_detail_html(
    title: str = "Részletes álláscím",
    location: str = "Budapest",
    lead: str = "Részletoldali bevezető.",
    wage_line: str = "Bruttó 2 500 Ft/óra bérezés",
    extra_items: tuple[str, ...] = (),
) -> str:
    extra_li = "".join(f"<li>{item}</li>" for item in extra_items)
    return (
        "<!DOCTYPE html><html><body>"
        '<section class="job-details-section">'
        '<div class="job-head-card">'
        f"<h1>{title}</h1>"
        f'<div class="meta-location">{location}</div>'
        f'<div class="info"><p>{lead}</p></div>'
        "</div>"
        '<div class="job-info">'
        "<h2>Amit kínálunk</h2>"
        f"<ul><li>{wage_line}</li>{extra_li}</ul>"
        "</div>"
        "</section>"
        "</body></html>"
    )


def _bind_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    scraper: WhcScraper,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    scraper.request_delay_seconds = 0
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        scraper,
        "get_http_client",
        lambda: httpx.Client(
            transport=transport,
            headers=scraper.headers,
            timeout=scraper.timeout,
            follow_redirects=False,
        ),
    )


def test_whc_empty_ajax_raises_and_does_not_fallback_to_featured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Üres WHC AJAX válasz kivételt dob és nem esik vissza a nyitóoldali kiemelt állásokra."""
    landing_html = _read_fixture("whc_landing.html")
    sitemap_xml = _read_fixture("whc_sitemap.xml")
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text=landing_html, request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text=sitemap_xml, request=request)
        if "block=Recru_Ajax" in str(request.url):
            return httpx.Response(200, text="   \n  ", request=request)
        raise AssertionError(f"Váratlan kérés: {request.url}")

    _bind_mock_transport(monkeypatch, scraper, handler)

    with pytest.raises(ValueError, match="üres választ"):
        scraper.fetch_jobs()

    assert scraper.last_scrape_complete is False


def test_whc_unparseable_json_ajax_raises_and_does_not_fallback_to_featured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nem parzolható/JSON hibaválasz az AJAX végpontról kivételt dob kiemelt kártya fallback nélkül."""
    landing_html = _read_fixture("whc_landing.html")
    invalid_json = _read_fixture("whc_ajax_invalid.json")
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text=landing_html, request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "block=Recru_Ajax" in str(request.url):
            return httpx.Response(200, text=invalid_json, request=request)
        raise AssertionError(f"Váratlan kérés: {request.url}")

    _bind_mock_transport(monkeypatch, scraper, handler)

    with pytest.raises(ValueError, match="nem-HTML/JSON"):
        scraper.fetch_jobs()

    assert scraper.last_scrape_complete is False


def test_whc_ajax_http_500_raises_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hibás AJAX HTTP státuszkód esetén kivétel keletkezik és last_scrape_complete False marad."""
    landing_html = _read_fixture("whc_landing.html")
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text=landing_html, request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "block=Recru_Ajax" in str(request.url):
            return httpx.Response(500, text="Internal Server Error", request=request)
        raise AssertionError(f"Váratlan kérés: {request.url}")

    _bind_mock_transport(monkeypatch, scraper, handler)

    with pytest.raises(httpx.HTTPStatusError):
        scraper.fetch_jobs()

    assert scraper.last_scrape_complete is False


def test_whc_handles_missing_html_and_xml_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hiányzó HTML/XML mezők (cím, lokáció, bér, leírás, sitemap, szekciók) biztonságos kezelése."""
    minimal_card = (
        '<div class="job-card">'
        '<a class="stretched-link" href="/student/jobs/minimal-diakmunka-30001">Részletek</a>'
        "</div>"
    )
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<broken-xml", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=minimal_card, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        if request.url.path == "/student/jobs/minimal-diakmunka-30001":
            return httpx.Response(200, text="<html><body><main>Üres</main></body></html>", request=request)
        raise AssertionError(f"Váratlan kérés: {url}")

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "WHC-30001"
    assert job.title == "Minimal diakmunka"
    assert job.category == "Diákmunka"
    assert job.city is None
    assert job.hourly_wage_min is None
    assert job.hourly_wage_max is None
    assert job.description is None
    assert job.raw_metadata["detail_enriched"] is False


@pytest.mark.parametrize(
    "wage_text",
    [
        "Havi 350 000 Ft fizetés",
        "Bruttó 250 000 Ft/hó",
        "Órabér: 2 200 Ft/nap",
        "Bruttó 500 Ft/óra",
        "Bruttó 15 000 Ft/óra",
        "Órabér: megegyezés szerint",
        "Versenyképes bérezés és cafeteria",
    ],
)
def test_whc_rejects_invalid_and_non_hourly_wages(wage_text: str) -> None:
    """Hibás, havi/napi vagy tartományon kívüli bérek nem kerülnek órabérként kinyerésre."""
    raw_wage, wage_min, wage_max = WhcScraper._extract_wage(
        {"Amit kínálunk": [wage_text]}
    )
    assert (raw_wage, wage_min, wage_max) == (None, None, None)


def test_whc_extracts_valid_hourly_wage_and_ignores_related_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valós órabér-tartomány kinyerése a részletoldalból, a hasonló ajánlatok blokk kizárásával."""
    landing_html = _read_fixture("whc_landing.html")
    page1_html = _read_fixture("whc_ajax_page1.html")
    detail_html = _read_fixture("whc_detail_valid.html")
    sitemap_xml = _read_fixture("whc_sitemap.xml")
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text=landing_html, request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text=sitemap_xml, request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=page1_html, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        if request.url.path == "/student/jobs/it-gyakornok-budapest-10001":
            return httpx.Response(200, text=detail_html, request=request)
        return httpx.Response(
            200,
            text=_make_detail_html(
                title="Raktári kisegítő",
                location="Győr",
                wage_line="Órabér: bruttó 1.950 Ft",
            ),
            request=request,
        )

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()
    jobs_by_id = {job.external_id: job for job in jobs}

    assert scraper.last_scrape_complete is True
    assert "WHC-10001" in jobs_by_id
    it_job = jobs_by_id["WHC-10001"]
    assert it_job.hourly_wage_min == 2500
    assert it_job.hourly_wage_max == 2900
    assert it_job.city == "Budapest"
    assert it_job.is_remote is True
    assert jobs_by_id["WHC-10002"].hourly_wage_min == 1950


def test_whc_deduplicates_cards_across_pages_and_featured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Azonos offer_id-val szereplő duplikált kártyák kiszűrése lapokon és kiemelt blokkon át."""
    card_1 = _make_card_html("40001", slug="admin-budapest", title="Adminisztrátor")
    card_2 = _make_card_html("40002", slug="pultos-szeged", title="Pultos", location="Szeged")
    landing_html = (
        '<html><body><div class="featured-job-card">'
        '<h3><a href="/student/jobs/admin-budapest-40001">Adminisztrátor</a></h3>'
        '<div class="meta-location">Budapest</div>'
        "</div></body></html>"
    )
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text=landing_html, request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=card_1 + card_1, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text=card_1 + card_2, request=request)
        if "page=3&" in url:
            return httpx.Response(200, text="", request=request)
        return httpx.Response(200, text=_make_detail_html(), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert [job.external_id for job in jobs] == ["WHC-40001", "WHC-40002"]


def test_whc_skips_404_and_410_detail_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 404 és 410 státuszú részletoldalak kihagyása a többi aktív hirdetés megtartásával."""
    page1 = (
        _make_card_html("50001", slug="aktiv-budapest", title="Aktív állás")
        + _make_card_html("50002", slug="torolt-404", title="Törölt 404")
        + _make_card_html("50003", slug="lejart-410", title="Lejárt 410")
    )
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=page1, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        if request.url.path.endswith("-50002"):
            return httpx.Response(404, text="Not Found", request=request)
        if request.url.path.endswith("-50003"):
            return httpx.Response(410, text="Gone", request=request)
        return httpx.Response(200, text=_make_detail_html(title="Aktív állás"), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert [job.external_id for job in jobs] == ["WHC-50001"]


def test_whc_infinite_pagination_loop_guard_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ismétlődő AJAX oldal-szignatúra esetén a lapozás leáll és last_scrape_complete False marad."""
    repeated_page = _make_card_html("60001", slug="ismetlodo-budapest", title="Ismétlődő állás")
    requested_pages = 0
    scraper = WhcScraper()
    scraper.max_pages = 10

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requested_pages
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "block=Recru_Ajax" in url:
            requested_pages += 1
            return httpx.Response(200, text=repeated_page, request=request)
        return httpx.Response(200, text=_make_detail_html(), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert requested_pages == 2
    assert [job.external_id for job in jobs] == ["WHC-60001"]
    assert scraper.last_scrape_complete is False


def test_whc_max_pages_limit_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A max_pages korlát elérésekor a lapozás leáll és last_scrape_complete False marad."""
    scraper = WhcScraper()
    scraper.max_pages = 2

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=_make_card_html("61001", slug="egy-budapest"), request=request)
        if "page=2&" in url:
            return httpx.Response(200, text=_make_card_html("61002", slug="ketto-budapest"), request=request)
        if "page=3&" in url:
            raise AssertionError("Nem lépheti túl a max_pages korlátot.")
        return httpx.Response(200, text=_make_detail_html(), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["WHC-61001", "WHC-61002"]
    assert scraper.last_scrape_complete is False


def test_whc_blocks_untrusted_redirect_with_zero_foreign_requests() -> None:
    """Idegen hostra vagy nem engedélyezett portra mutató 3xx redirect blokkolása 0 külső kéréssel."""
    scraper = WhcScraper()

    # A valódi HTTP kliensben is kikapcsolt az automatikus redirect-követés (M1)
    with scraper.get_http_client() as real_client:
        assert real_client.follow_redirects is False

    requested_hosts: list[tuple[str, int | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append((request.url.host, request.url.port))
        if request.url.path == "/student/jobs/redirect-foreign-1":
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example.com/phishing"},
                request=request,
            )
        if request.url.path == "/student/jobs/redirect-bad-port-2":
            return httpx.Response(
                301,
                headers={"Location": "https://whc.hu:8443/student/jobs/ok-2"},
                request=request,
            )
        if request.url.path == "/student/jobs/redirect-trusted-3":
            return httpx.Response(
                301,
                headers={"Location": "https://www.whc.hu/student/jobs/final-3"},
                request=request,
            )
        if request.url.host == "www.whc.hu" and request.url.path == "/student/jobs/final-3":
            return httpx.Response(200, text="ok", request=request)
        raise AssertionError(f"Váratlan kérés: {request.url}")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="Nem megbízható WHC URL"):
            scraper._get_validated(client, "https://whc.hu/student/jobs/redirect-foreign-1")

        with pytest.raises(ValueError, match="Nem megbízható WHC URL"):
            scraper._get_validated(client, "https://whc.hu/student/jobs/redirect-bad-port-2")

        ok_response = scraper._get_validated(
            client, "https://whc.hu/student/jobs/redirect-trusted-3"
        )
        assert ok_response.status_code == 200
        assert ok_response.text == "ok"

    assert all(host in {"whc.hu", "www.whc.hu"} for host, _ in requested_hosts)
    assert all(port in (None, 443) for _, port in requested_hosts)
    assert ("evil.example.com", None) not in requested_hosts


def test_whc_accented_slug_card_logs_warning_and_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ékezetes slug miatt kieső WHC kártya kihagyása és logger.warning naplózása (M2)."""
    accented_card = _make_card_html(
        "70001",
        slug="diákmunka-győr",
        title="Ékezetes slugos hirdetés",
    )
    valid_card = _make_card_html("70002", slug="erv-diakmunka", title="Érvényes hirdetés")
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=accented_card + valid_card, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        return httpx.Response(200, text=_make_detail_html(title="Érvényes hirdetés"), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Whc"):
        jobs = scraper.fetch_jobs()

    assert [job.external_id for job in jobs] == ["WHC-70002"]
    assert scraper.last_scrape_complete is False
    assert any(
        "diákmunka-győr-70001" in record.getMessage() and record.levelno == logging.WARNING
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("title", "lead", "body_lines", "slug"),
    [
        (
            "Online diákmunka rugalmas időben",
            "Jelentkezz a lenti gombra kattintva még ma!",
            ("Töltsd ki a lenti űrlapot.",),
            "online-diakmunka",
        ),
        (
            "Érd el álmaid fizetését diákként!",
            "Érd el céljaidat modern csapatunkban!",
            ("Lenti elérhetőségeinken várjuk a jelentkezésed.",),
            "erd-el-almaid-fizeteset",
        ),
        (
            "Ügyfélszolgálati gyakornok",
            "A tata nagyon büszke lenne rád, ha csatlakoznál!",
            ("Tata Consultancy projekt támogatása.",),
            "tata-consultancy-gyakornok",
        ),
        (
            "Rugalmas irodai asszisztens",
            "Helyszín: rugalmas. Jelentkezz a lenti linken!",
            ("Érdekes feladatok, érdemi szakmai tapasztalat.",),
            "rugalmas-irodai-asszisztens",
        ),
    ],
)
def test_whc_filters_false_positive_city_names_in_prose(
    title: str,
    lead: str,
    body_lines: tuple[str, ...],
    slug: str,
) -> None:
    """Köznapi magyar szavak ('lenti', 'Érd el', 'tata', ragozott szórészletek) nem adnak hamis várost."""
    matchers = WhcScraper._build_city_matchers(FALLBACK_CANONICAL_CITIES)
    card = _CardSummary(
        offer_id="80001",
        url=f"https://whc.hu/student/jobs/{slug}-80001",
        title=title,
        raw_location="",
        lead=lead,
        tags=("Diákmunka",),
        whc_ref=None,
    )
    detail = _DetailData(
        title=title,
        raw_location=None,
        lead=lead,
        tags=(),
        whc_ref=None,
        canonical_url=card.url,
        sections=(("Feladatok", body_lines),),
        raw_wage=None,
        wage_min=None,
        wage_max=None,
        detail_enriched=True,
    )

    city, source = WhcScraper._resolve_city(card, detail, matchers)

    assert city is None
    assert source == "unresolved"


@pytest.mark.parametrize(
    ("title", "raw_location", "lead", "body_lines", "expected_city"),
    [
        ("IT gyakornok", "", "Budapesten keresünk fejlesztőt.", (), "Budapest"),
        ("Mérnök hallgató", "", "Győri partnerünkhöz várjuk jelentkezésed.", (), "Győr"),
        ("Hostess diákmunka", "", "Szegeden rendezvénytámogatás.", (), "Szeged"),
        ("Könyvelési asszisztens", "", "Debreceni irodánkba keresünk diákot.", (), "Debrecen"),
        ("Eladó diákmunka", "", "Pécsi üzletünkbe keresünk kollégát.", (), "Pécs"),
        ("Raktári kisegítő", "", "", ("Munkavégzés helye: Érd",), "Érd"),
        ("Operátor", "", "", ("Helyszín: Tata",), "Tata"),
        ("Csomagoló diák", "", "", ("Munkavégzés helye: Lenti",), "Lenti"),
        ("Raktáros diákmunka", "", "Érden található telephelyünkre keresünk diákot.", (), "Érd"),
        ("Gyakornok", "", "Tatán induló projektünkhöz várunk.", (), "Tata"),
        ("Üzemi kisegítő", "", "Lentiben lévő üzemünkbe keresünk diákot.", (), "Lenti"),
        ("Raktáros - Érd", "", "Kezdés azonnal.", (), "Érd"),
        ("Operátor (Tata)", "", "Könnyű betanulás.", (), "Tata"),
        ("Diákmunka", "8960 Lenti", "Jelentkezz most.", (), "Lenti"),
    ],
)
def test_whc_recognizes_real_hungarian_cities_and_explicit_locations(
    title: str,
    raw_location: str,
    lead: str,
    body_lines: tuple[str, ...],
    expected_city: str,
) -> None:
    """Valódi magyar városnevek (Budapest, Győr, Szeged, Debrecen, Pécs, Érd, Tata, Lenti) felismerése."""
    matchers = WhcScraper._build_city_matchers(FALLBACK_CANONICAL_CITIES)
    card = _CardSummary(
        offer_id="81001",
        url="https://whc.hu/student/jobs/diakmunka-ajanlat-81001",
        title=title,
        raw_location=raw_location,
        lead=lead,
        tags=("Diákmunka",),
        whc_ref=None,
    )
    detail = _DetailData(
        title=title,
        raw_location=raw_location or None,
        lead=lead or None,
        tags=(),
        whc_ref=None,
        canonical_url=card.url,
        sections=(("Információk", body_lines),) if body_lines else (),
        raw_wage=None,
        wage_min=None,
        wage_max=None,
        detail_enriched=True,
    )

    city, _ = WhcScraper._resolve_city(card, detail, matchers)

    assert city == expected_city


def test_whc_detail_fetch_budget_saves_remaining_cards_with_summary_data(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MAX_DETAIL_FETCHES_PER_CYCLE elérése után a maradék kártyák alapadatokkal, extra HTTP hívás nélkül mentődnek."""
    page1 = "".join(
        _make_card_html(
            str(91000 + idx),
            slug=f"diakmunka-{idx}",
            title=f"Diákmunka {idx}",
            location="Budapest",
            lead=f"Alapadat leírás {idx}, bruttó 2 100 Ft/óra.",
        )
        for idx in range(1, 5)
    )
    detail_requests: list[str] = []
    scraper = WhcScraper(max_detail_fetches_per_cycle=2)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=page1, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        if request.url.path.startswith("/student/jobs/"):
            detail_requests.append(request.url.path)
            return httpx.Response(
                200,
                text=_make_detail_html(
                    title="Gazdagított cím",
                    location="Budapest",
                    wage_line="Bruttó 2 800 Ft/óra",
                ),
                request=request,
            )
        raise AssertionError(f"Váratlan kérés: {url}")

    _bind_mock_transport(monkeypatch, scraper, handler)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Whc"):
        first_cycle_jobs = scraper.fetch_jobs()

    assert scraper.last_scrape_complete is True
    assert len(first_cycle_jobs) == 4
    assert len(detail_requests) == 2
    assert sum(1 for job in first_cycle_jobs if job.raw_metadata["detail_enriched"]) == 2
    assert sum(1 for job in first_cycle_jobs if not job.raw_metadata["detail_enriched"]) == 2
    assert all(job.details_fetched is job.raw_metadata["detail_enriched"] for job in first_cycle_jobs)

    # A limit feletti kártyák alapadatai megmaradnak (cím, város, kártya lead órabére)
    summary_jobs = [job for job in first_cycle_jobs if not job.raw_metadata["detail_enriched"]]
    assert [job.external_id for job in summary_jobs] == ["WHC-91003", "WHC-91004"]
    assert all(job.city == "Budapest" and job.hourly_wage_min == 2100 for job in summary_jobs)
    assert any("részletoldal-lekérési keret elfogyott" in rec.getMessage() for rec in caplog.records)

    # Második ciklusban az első 2 cache-ből jön (nem fogyaszt keretet), így a maradék 2 is gazdagodik
    second_cycle_jobs = scraper.fetch_jobs()
    assert len(detail_requests) == 4
    assert all(job.raw_metadata["detail_enriched"] for job in second_cycle_jobs)
    assert all(job.details_fetched is True for job in second_cycle_jobs)


def test_whc_unparseable_card_and_parse_exception_mark_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Parzolhatatlan vagy kivételt dobó WHC kártya esetén az 1. oldalon last_scrape_complete False marad."""
    # 1. eset: hiányzó link/azonosító miatt None-t visszaadó kártya
    missing_link_card = '<div class="job-card"><h3>Link nélküli kártya</h3></div>'
    valid_card = _make_card_html("71001", slug="erv-diakmunka", title="Érvényes állás")
    scraper_none = WhcScraper()

    def handler_none(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=missing_link_card + valid_card, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        return httpx.Response(200, text=_make_detail_html(title="Érvényes állás"), request=request)

    _bind_mock_transport(monkeypatch, scraper_none, handler_none)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Whc"):
        jobs_none = scraper_none.fetch_jobs()

    assert [job.external_id for job in jobs_none] == ["WHC-71001"]
    assert scraper_none.last_scrape_complete is False

    # 2. eset: _parse_card kivételt dob az egyik kártyán
    caplog.clear()
    card_a = _make_card_html("71002", slug="hibas-kartya", title="Hibás kártya")
    card_b = _make_card_html("71003", slug="jo-kartya", title="Jó kártya")
    scraper_exc = WhcScraper()
    orig_parse_card = WhcScraper._parse_card

    def flaky_parse_card(card_el):
        if "71002" in str(card_el):
            raise RuntimeError("Váratlan kártyaszerkezet")
        return orig_parse_card(card_el)

    def handler_exc(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=card_a + card_b, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text="", request=request)
        return httpx.Response(200, text=_make_detail_html(title="Jó kártya"), request=request)

    _bind_mock_transport(monkeypatch, scraper_exc, handler_exc)
    monkeypatch.setattr(scraper_exc, "_parse_card", flaky_parse_card)

    with caplog.at_level(logging.WARNING, logger="JobNotifier.Scrapers.Whc"):
        jobs_exc = scraper_exc.fetch_jobs()

    assert [job.external_id for job in jobs_exc] == ["WHC-71003"]
    assert scraper_exc.last_scrape_complete is False
    assert any("Váratlan kártyaszerkezet" in rec.getMessage() for rec in caplog.records)


def test_whc_page2_maintenance_html_marks_incomplete_and_skips_deactivation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 2. oldali HTTP 200 karbantartási oldal (.job-card nélkül) hiányos futást jelez, és a scrape_cycle nem deaktivál."""
    page1_card = _make_card_html("72001", slug="stabil-allas", title="Stabil állás")
    maintenance_html = (
        "<!DOCTYPE html><html><body>"
        '<div class="maintenance"><h1>Karbantartás folyamatban</h1></div>'
        "</body></html>"
    )
    scraper = WhcScraper()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/student/allasok":
            return httpx.Response(200, text="<html><body></body></html>", request=request)
        if request.url.path == "/sitemap_jobs.xml":
            return httpx.Response(200, text="<urlset/>", request=request)
        if "page=1&" in url:
            return httpx.Response(200, text=page1_card, request=request)
        if "page=2&" in url:
            return httpx.Response(200, text=maintenance_html, request=request)
        return httpx.Response(200, text=_make_detail_html(title="Stabil állás"), request=request)

    _bind_mock_transport(monkeypatch, scraper, handler)

    mock_save = MagicMock(return_value=[])
    mock_deactivate = MagicMock(return_value=0)
    mock_cleanup = MagicMock(return_value=0)
    mock_filter_engine = MagicMock()

    monkeypatch.setattr(main_module, "ensure_source_exists", MagicMock(return_value=12))
    monkeypatch.setattr(main_module, "save_scraped_jobs", mock_save)
    monkeypatch.setattr(main_module, "deactivate_stale_jobs", mock_deactivate)
    monkeypatch.setattr(main_module, "cleanup_expired_jobs", mock_cleanup)
    monkeypatch.setattr(main_module, "FilterEngine", lambda: mock_filter_engine)

    with caplog.at_level(logging.WARNING):
        main_module.scrape_cycle(scrapers=[scraper])

    assert scraper.last_scrape_complete is False
    mock_save.assert_called_once()
    saved_source_id, saved_jobs = mock_save.call_args.args
    assert saved_source_id == 12
    assert [job.external_id for job in saved_jobs] == ["WHC-72001"]
    mock_deactivate.assert_not_called()
    assert any(".job-card" in rec.getMessage() for rec in caplog.records)
