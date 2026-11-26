import hashlib
import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, List
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from schemas import JobPostingCreate
from scrapers.base import BaseScraper
from services.normalizer import JobNormalizer

logger = logging.getLogger("JobNotifier.Scrapers.Whc")

TRUSTED_HOSTS: frozenset[str] = frozenset({"whc.hu", "www.whc.hu"})
MAX_DETAIL_FETCHES_PER_CYCLE = 40
MAX_DETAIL_FETCH_SECONDS: float | None = None
MAX_REDIRECTS = 5

# Kanonikus magyar városok tartalék listája, ha a landing oldal #filter-location mezője nem elérhető
FALLBACK_CANONICAL_CITIES: tuple[str, ...] = (
    "Budapest",
    "Győr",
    "Kecskemét",
    "Szombathely",
    "Debrecen",
    "Szeged",
    "Veresegyház",
    "Zalaegerszeg",
    "Székesfehérvár",
    "Göd",
    "Kiskunfélegyháza",
    "Lenti",
    "Nagykanizsa",
    "Pápa",
    "Sopron",
    "Tatabánya",
    "Törökbálint",
    "Veszprém",
    "Kaposvár",
    "Szentgotthárd",
    "Biatorbágy",
    "Bük",
    "Budakalász",
    "Keszthely",
    "Kisbér",
    "Letenye",
    "Miskolc",
    "Mosonmagyaróvár",
    "Nagykálló",
    "Nyíregyháza",
    "Paks",
    "Pécs",
    "Tápiószőlős",
    "Tiszafüred",
    "Újhartyán",
    "Vaskeresztes",
    "Vecsés",
    "Velence",
    "Algyő",
    "Alsónémedi",
    "Baja",
    "Balassagyarmat",
    "Balatonboglár",
    "Balatonfüred",
    "Balatonlelle",
    "Cegléd",
    "Csongrád",
    "Csopak",
    "Csorna",
    "Diósd",
    "Dorog",
    "Dunaföldvár",
    "Dunaharaszti",
    "Dunavarsány",
    "Eger",
    "Esztergom",
    "Gödöllő",
    "Győrújbarát",
    "Gyula",
    "Hajdúszoboszló",
    "Hódmezővásárhely",
    "Isaszeg",
    "Jászberény",
    "Kapuvár",
    "Karcag",
    "Kiskunhalas",
    "Kiskunmajsa",
    "Környe",
    "Komárom",
    "Komló",
    "Kunszentmiklós",
    "Marcali",
    "Mór",
    "Mohács",
    "Nagyhegyes",
    "Nyíradony",
    "Rábahidvég",
    "Sárvár",
    "Sellye",
    "Sóskút",
    "Szentendre",
    "Szigetszentmiklós",
    "Tata",
    "Töltéstava",
    "Tolna",
    "Túrkeve",
    "Üllő",
    "Zalacsány",
    "Zirc",
    "Zsámbék",
    "Békéscsaba",
    "Budaörs",
    "Dunaújváros",
    "Érd",
    "Salgótarján",
    "Siófok",
    "Szekszárd",
    "Szolnok",
)

STUDENT_JOB_PATH_RE = re.compile(
    r"^/(?:student/jobs|student-offers)/([a-z0-9][a-z0-9_-]*-(\d+))/?$",
    re.IGNORECASE,
)
WHC_REF_RE = re.compile(r"\b(WHC[A-Z0-9_-]*\d+)\b", re.IGNORECASE)
OPTION_COUNT_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")
LOCATION_AREA_SUFFIX_RE = re.compile(
    r"\s+(?:és\s+környéke|környéke|belvárosa|belváros)\b",
    re.IGNORECASE,
)
POSTAL_CODE_PREFIX_RE = re.compile(r"^\d{4}\s+")
COUNTY_RE = re.compile(r"\b(?:v[aá]rmegye|megye)\b", re.IGNORECASE)

# Buszjárat / ingázás sorok kizárása a részletoldal városfeloldásából
COMMUTER_LINE_RE = re.compile(
    r"\b(?:buszj[aá]rat|c[eé]ges\s+busz|bej[aá]r[aá]s|ing[aá]z[aá]s|[uú]tvonal)\w*",
    re.IGNORECASE,
)
EXPLICIT_LOCATION_LINE_RE = re.compile(
    r"(?:munkav[eé]gz[eé]s\s+helye|munkav[eé]gz[eé]si\s+hely|helysz[ií]n|munkahely|lok[aá]ci[oó]|v[aá]ros)\s*[:\-–]\s*(.+)",
    re.IGNORECASE,
)

# Köznapi magyar szavakkal vagy cég-/személynevekkel ütköző városnevek szabad szövegben
AMBIGUOUS_PROSE_CITIES: frozenset[str] = frozenset(
    {"lenti", "érd", "tata", "baja", "mór", "pápa", "üllő", "gyula", "tolna"}
)
ERD_VERB_AFTER_RE = re.compile(
    r"^\s+(?:el|be|meg|utol|fel|f[oö]l|le|ki|[aá]t|oda|ide|vissza|r[aá]|[oö]ssze|sz[eé]t)(?![^\W\d_])",
    re.IGNORECASE,
)
TATA_COMPANY_AFTER_RE = re.compile(
    r"^\s+(?:consultancy|motors|steel|communications|power|group)(?![^\W\d_])",
    re.IGNORECASE,
)
LENTI_COMMON_AFTER_RE = re.compile(
    r"^\s+(?:gomb|link|[uű]rlap|feladat|elv[aá]r[aá]s|felt[eé]tel|el[eé]rhet[oő]s[eé]g|"
    r"inform[aá]ci[oó]|adat|jelentkez[eé]s|poz[ií]ci[oó]|le[ií]r[aá]s|list[aá]|opci[oó]|"
    r"k[eé]rd[eé]s|pont|sor|mez[oő]|fel[uü]let|r[eé]szlet|telefonsz[aá]m|e-?mail|c[ií]m|"
    r"m[oó]d|id[oő]pont|beoszt[aá]s|b[eé]r|aj[aá]nlat|[aá]ll[aá]s|sz[aá]m|oldal)",
    re.IGNORECASE,
)
DEFINITE_ARTICLE_BEFORE_RE = re.compile(
    r"(?<![^\W\d_])az?\s+$",
    re.IGNORECASE,
)
POSTAL_CODE_BEFORE_RE = re.compile(r"(?<!\d)\d{4}\s+$")
LOCATION_CUE_BEFORE_RE = re.compile(
    r"(?:helysz[ií]n|munkav[eé]gz[eé]s(?:\s+helye)?|munkahely|lok[aá]ci[oó]|v[aá]ros|telephely)\s*[:\-–]?\s*$",
    re.IGNORECASE,
)
STRUCTURED_LOC_BEFORE_RE = re.compile(r"[-–—|/(]\s*$")
STRUCTURED_LOC_AFTER_RE = re.compile(
    r"^\s*(?:[-–—|/)]|,\s*(?:[A-ZÁÉÍÓÖŐÚÜŰ]|\d))"
)
LOCATION_MODIFIER_AFTER_RE = re.compile(
    r"^\s+(?:v[aá]ros|belv[aá]ros|k[oö]zpont|ter[uü]let|k[oö]rny[eé]k|[eé]s\s+k[oö]rny[eé]k|"
    r"telephely|ipari\s+park|gy[aá]r|[uü]zem|rakt[aá]r|irod[aá]|[uü]zlet|boltj?[aá]|kirendelts[eé]g)",
    re.IGNORECASE,
)
AMBIGUOUS_SLUG_EXCLUSIONS: dict[str, re.Pattern[str]] = {
    "érd": re.compile(
        r"(?:^|-)erd-(?:el|be|meg|utol|fel|fol|le|ki|at|oda|ide|vissza|ra|ossze|szet)(?:-|$)",
        re.IGNORECASE,
    ),
    "tata": re.compile(
        r"(?:^|-)tata-(?:consultancy|motors|steel|communications|power|group)(?:-|$)",
        re.IGNORECASE,
    ),
    "lenti": re.compile(
        r"(?:^|-)(?:a-lenti(?:-|$)|lenti-(?:gomb|link|urlap|feladat|elvaras|feltetel|"
        r"elerhetoseg|informacio|adat|jelentkezes|pozicio|leiras|lista|opcio|allas|ajanlat))",
        re.IGNORECASE,
    ),
}
NON_CITY_HINT_RE = re.compile(
    r"\b(?:"
    r"di[aá]kmunka|di[aá]k\s+munka|munka|suli|it|m[uű]szaki|"
    r"home[\s-]office|remote|t[aá]vmunka|orsz[aá]gos|"
    r"t[oö]bb\s+helysz[ií]n\w*|t[oö]bb\s+v[aá]ros\w*|"
    r"gyakornok\w*|poz[ií]ci[oó]\w*|[aá]ll[aá]s\w*|"
    r"k[oö]nnyed[eé]n|rugalmas\w*|b[eé]rez[eé]s\w*|"
    r"[uü]zlet\w*|bev[aá]s[aá]rl[oó]k[oö]zpont\w*|pl[aá]za\w*|"
    r"ipari\s+park\w*|irodah[aá]z\w*|iroda\w*|rakt[aá]r\w*|telephely\w*|"
    r"utca|[uú]t|k[oö]r[uú]t|s[eé]t[aá]ny|street|allee|[aá]rk[aá]d"
    r")\b",
    re.IGNORECASE,
)

# Explicit órabér-minták (4 jegyű magyar órabérek: 1000-9999 Ft)
_WAGE_AMOUNT = r"(?<!\d)(?:[1-9]\d{3}|[1-9][\s\xa0\.]\d{3})(?!\d)"
_WAGE_RANGE = rf"{_WAGE_AMOUNT}(?:\s*(?:ft(?:-t[oó]l)?)?\s*[-–—]\s*{_WAGE_AMOUNT})?"

WAGE_HOURLY_PATTERN = re.compile(
    rf"(?:(?:br\.?|brutt[oó]|net\.?|nett[oó]):?\s+)?"
    rf"{_WAGE_RANGE}\s*(?:ft|forint)\s*/\s*(?:[oó]ra|[oó]r[aá][a-z\u00c0-\u017f]*|[oó]|h)\b",
    re.IGNORECASE,
)
WAGE_LABELLED_PATTERN = re.compile(
    rf"(?:(?:br\.?|brutt[oó]|net\.?|nett[oó])\s+)?"
    rf"(?:[oó]rab[eé]r|[oó]r[aá]nk[eé]nti\s+b[eé]r(?:ez[eé]s)?)"
    rf"[^0-9]{{0,30}}"
    rf"{_WAGE_RANGE}\s*(?:ft|forint)\b"
    rf"(?!\s*/\s*(?:h[oó]|nap|h[eé]t|m[uű]szak|alkalom))",
    re.IGNORECASE,
)
NON_HOURLY_WAGE_CONTEXT_RE = re.compile(
    r"(?:/\s*(?:h[oó](?:nap)?|nap|h[eé]t|m[uű]szak|alkalom)\b|"
    r"\b(?:havi|havonta|napi|naponta|heti|hetente)\s+(?:b[eé]r|fizet[eé]s|juttat[aá]s|\d))",
    re.IGNORECASE,
)

WAGE_PRIORITY_HEADINGS: tuple[str, ...] = (
    "amit kínálunk",
    "kínálunk",
    "bérezés",
    "juttatások",
    "bér",
    "ajánlatunk",
)

# Tagadó távmunka-fordulatok eltávolítása a JobNormalizer.detect_remote() előtt
NEGATED_REMOTE_RE = re.compile(
    r"(?:"
    r"\b(?:nincs(?:en)?|nem\s+(?:lehets[eé]ges|el[eé]rhet[oő]|biztos[ií]tott|t[aá]mogatott|megoldhat[oó]|v[eé]gezhet[oő]))"
    r"\s+(?:a\s+)?(?:home[\s-]office|t[aá]vmunka|remote|otthonr[oó]l|otthoni\s+munka|online\s+v[eé]gezhet[oő])(?:\s+lehet[oő]s[eé]g)?|"
    r"\b(?:home[\s-]office|t[aá]vmunka|remote|otthoni\s+munka)"
    r"(?:\s+(?:lehet[oő]s[eé]g|munkav[eé]gz[eé]s))?"
    r"\s+(?:nincs(?:en)?|n[eé]lk[uü]l|nem\s+(?:lehets[eé]ges|el[eé]rhet[oő]|biztos[ií]tott|t[aá]mogatott|megoldhat[oó]|opci[oó]|jellemz[oő]))|"
    r"\bnem\s+v[eé]gezhet[oő]\s+otthonr[oó]l|"
    r"\bno\s+(?:home[\s-]office|remote)"
    r")\b",
    re.IGNORECASE,
)

GENERIC_CATEGORY_TAGS: frozenset[str] = frozenset(
    {
        "diákmunka",
        "diák munka",
        "diák",
        "alkalmi munka",
        "hosszútávú",
        "hosszútávú diákmunka",
        "hosszútávú lehetőség",
        "rugalmas munkaidő",
        "rugalmas beosztás",
        "azonnali kezdés",
        "kiemelkedő bér",
        "kiemelkedő bérezés",
        "jól fizető",
        "home office",
        "home-office",
        "távmunka",
        "remote",
        "hétvégi munka",
        "hétvégi munkavégzés",
        "hétvége",
        "délután",
        "délelőtt",
        "suli mellett",
        "iskola melletti munkavégzés",
        "nyári munka",
        "nyári szünet",
        "egyetem",
        "egyetemista",
        "barátokkal",
        "heti 1-3 nap",
        "18 éves kor felett",
        "egészségügyi kiskönyv",
        "szabadság",
        "karácsony",
        "gyakornoki",
        "gyakornok",
        "gyakornoki diákmunka",
        "szakmai gyakorlat",
    }
)


def _normalize_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _fold_ascii(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _deduplicate_preserving_order(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = _normalize_whitespace(item)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            result.append(cleaned)
    return tuple(result)


@dataclass(frozen=True)
class _CardSummary:
    offer_id: str
    url: str
    title: str
    raw_location: str
    lead: str
    tags: tuple[str, ...]
    whc_ref: str | None


@dataclass(frozen=True)
class _DetailData:
    title: str | None
    raw_location: str | None
    lead: str | None
    tags: tuple[str, ...]
    whc_ref: str | None
    canonical_url: str | None
    sections: tuple[tuple[str, tuple[str, ...]], ...]
    raw_wage: str | None
    wage_min: int | None
    wage_max: int | None
    detail_enriched: bool


@dataclass(frozen=True)
class _CacheEntry:
    cache_key: tuple[str | None, str]
    detail: _DetailData
    expires_at: float


@dataclass(frozen=True)
class _CityMatcher:
    canonical: str
    folded_lower: str
    text_pattern: re.Pattern[str]
    prose_pattern: re.Pattern[str]
    slug_pattern: re.Pattern[str]
    is_ambiguous: bool


class WhcScraper(BaseScraper):
    source_code = "whc"
    source_name = "WHC Student"
    base_url = "https://whc.hu"
    jobs_url = "https://whc.hu/student/allasok"
    ajax_url = "https://whc.hu/"
    sitemap_url = "https://whc.hu/sitemap_jobs.xml"
    max_pages = 100
    max_redirects = MAX_REDIRECTS
    request_delay_seconds = 0.2
    detail_cache_ttl_seconds = 6 * 3600
    detail_cache_jitter_seconds = 3600
    detail_error_retry_seconds = 600
    max_cache_entries = 1000
    MAX_DETAIL_FETCHES_PER_CYCLE = MAX_DETAIL_FETCHES_PER_CYCLE
    MAX_DETAIL_FETCH_SECONDS = MAX_DETAIL_FETCH_SECONDS

    def __init__(
        self,
        timeout: float = 20.0,
        max_detail_fetches_per_cycle: int | None = None,
        max_detail_fetch_seconds: float | None = None,
    ):
        super().__init__(timeout=timeout)
        self._detail_cache: dict[str, _CacheEntry] = {}
        if max_detail_fetches_per_cycle is not None:
            self.MAX_DETAIL_FETCHES_PER_CYCLE = max_detail_fetches_per_cycle
        if max_detail_fetch_seconds is not None:
            self.MAX_DETAIL_FETCH_SECONDS = max_detail_fetch_seconds

    def get_http_client(self) -> httpx.Client:
        return httpx.Client(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=False,
        )

    @classmethod
    def _validate_whc_url(cls, url: str) -> str:
        """Kizárólag HTTPS protokollú, whc.hu / www.whc.hu (443) URL-eket engedélyez."""
        cleaned = (url or "").strip()
        if not cleaned:
            raise ValueError("Üres WHC URL.")
        parts = urlsplit(cleaned)
        try:
            port = parts.port
        except ValueError as exc:
            raise ValueError(f"Érvénytelen port a WHC URL-ben: {cleaned}") from exc

        if (
            parts.scheme != "https"
            or parts.hostname not in TRUSTED_HOSTS
            or port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
        ):
            raise ValueError(f"Nem megbízható WHC URL elutasítva: {cleaned}")
        return cleaned

    def _get_validated(
        self,
        client: httpx.Client,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        """
        Ellenőrzött HTTP GET kérés redirect-validálással:
        minden 3xx ugrás előtt ellenőrzi a Location cél URL-jét (séma, host, port),
        így nem megbízható hostra egyáltalán nem indul HTTP kérés.
        """
        request_kwargs = dict(kwargs)
        request_kwargs.pop("follow_redirects", None)
        current_url = self._validate_whc_url(url)

        for redirect_count in range(self.max_redirects + 1):
            response = client.get(current_url, follow_redirects=False, **request_kwargs)
            if response.status_code not in (301, 302, 303, 307, 308):
                response_url = getattr(response, "url", None)
                if isinstance(response_url, (str, httpx.URL)):
                    self._validate_whc_url(str(response_url))
                return response

            location = response.headers.get("location")
            if not location:
                return response

            next_url = urljoin(current_url, location.strip())
            current_url = self._validate_whc_url(next_url)
            if redirect_count >= self.max_redirects:
                raise ValueError(
                    f"Túl sok WHC átirányítás (>{self.max_redirects}): {url}"
                )
            request_kwargs.pop("params", None)

        raise ValueError(f"Túl sok WHC átirányítás (>{self.max_redirects}): {url}")

    @classmethod
    def _normalize_student_job_url(cls, raw_href: str) -> tuple[str, str, str] | None:
        """
        Normalizálja a /student/jobs/<slug>-<id> és /student-offers/<slug>-<id> linkeket.
        Visszatér: (offer_id, slug_with_id, stabil_url) vagy None, ha nem student álláslink.
        Nem megbízható host/séma/port esetén ValueError-t dob.
        """
        href = (raw_href or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            return None

        resolved = urljoin(cls.base_url, href)
        cls._validate_whc_url(resolved)
        parts = urlsplit(resolved)
        match = STUDENT_JOB_PATH_RE.match(parts.path)
        if not match:
            return None

        slug_with_id = match.group(1)
        offer_id = match.group(2)
        normalized_url = f"{cls.base_url}/student/jobs/{slug_with_id}"
        return offer_id, slug_with_id, normalized_url

    @staticmethod
    def _extract_whc_ref(container: Tag) -> str | None:
        for span in container.select(".meta-category-info span"):
            text = _normalize_whitespace(span.get_text(" ", strip=True))
            match = WHC_REF_RE.search(text)
            if match:
                return match.group(1).upper()
        return None

    @classmethod
    def _parse_card(cls, card: Tag) -> _CardSummary | None:
        """Kinyeri egy .job-card vagy .featured-job-card összefoglaló adatait."""
        link_elem = card.select_one("h3 a[href], h2 a[href]")
        title_text = ""

        if link_elem is not None:
            title_text = _normalize_whitespace(link_elem.get_text(" ", strip=True))
        else:
            stretched = card.select_one("a.stretched-link[href]")
            if stretched is not None:
                link_elem = stretched
                heading = stretched.find(["h2", "h3", "h4"]) or card.select_one("h2, h3, h4")
                candidate_title = _normalize_whitespace(
                    (heading or stretched).get_text(" ", strip=True)
                )
                if candidate_title.lower() not in ("részletek", "tovább", "jelentkezem"):
                    title_text = candidate_title

        parsed_link: tuple[str, str, str] | None = None
        candidate_hrefs: list[str] = []
        if link_elem is not None and link_elem.get("href"):
            primary_href = str(link_elem["href"]).strip()
            if primary_href:
                candidate_hrefs.append(primary_href)
            parsed_link = cls._normalize_student_job_url(primary_href)

        if parsed_link is None:
            for candidate in card.select("a[href]"):
                href_val = str(candidate.get("href") or "").strip()
                if "job_filters_keywords" in href_val:
                    continue
                if href_val and href_val not in candidate_hrefs:
                    candidate_hrefs.append(href_val)
                parsed_candidate = cls._normalize_student_job_url(href_val)
                if parsed_candidate is not None:
                    parsed_link = parsed_candidate
                    if not title_text:
                        heading = card.select_one("h2, h3, h4")
                        if heading is not None:
                            title_text = _normalize_whitespace(heading.get_text(" ", strip=True))
                        else:
                            cand_text = _normalize_whitespace(candidate.get_text(" ", strip=True))
                            if cand_text.lower() != "részletek":
                                title_text = cand_text
                    break

        if parsed_link is None:
            relevant_href = next(
                (
                    href
                    for href in candidate_hrefs
                    if "/student/jobs/" in href or "/student-offers/" in href
                ),
                candidate_hrefs[0] if candidate_hrefs else "<hiányzó href>",
            )
            slug_part = urlsplit(relevant_href).path.rstrip("/").rsplit("/", 1)[-1]
            logger.warning(
                "WHC kártya kihagyva nem illeszkedő vagy ékezetes slug miatt "
                "(href=%s, slug=%s, title=%s).",
                relevant_href,
                slug_part or "<nincs>",
                title_text or "<nincs>",
            )
            return None

        offer_id, slug_with_id, normalized_url = parsed_link

        if not title_text:
            slug_without_id = re.sub(r"-\d+$", "", slug_with_id)
            title_text = slug_without_id.replace("-", " ").strip().capitalize() or f"WHC diákmunka {offer_id}"

        loc_elem = card.select_one(".meta-location")
        raw_location = _normalize_whitespace(loc_elem.get_text(" ", strip=True)) if loc_elem else ""

        info_container = card.select_one(".info") or card
        lead_parts: list[str] = []
        for p_elem in info_container.find_all("p"):
            if p_elem.find_parent(class_="meta-category-info") is not None:
                continue
            p_text = _normalize_whitespace(p_elem.get_text(" ", strip=True))
            if p_text:
                lead_parts.append(p_text)
        lead = " ".join(_deduplicate_preserving_order(lead_parts))

        tag_elements = card.select('.meta-category-info a[data-type="tag"]')
        if not tag_elements:
            tag_elements = card.select(".meta-category-info a")
        tags = _deduplicate_preserving_order(
            [a.get_text(" ", strip=True) for a in tag_elements]
        )

        whc_ref = cls._extract_whc_ref(card)

        return _CardSummary(
            offer_id=offer_id,
            url=normalized_url,
            title=title_text,
            raw_location=raw_location,
            lead=lead,
            tags=tags,
            whc_ref=whc_ref,
        )

    @staticmethod
    def _compute_card_signature(card: _CardSummary) -> str:
        payload = json.dumps(
            [card.title, card.raw_location, card.lead, list(card.tags), card.whc_ref],
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _fetch_landing_context(
        self, client: httpx.Client
    ) -> tuple[tuple[str, ...], list[_CardSummary]]:
        """Lekéri a /student/allasok oldalt a kanonikus városlistáért és kiemelt kártyákért."""
        try:
            response = self._get_validated(client, self.jobs_url)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "lxml")

            cities: list[str] = []
            for option in soup.select("select#filter-location option[value]"):
                val = str(option.get("value") or "").strip()
                if not val:
                    continue
                raw_label = _normalize_whitespace(option.get_text(" ", strip=True))
                city_name = OPTION_COUNT_SUFFIX_RE.sub("", raw_label).strip()
                if city_name:
                    cities.append(city_name)

            canonical_cities = _deduplicate_preserving_order(cities)
            if not canonical_cities:
                logger.warning(
                    "A WHC landing oldal nem tartalmazott városokat (#filter-location), tartalék lista használata."
                )
                canonical_cities = FALLBACK_CANONICAL_CITIES

            featured_cards: list[_CardSummary] = []
            for card_el in soup.select(".featured-job-card"):
                try:
                    parsed = self._parse_card(card_el)
                    if parsed is not None:
                        featured_cards.append(parsed)
                except Exception as exc:
                    logger.warning("Hiba egy kiemelt WHC kártya feldolgozásakor: %s", exc)

            return canonical_cities, featured_cards
        except Exception as exc:
            logger.warning(
                "A WHC landing oldal nem olvasható (%s), tartalék városlista használata: %s",
                self.jobs_url,
                exc,
            )
            return FALLBACK_CANONICAL_CITIES, []

    def _fetch_sitemap_lastmods(self, client: httpx.Client) -> dict[str, str]:
        """Lekéri a sitemap_jobs.xml térképet a student állások {offer_id: lastmod} indexéhez."""
        lastmods: dict[str, str] = {}
        try:
            response = self._get_validated(client, self.sitemap_url)
            response.raise_for_status()
            root = ET.fromstring(response.text)
            for elem in root.iter():
                if not (elem.tag == "url" or elem.tag.endswith("}url")):
                    continue
                loc_text = ""
                lastmod_text = ""
                for child in elem:
                    if child.tag == "loc" or child.tag.endswith("}loc"):
                        loc_text = (child.text or "").strip()
                    elif child.tag == "lastmod" or child.tag.endswith("}lastmod"):
                        lastmod_text = (child.text or "").strip()
                if not loc_text or not lastmod_text:
                    continue
                try:
                    parsed = self._normalize_student_job_url(loc_text)
                except ValueError:
                    continue
                if parsed is not None:
                    offer_id = parsed[0]
                    lastmods[offer_id] = lastmod_text
        except Exception as exc:
            logger.warning(
                "A WHC sitemap nem feldolgozható (%s), lastmod index kihagyva: %s",
                self.sitemap_url,
                exc,
            )
            return {}
        return lastmods

    def _fetch_listing_cards(self, client: httpx.Client) -> tuple[list[_CardSummary], bool]:
        """
        Bejárja a Recru_Ajax diákmunka lapokat ciklus- és korlátvédelemmel.
        Visszatér: (kártyák_listája, teljes_bejárás_sikerült_e).
        Az 1. oldalon üres, hibás szerkezetű vagy nem feldolgozható válasz esetén
        kivételt dob (nem esik vissza csendben a nyitóoldali kiemelt kártyákra).
        """
        cards: list[_CardSummary] = []
        seen_ids: set[str] = set()
        seen_page_signatures: set[tuple[str, ...]] = set()
        ajax_headers = {"X-Requested-With": "XMLHttpRequest"}
        listing_complete = False
        had_card_errors = False

        for page in range(1, self.max_pages + 1):
            if page > 1 and self.request_delay_seconds > 0:
                time.sleep(self.request_delay_seconds)

            page_url = (
                f"{self.ajax_url}?block=Recru_Ajax&ajax=1"
                f"&page={page}&recru_type=student&lang="
            )
            response = self._get_validated(client, page_url, headers=ajax_headers)
            response.raise_for_status()

            body = response.text or ""
            stripped_body = body.strip()
            if not stripped_body:
                if page == 1:
                    raise ValueError("A WHC AJAX-lista üres választ adott az 1. oldalon.")
                listing_complete = True
                break

            if stripped_body.startswith(("{", "[")):
                raise ValueError(
                    f"A WHC AJAX-lista váratlan nem-HTML/JSON választ adott ({page}. oldal)."
                )

            soup = BeautifulSoup(body, "lxml")
            card_elements = soup.select(".job-card")
            if not card_elements:
                if page == 1:
                    raise ValueError(
                        "A WHC AJAX-lista nem tartalmaz feldolgozható .job-card elemeket az 1. oldalon."
                    )
                logger.warning(
                    "A WHC AJAX-lista %s. oldala nem üres választ adott, de nem tartalmaz .job-card elemeket; "
                    "lapozás megszakítása.",
                    page,
                )
                break

            parsed_page_cards: list[_CardSummary] = []
            for card_el in card_elements:
                try:
                    parsed = self._parse_card(card_el)
                    if parsed is not None:
                        parsed_page_cards.append(parsed)
                    else:
                        had_card_errors = True
                except Exception as exc:
                    had_card_errors = True
                    logger.warning(
                        "Hiba egy WHC lista-kártya feldolgozásakor (%s. oldal): %s",
                        page,
                        exc,
                    )

            if not parsed_page_cards:
                if page == 1:
                    raise ValueError(
                        "A WHC AJAX-lista 1. oldalán egyetlen hirdetéskártya sem volt feldolgozható."
                    )
                logger.warning(
                    "A WHC %s. oldalán nem volt feldolgozható hirdetéskártya, lapozás megszakítása.",
                    page,
                )
                break

            page_signature = tuple(card.offer_id for card in parsed_page_cards)
            if page_signature in seen_page_signatures:
                logger.warning(
                    "A WHC lapozása ismétlődő oldal-szignatúrára jutott (%s. oldal), leállás.",
                    page,
                )
                break
            seen_page_signatures.add(page_signature)

            new_on_page = 0
            for card in parsed_page_cards:
                if card.offer_id not in seen_ids:
                    seen_ids.add(card.offer_id)
                    cards.append(card)
                    new_on_page += 1

            if page > 1 and new_on_page == 0:
                logger.warning(
                    "A WHC %s. oldalán nem volt új hirdetés, lapozás lezárása.",
                    page,
                )
                break
        else:
            logger.warning(
                "A WHC lapozása elérte a maximális oldalszámot (%s oldal).",
                self.max_pages,
            )

        return cards, listing_complete and not had_card_errors

    def _compute_detail_ttl(self, offer_id: str) -> float:
        jitter = 0
        if self.detail_cache_jitter_seconds > 0:
            try:
                jitter = int(offer_id) % self.detail_cache_jitter_seconds
            except ValueError:
                jitter = (
                    int(hashlib.sha256(offer_id.encode("utf-8")).hexdigest()[:8], 16)
                    % self.detail_cache_jitter_seconds
                )
        return float(self.detail_cache_ttl_seconds + jitter)

    def _store_cache_entry(self, offer_id: str, entry: _CacheEntry, now: float) -> None:
        if offer_id not in self._detail_cache and len(self._detail_cache) >= self.max_cache_entries:
            # Előbb a lejárt bejegyzéseket távolítjuk el, majd a leghamarabb lejárót
            expired_keys = [k for k, v in self._detail_cache.items() if now >= v.expires_at]
            for key in expired_keys:
                del self._detail_cache[key]
            while len(self._detail_cache) >= self.max_cache_entries and self._detail_cache:
                oldest_key = min(
                    self._detail_cache,
                    key=lambda k: self._detail_cache[k].expires_at,
                )
                del self._detail_cache[oldest_key]
        self._detail_cache[offer_id] = entry

    @staticmethod
    def _make_fallback_detail() -> _DetailData:
        return _DetailData(
            title=None,
            raw_location=None,
            lead=None,
            tags=(),
            whc_ref=None,
            canonical_url=None,
            sections=(),
            raw_wage=None,
            wage_min=None,
            wage_max=None,
            detail_enriched=False,
        )

    def _get_cached_detail(
        self,
        card: _CardSummary,
        lastmod: str | None,
        now: float,
    ) -> _DetailData | None:
        card_sig = self._compute_card_signature(card)
        cache_key = (lastmod, card_sig)
        cached = self._detail_cache.get(card.offer_id)
        if cached is not None and cached.cache_key == cache_key and now < cached.expires_at:
            return cached.detail
        return None

    def _get_or_fetch_detail(
        self,
        client: httpx.Client,
        card: _CardSummary,
        lastmod: str | None,
        now: float,
    ) -> _DetailData | None:
        """
        Részletoldal lekérése példányszintű TTL-cache-sel.
        HTTP 404/410 esetén None-t ad vissza (lejárt hirdetés kihagyása).
        Egyéb hibánál részletadat nélküli tartalék _DetailData objektumot ad vissza rövid retry TTL-lel.
        """
        card_sig = self._compute_card_signature(card)
        cache_key = (lastmod, card_sig)
        cached = self._detail_cache.get(card.offer_id)
        if cached is not None and cached.cache_key == cache_key and now < cached.expires_at:
            return cached.detail

        fallback = self._make_fallback_detail()

        try:
            self._validate_whc_url(card.url)
        except ValueError as exc:
            logger.warning("Érvénytelen WHC részletoldal URL kihagyva (%s): %s", card.url, exc)
            self._store_cache_entry(
                card.offer_id,
                _CacheEntry(
                    cache_key=cache_key,
                    detail=fallback,
                    expires_at=now + self.detail_error_retry_seconds,
                ),
                now,
            )
            return fallback

        if self.request_delay_seconds > 0:
            time.sleep(self.request_delay_seconds)

        try:
            response = self._get_validated(client, card.url)
            if response.status_code in (404, 410):
                logger.info(
                    "WHC hirdetés már nem elérhető (HTTP %s), kihagyás: %s",
                    response.status_code,
                    card.url,
                )
                self._detail_cache.pop(card.offer_id, None)
                return None
            response.raise_for_status()
            detail = self._parse_detail_html(response.text)
            ttl = (
                self._compute_detail_ttl(card.offer_id)
                if detail.detail_enriched
                else float(self.detail_error_retry_seconds)
            )
            self._store_cache_entry(
                card.offer_id,
                _CacheEntry(cache_key=cache_key, detail=detail, expires_at=now + ttl),
                now,
            )
            return detail
        except Exception as exc:
            logger.warning(
                "Hiba a WHC részletoldal feldolgozásakor (%s), kártyaadatok használata: %s",
                card.url,
                exc,
            )
            self._store_cache_entry(
                card.offer_id,
                _CacheEntry(
                    cache_key=cache_key,
                    detail=fallback,
                    expires_at=now + self.detail_error_retry_seconds,
                ),
                now,
            )
            return fallback

    @classmethod
    def _parse_detail_html(cls, html_text: str) -> _DetailData:
        """
        Részletoldal kinyerése szigorúan a section.job-details-section tartományon belül.
        A section.job-related-section ("Hasonló ajánlatok") blokkot soha nem olvassa be.
        """
        soup = BeautifulSoup(html_text or "", "lxml")

        canonical_url: str | None = None
        canonical_link = soup.find(
            "link",
            rel=lambda val: bool(val)
            and "canonical"
            in ([v.lower() for v in val] if isinstance(val, list) else str(val).lower().split()),
        )
        if canonical_link is not None and canonical_link.get("href"):
            try:
                resolved_canonical = urljoin(cls.base_url, str(canonical_link["href"]).strip())
                canonical_url = cls._validate_whc_url(resolved_canonical)
            except ValueError:
                canonical_url = None

        details_section = soup.select_one("section.job-details-section")
        if details_section is None:
            return _DetailData(
                title=None,
                raw_location=None,
                lead=None,
                tags=(),
                whc_ref=None,
                canonical_url=canonical_url,
                sections=(),
                raw_wage=None,
                wage_min=None,
                wage_max=None,
                detail_enriched=False,
            )

        head_card = details_section.select_one(".job-head-card") or details_section

        h1 = head_card.select_one("h1")
        title = _normalize_whitespace(h1.get_text(" ", strip=True)) if h1 else None
        title = title or None

        loc_elem = head_card.select_one(".meta-location")
        raw_location = _normalize_whitespace(loc_elem.get_text(" ", strip=True)) if loc_elem else None
        raw_location = raw_location or None

        head_info = head_card.select_one(".info") or head_card
        lead_paragraphs: list[str] = []
        for p_elem in head_info.find_all("p"):
            if p_elem.find_parent(class_="meta-category-info") is not None:
                continue
            if p_elem.find_parent(class_="meta-location") is not None:
                continue
            p_text = _normalize_whitespace(p_elem.get_text(" ", strip=True))
            if p_text:
                lead_paragraphs.append(p_text)
        lead = " ".join(_deduplicate_preserving_order(lead_paragraphs)) or None

        tags = _deduplicate_preserving_order(
            [a.get_text(" ", strip=True) for a in head_card.select(".meta-category-info a")]
        )
        whc_ref = cls._extract_whc_ref(head_card)

        sections_list: list[tuple[str, tuple[str, ...]]] = []
        job_info = details_section.select_one(".job-info")
        if job_info is not None:
            headings = job_info.find_all(["h2", "h3"])
            if headings:
                for heading in headings:
                    heading_text = _normalize_whitespace(heading.get_text(" ", strip=True))
                    if not heading_text:
                        continue
                    items: list[str] = []
                    for sibling in heading.find_next_siblings():
                        if not isinstance(sibling, Tag):
                            continue
                        if sibling.name in ("h2", "h3"):
                            break
                        if sibling.name == "a" and (
                            "btn" in (sibling.get("class") or [])
                            or "jelentkez" in sibling.get_text(" ", strip=True).lower()
                        ):
                            continue
                        if sibling.name in ("ul", "ol"):
                            for li in sibling.find_all("li"):
                                li_text = _normalize_whitespace(li.get_text(" ", strip=True))
                                if li_text:
                                    items.append(li_text)
                        else:
                            nested_nodes = sibling.find_all(["li", "p"])
                            if nested_nodes:
                                for node in nested_nodes:
                                    node_text = _normalize_whitespace(node.get_text(" ", strip=True))
                                    if node_text:
                                        items.append(node_text)
                            else:
                                sib_text = _normalize_whitespace(sibling.get_text(" ", strip=True))
                                if sib_text:
                                    items.append(sib_text)
                    if items:
                        sections_list.append((heading_text, _deduplicate_preserving_order(items)))
            else:
                fallback_items: list[str] = []
                for node in job_info.find_all(["li", "p"]):
                    node_text = _normalize_whitespace(node.get_text(" ", strip=True))
                    if node_text:
                        fallback_items.append(node_text)
                if fallback_items:
                    sections_list.append(("", _deduplicate_preserving_order(fallback_items)))

        sections = tuple(sections_list)
        raw_wage, wage_min, wage_max = cls._extract_wage(
            sections,
            fallback_texts=(lead,) if lead else (),
        )

        return _DetailData(
            title=title,
            raw_location=raw_location,
            lead=lead,
            tags=tags,
            whc_ref=whc_ref,
            canonical_url=canonical_url,
            sections=sections,
            raw_wage=raw_wage,
            wage_min=wage_min,
            wage_max=wage_max,
            detail_enriched=True,
        )

    @classmethod
    def _extract_wage_from_text(cls, text: str) -> tuple[str, int, int] | None:
        cleaned = _normalize_whitespace(text)
        if not cleaned:
            return None

        match = WAGE_HOURLY_PATTERN.search(cleaned)
        if match:
            candidate = _normalize_whitespace(match.group(0))[:150]
            wage_min, wage_max = JobNormalizer.parse_wage(candidate)
            if wage_min is not None and wage_max is not None:
                return candidate, wage_min, wage_max

        match = WAGE_LABELLED_PATTERN.search(cleaned)
        if match:
            matched_span = match.group(0)
            tail_window = cleaned[match.start() : min(len(cleaned), match.end() + 25)]
            if not NON_HOURLY_WAGE_CONTEXT_RE.search(tail_window):
                candidate = _normalize_whitespace(matched_span)[:150]
                wage_min, wage_max = JobNormalizer.parse_wage(candidate)
                if wage_min is not None and wage_max is not None:
                    return candidate, wage_min, wage_max

        return None

    @classmethod
    def _extract_wage(
        cls,
        sections: Mapping[str, Sequence[str]] | Sequence[tuple[str, Sequence[str]]],
        fallback_texts: Sequence[str] = (),
    ) -> tuple[str | None, int | None, int | None]:
        """
        Szigorú órabér-kinyerés: kizárólag explicit órabér-részstringet ad át
        a JobNormalizer.parse_wage() függvénynek.
        """
        section_pairs: list[tuple[str, Sequence[str]]] = (
            list(sections.items()) if isinstance(sections, Mapping) else list(sections)
        )

        priority_items: list[str] = []
        other_items: list[str] = []
        for heading, items in section_pairs:
            heading_lower = heading.lower()
            if any(key in heading_lower for key in WAGE_PRIORITY_HEADINGS):
                priority_items.extend(items)
            else:
                other_items.extend(items)

        for bucket in (priority_items, other_items, list(fallback_texts)):
            for text in bucket:
                if not text:
                    continue
                extracted = cls._extract_wage_from_text(text)
                if extracted is not None:
                    return extracted

        return None, None, None

    @classmethod
    def _build_city_matchers(
        cls, canonical_cities: Sequence[str]
    ) -> tuple[_CityMatcher, ...]:
        """Hossz szerint csökkenő sorrendű, szóhatáros magyar ragozott és slug város-minták."""
        unique_cities = _deduplicate_preserving_order(canonical_cities)
        sorted_cities = sorted(unique_cities, key=len, reverse=True)
        matchers: list[_CityMatcher] = []

        letter_left = r"(?<![^\W\d_])"
        letter_right = r"(?![^\W\d_])"
        no_county_ahead = r"(?!\s+(?i:v[aá]rmegy|megy))"

        for city in sorted_cities:
            lower_city = city.lower()
            is_ambiguous = lower_city in AMBIGUOUS_PROSE_CITIES
            cap_city = city[0].upper() + city[1:]

            if lower_city.endswith("a"):
                stem = re.escape(cap_city[:-1])
                if lower_city.endswith(("háza", "vára", "falva")):
                    text_core = rf"(?:{re.escape(cap_city)}|{stem}[aá](?:n|ban|ben|i)|{stem}i)"
                else:
                    text_core = rf"(?:{re.escape(cap_city)}|{stem}[aá](?:n|ban|ben)|{re.escape(cap_city)}i)"
            elif lower_city.endswith("e"):
                stem = re.escape(cap_city[:-1])
                text_core = rf"(?:{re.escape(cap_city)}|{stem}[eé](?:n|ben)|{re.escape(cap_city)}i)"
            else:
                escaped = re.escape(cap_city)
                text_core = rf"{escaped}(?:ban|ben|on|en|[oö]n|n|ott|ett|[oö]tt|tt|[aá]n|[eé]n|i)?"

            text_pattern = re.compile(
                rf"{letter_left}{text_core}{letter_right}{no_county_ahead}",
                re.IGNORECASE,
            )

            if is_ambiguous:
                prose_core = text_core
            else:
                upper_city = cap_city.upper()
                if lower_city.endswith("a"):
                    u_stem = re.escape(upper_city[:-1])
                    if lower_city.endswith(("háza", "vára", "falva")):
                        upper_core = rf"(?:{re.escape(upper_city)}|{u_stem}[AÁ](?:N|BAN|BEN|I)|{u_stem}I)"
                    else:
                        upper_core = rf"(?:{re.escape(upper_city)}|{u_stem}[AÁ](?:N|BAN|BEN)|{re.escape(upper_city)}I)"
                elif lower_city.endswith("e"):
                    u_stem = re.escape(upper_city[:-1])
                    upper_core = rf"(?:{re.escape(upper_city)}|{u_stem}[EÉ](?:N|BEN)|{re.escape(upper_city)}I)"
                else:
                    u_escaped = re.escape(upper_city)
                    upper_core = rf"{u_escaped}(?:BAN|BEN|ON|EN|[OÖ]N|N|OTT|ETT|[OÖ]TT|TT|[AÁ]N|[EÉ]N|I)?"
                prose_core = rf"(?:{text_core}|{upper_core})"

            prose_pattern = re.compile(
                rf"{letter_left}{prose_core}{letter_right}{no_county_ahead}"
            )

            folded = re.sub(r"[^a-z0-9]+", "-", _fold_ascii(city)).strip("-")
            if not folded:
                continue
            if folded.endswith("a"):
                f_stem = re.escape(folded[:-1])
                if folded.endswith(("haza", "vara", "falva")):
                    slug_core = rf"(?:{re.escape(folded)}|{f_stem}a(?:n|ban|ben|i)|{f_stem}i)"
                else:
                    slug_core = rf"(?:{re.escape(folded)}|{f_stem}a(?:n|ban|ben)|{re.escape(folded)}i)"
            elif folded.endswith("e"):
                f_stem = re.escape(folded[:-1])
                slug_core = rf"(?:{re.escape(folded)}|{f_stem}e(?:n|ben)|{re.escape(folded)}i)"
            else:
                f_escaped = re.escape(folded)
                slug_core = rf"{f_escaped}(?:ban|ben|on|en|n|ott|ett|tt|an|i)?"

            slug_pattern = re.compile(
                rf"(?:^|-){slug_core}(?!-(?:varmegy|megy))(?:-|$)",
                re.IGNORECASE,
            )

            matchers.append(
                _CityMatcher(
                    canonical=city,
                    folded_lower=folded,
                    text_pattern=text_pattern,
                    prose_pattern=prose_pattern,
                    slug_pattern=slug_pattern,
                    is_ambiguous=is_ambiguous,
                )
            )

        return tuple(matchers)

    @staticmethod
    def _clean_location_for_matching(raw_location: str) -> str:
        text = POSTAL_CODE_PREFIX_RE.sub("", _normalize_whitespace(raw_location))
        text = LOCATION_AREA_SUFFIX_RE.sub("", text)
        return _normalize_whitespace(text)

    @staticmethod
    def _match_canonical_in_text(
        text: str, city_matchers: Sequence[_CityMatcher]
    ) -> str | None:
        """Kis-/nagybetű-független illesztés explicit helyszín-mezőkhöz (.meta-location, Helyszín:)."""
        if not text:
            return None
        for matcher in city_matchers:
            if matcher.text_pattern.search(text):
                return matcher.canonical
        return None

    @staticmethod
    def _is_valid_ambiguous_prose_match(
        text: str,
        match: re.Match[str],
        canonical: str,
    ) -> bool:
        """
        Kiszűri a köznapi magyar szavakkal ütköző hamis találatokat (pl. 'Érd el',
        'Lenti linken', 'Tata Consultancy'), és csak ragozott vagy egyértelmű
        helyszín-kontextusban álló előfordulást fogad el.
        """
        matched = match.group(0)
        canonical_lower = canonical.lower()
        before = text[: match.start()]
        after = text[match.end() :]

        if canonical_lower == "érd" and matched.lower() == "érd":
            if ERD_VERB_AFTER_RE.match(after):
                return False
        elif canonical_lower == "tata":
            if TATA_COMPANY_AFTER_RE.match(after):
                return False
        elif canonical_lower == "lenti" and matched.lower() == "lenti":
            if LENTI_COMMON_AFTER_RE.match(after) or DEFINITE_ARTICLE_BEFORE_RE.search(before):
                return False

        # Ragozott nagybetűs alak (pl. Érden, Érdi, Tatán, Tatai, Lentiben) megbízható helyszín
        if matched.lower() != canonical_lower:
            return True

        # Ragozatlan alak esetén csak egyértelmű helyszín-kontextus fogadható el
        if text.strip() == matched:
            return True
        if POSTAL_CODE_BEFORE_RE.search(before):
            return True
        if LOCATION_CUE_BEFORE_RE.search(before):
            return True
        if STRUCTURED_LOC_BEFORE_RE.search(before) or STRUCTURED_LOC_AFTER_RE.match(after):
            return True
        if LOCATION_MODIFIER_AFTER_RE.match(after):
            return True
        return False

    @classmethod
    def _match_canonical_in_prose(
        cls, text: str, city_matchers: Sequence[_CityMatcher]
    ) -> str | None:
        """Nagy kezdőbetűhöz kötött, zajszűrt városfelismerés szabad szövegben (cím, lead, leírás)."""
        if not text:
            return None
        for matcher in city_matchers:
            for match in matcher.prose_pattern.finditer(text):
                if not matcher.is_ambiguous:
                    return matcher.canonical
                if cls._is_valid_ambiguous_prose_match(text, match, matcher.canonical):
                    return matcher.canonical
        return None

    @staticmethod
    def _match_canonical_in_slug(
        slug: str, city_matchers: Sequence[_CityMatcher]
    ) -> str | None:
        if not slug:
            return None
        folded_slug = re.sub(r"[^a-z0-9]+", "-", _fold_ascii(slug)).strip("-")
        for matcher in city_matchers:
            if not matcher.slug_pattern.search(folded_slug):
                continue
            exclusion = AMBIGUOUS_SLUG_EXCLUSIONS.get(matcher.canonical.lower())
            if exclusion is not None and exclusion.search(folded_slug):
                continue
            return matcher.canonical
        return None

    @staticmethod
    def _finalize_city(raw_city: str | None) -> str | None:
        cleaned = JobNormalizer.clean_city(raw_city)
        if not cleaned:
            return None
        return cleaned[:100]

    @classmethod
    def _resolve_city(
        cls,
        card: _CardSummary,
        detail: _DetailData | None,
        city_matchers: Sequence[_CityMatcher],
    ) -> tuple[str | None, str]:
        """5 lépcsős WHC városfeloldás JobNormalizer.clean_city() lezárással."""
        raw_locations = _deduplicate_preserving_order(
            [
                detail.raw_location if detail and detail.raw_location else "",
                card.raw_location,
            ]
        )

        # 1. lépcső: .meta-location kanonikus egyeztetés
        for raw_loc in raw_locations:
            cleaned_loc = cls._clean_location_for_matching(raw_loc)
            matched = cls._match_canonical_in_text(cleaned_loc, city_matchers)
            if matched:
                return cls._finalize_city(matched), "meta_location"

        # 2. lépcső: tagek pontos kanonikus egyeztetése
        merged_tags = _deduplicate_preserving_order(
            [*(detail.tags if detail else ()), *card.tags]
        )
        canonical_lookup = {matcher.canonical.lower(): matcher.canonical for matcher in city_matchers}
        for tag in merged_tags:
            normalized_tag = cls._clean_location_for_matching(tag).lower()
            if normalized_tag in canonical_lookup:
                return cls._finalize_city(canonical_lookup[normalized_tag]), "tag"

        # 3. lépcső: cím és URL slug egyeztetése (szabad szöveges, zajszűrt felismeréssel)
        title = (detail.title if detail and detail.title else None) or card.title
        matched = cls._match_canonical_in_prose(title, city_matchers)
        if matched:
            return cls._finalize_city(matched), "title"

        url_path = urlsplit(card.url).path.rstrip("/")
        slug_with_id = url_path.rsplit("/", 1)[-1] if "/" in url_path else url_path
        slug_only = re.sub(r"-\d+$", "", slug_with_id)
        matched = cls._match_canonical_in_slug(slug_only, city_matchers)
        if matched:
            return cls._finalize_city(matched), "slug"

        # 4. lépcső: részletoldal explicit helyszín sor -> lead -> .job-info (buszjárat sorok kizárásával)
        detail_lines: list[str] = []
        if detail and detail.sections:
            for _, items in detail.sections:
                detail_lines.extend(items)

        # 4a: Explicit "Munkavégzés helye:" / "Helyszín:" / "Lokáció:" sorok
        explicit_candidates = list(detail_lines)
        if detail and detail.lead:
            explicit_candidates.append(detail.lead)
        if card.lead and card.lead not in explicit_candidates:
            explicit_candidates.append(card.lead)
        for line in explicit_candidates:
            loc_match = EXPLICIT_LOCATION_LINE_RE.search(line)
            if not loc_match:
                continue
            clause = re.split(r"[\n.;!?]+", loc_match.group(1))[0]
            value_part = COMMUTER_LINE_RE.split(clause)[0]
            cleaned_val = cls._clean_location_for_matching(value_part)
            matched = cls._match_canonical_in_text(cleaned_val, city_matchers)
            if matched:
                return cls._finalize_city(matched), "detail_location"

        # 4b: .job-head-card lead és kártya lead (nagy kezdőbetűhöz kötött, zajszűrt egyeztetés)
        leads = _deduplicate_preserving_order(
            [detail.lead if detail and detail.lead else "", card.lead]
        )
        for lead_text in leads:
            for segment in re.split(r"[\n.;!?]+", lead_text):
                segment = segment.strip()
                if not segment or COMMUTER_LINE_RE.search(segment):
                    continue
                matched = cls._match_canonical_in_prose(segment, city_matchers)
                if matched:
                    return cls._finalize_city(matched), "detail_lead"

        # 4c: .job-info többi pontja (buszjárat / ingázás sorok kizárva, zajszűrt egyeztetés)
        for line in detail_lines:
            if COMMUTER_LINE_RE.search(line):
                continue
            matched = cls._match_canonical_in_prose(line, city_matchers)
            if matched:
                return cls._finalize_city(matched), "detail_body"

        # 5. lépcső: konzervatív, zajszűrt JobNormalizer.clean_city(raw_location) fallback
        for raw_loc in raw_locations:
            if "!" in raw_loc or "?" in raw_loc:
                continue
            if COUNTY_RE.search(raw_loc):
                continue
            candidate = cls._clean_location_for_matching(raw_loc)
            if not candidate or len(candidate) > 40 or len(candidate.split()) > 3:
                continue
            if NON_CITY_HINT_RE.search(candidate):
                continue
            cleaned_city = cls._finalize_city(candidate)
            if not cleaned_city or len(cleaned_city) < 2:
                continue
            if any(ch.isdigit() for ch in cleaned_city):
                continue
            if COUNTY_RE.search(cleaned_city) or NON_CITY_HINT_RE.search(cleaned_city):
                continue
            return cleaned_city, "fallback_clean_city"

        return None, "unresolved"

    @classmethod
    def _extract_category(
        cls,
        tags: Sequence[str],
        resolved_city: str | None,
        canonical_cities: frozenset[str] = frozenset(),
    ) -> str:
        """Kiválasztja az első nem-generikus, nem-város szakmai taget (vagy 'Diákmunka')."""
        resolved_lower = resolved_city.lower() if resolved_city else None
        canonical_lower = {c.lower() for c in canonical_cities}

        for tag in tags:
            cleaned = _normalize_whitespace(tag)
            if not cleaned:
                continue
            lower = cleaned.lower()
            if lower in GENERIC_CATEGORY_TAGS:
                continue
            if COUNTY_RE.search(lower):
                continue
            stripped_area = cls._clean_location_for_matching(cleaned).lower()
            if resolved_lower and (
                lower == resolved_lower
                or stripped_area == resolved_lower
                or lower.startswith(f"{resolved_lower} ")
            ):
                continue
            if lower in canonical_lower or stripped_area in canonical_lower:
                continue
            formatted = cleaned[0].upper() + cleaned[1:]
            return formatted[:100]

        return "Diákmunka"

    @classmethod
    def _build_description(
        cls, card: _CardSummary, detail: _DetailData | None
    ) -> str | None:
        """Lead + Feladatok kivonat + Címkék kulcsszavak (legfeljebb 1000 karakter)."""
        parts: list[str] = []

        lead = (detail.lead if detail and detail.lead else None) or card.lead
        if lead:
            parts.append(lead[:350])

        if detail and detail.sections:
            task_items: list[str] = []
            for heading, items in detail.sections:
                if "feladat" in heading.lower():
                    task_items.extend(items)
                    break
            if task_items:
                tasks_text = "; ".join(task_items)
                parts.append(f"Feladatok: {tasks_text}"[:480])
            elif not lead:
                first_heading, first_items = detail.sections[0]
                if first_items:
                    prefix = f"{first_heading}: " if first_heading else ""
                    parts.append(f"{prefix}{'; '.join(first_items)}"[:480])

        merged_tags = _deduplicate_preserving_order(
            [*(detail.tags if detail else ()), *card.tags]
        )
        if merged_tags:
            parts.append(f"Címkék: {', '.join(merged_tags)}")

        description = "\n".join(parts).strip()
        if not description:
            return None
        return description[:1000]

    @classmethod
    def _detect_remote(
        cls,
        title: str,
        raw_location: str,
        tags: Sequence[str],
        detail: _DetailData | None,
        card_lead: str = "",
    ) -> bool:
        """Tagadás-tudatos távmunka/home office detektálás a JobNormalizer.detect_remote()-tal."""
        clean_title = NEGATED_REMOTE_RE.sub(" ", title or "")
        clean_location = NEGATED_REMOTE_RE.sub(" ", raw_location or "")

        text_parts: list[str] = [NEGATED_REMOTE_RE.sub(" ", tag) for tag in tags if tag]
        if detail is not None:
            if detail.lead:
                text_parts.append(NEGATED_REMOTE_RE.sub(" ", detail.lead))
            elif card_lead:
                text_parts.append(NEGATED_REMOTE_RE.sub(" ", card_lead))
            for _, items in detail.sections:
                for item in items:
                    text_parts.append(NEGATED_REMOTE_RE.sub(" ", item))
        elif card_lead:
            text_parts.append(NEGATED_REMOTE_RE.sub(" ", card_lead))

        combined_description = " ".join(text_parts)
        return JobNormalizer.detect_remote(
            title=clean_title,
            city=clean_location,
            description=combined_description,
        )

    def _prune_cache(self, active_ids: set[str]) -> None:
        """Eltávolítja az eltűnt hirdetéseket és betartja a max_cache_entries felső korlátot."""
        for offer_id in list(self._detail_cache.keys()):
            if offer_id not in active_ids:
                del self._detail_cache[offer_id]

        if len(self._detail_cache) > self.max_cache_entries:
            overflow = len(self._detail_cache) - self.max_cache_entries
            evict_keys = sorted(
                self._detail_cache,
                key=lambda k: self._detail_cache[k].expires_at,
            )[:overflow]
            for key in evict_keys:
                del self._detail_cache[key]

    def fetch_jobs(self) -> List[JobPostingCreate]:
        """
        Összegyűjti a WHC Student hirdetéseit a teljes Recru_Ajax lista bejárásával,
        ciklusonként korlátozott részletoldal-gazdagítással (MAX_DETAIL_FETCHES_PER_CYCLE).

        `last_scrape_complete` értéke pontosan akkor True, ha a teljes AJAX listázás
        hiba, lapozási ciklus és max_pages csonkolás nélkül lefutott. Ha a részletoldal-
        lekérési keret elfogy, a hátralévő kártyák alapadatokkal kerülnek mentésre, így
        minden aktív hirdetés-azonosító megvan és `last_scrape_complete` True maradhat.
        """
        self.last_scrape_complete = False
        logger.info("WHC Student adatgyűjtés indítása: %s", self.jobs_url)
        jobs: List[JobPostingCreate] = []

        with self.get_http_client() as client:
            canonical_cities, featured_cards = self._fetch_landing_context(client)
            city_matchers = self._build_city_matchers(canonical_cities)
            canonical_city_set = frozenset(canonical_cities)

            sitemap_lastmods = self._fetch_sitemap_lastmods(client)
            listing_cards, listing_complete = self._fetch_listing_cards(client)

            seen_ids = {card.offer_id for card in listing_cards}
            for featured in featured_cards:
                if featured.offer_id not in seen_ids:
                    seen_ids.add(featured.offer_id)
                    listing_cards.append(featured)

            active_ids: set[str] = set()
            detail_fetches_used = 0
            deferred_detail_count = 0
            budget_warning_logged = False
            detail_phase_started = time.monotonic()
            max_detail_fetches = self.MAX_DETAIL_FETCHES_PER_CYCLE
            max_detail_seconds = self.MAX_DETAIL_FETCH_SECONDS

            for card in listing_cards:
                lastmod = sitemap_lastmods.get(card.offer_id)
                now = time.monotonic()
                cached_detail = self._get_cached_detail(card, lastmod, now)
                if cached_detail is not None:
                    detail: _DetailData | None = cached_detail
                else:
                    count_limit_hit = (
                        max_detail_fetches is not None
                        and detail_fetches_used >= max_detail_fetches
                    )
                    time_limit_hit = (
                        max_detail_seconds is not None
                        and (now - detail_phase_started) >= max_detail_seconds
                    )
                    if count_limit_hit or time_limit_hit:
                        deferred_detail_count += 1
                        if not budget_warning_logged:
                            logger.warning(
                                "A WHC részletoldal-lekérési keret elfogyott "
                                "(fetches=%s/%s, elapsed=%.1fs/%s); a hátralévő kártyák "
                                "alapadatokkal kerülnek mentésre.",
                                detail_fetches_used,
                                max_detail_fetches,
                                now - detail_phase_started,
                                max_detail_seconds,
                            )
                            budget_warning_logged = True
                        detail = self._make_fallback_detail()
                    else:
                        detail_fetches_used += 1
                        detail = self._get_or_fetch_detail(client, card, lastmod, now)

                if detail is None:
                    # HTTP 404/410: lejárt hirdetés kihagyása
                    continue

                active_ids.add(card.offer_id)

                title = ((detail.title or card.title) or f"WHC diákmunka {card.offer_id}")[:300]
                raw_location = detail.raw_location or card.raw_location
                merged_tags = _deduplicate_preserving_order([*detail.tags, *card.tags])
                whc_ref = detail.whc_ref or card.whc_ref

                city, city_source = self._resolve_city(card, detail, city_matchers)
                category = self._extract_category(
                    merged_tags,
                    city,
                    canonical_cities=canonical_city_set,
                )

                raw_wage = detail.raw_wage
                wage_min = detail.wage_min
                wage_max = detail.wage_max
                if raw_wage is None and card.lead:
                    raw_wage, wage_min, wage_max = self._extract_wage(
                        (), fallback_texts=(card.lead,)
                    )
                if raw_wage:
                    raw_wage = raw_wage[:150]

                description = self._build_description(card, detail)
                is_remote = self._detect_remote(
                    title,
                    raw_location,
                    merged_tags,
                    detail,
                    card_lead=card.lead,
                )

                raw_metadata: dict[str, Any] = {
                    "whc_ref": whc_ref,
                    "raw_location": raw_location or None,
                    "tags": list(merged_tags),
                    "lastmod": lastmod,
                    "canonical_url": detail.canonical_url,
                    "city_source": city_source,
                    "detail_enriched": detail.detail_enriched,
                }

                jobs.append(
                    JobPostingCreate(
                        source_code=self.source_code,
                        external_id=f"WHC-{card.offer_id}",
                        title=title,
                        category=category,
                        city=city,
                        is_remote=is_remote,
                        hourly_wage_min=wage_min,
                        hourly_wage_max=wage_max,
                        wage_raw_text=raw_wage,
                        description=description,
                        url=card.url,
                        raw_metadata=raw_metadata,
                        details_fetched=detail.detail_enriched,
                    )
                )

            if deferred_detail_count > 0:
                logger.info(
                    "WHC részletoldal-keret összegzés: %s részletoldal lekérve, %s kártya alapadatokkal mentve.",
                    detail_fetches_used,
                    deferred_detail_count,
                )

            self._prune_cache(active_ids)

        self.last_scrape_complete = listing_complete
        logger.info("WHC Student adatgyűjtés befejezve: %s db hirdetés kinyerve.", len(jobs))
        return jobs
