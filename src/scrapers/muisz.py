import logging
import re
import time
from typing import Any, List
import unicodedata
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bs4.element import (
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
    Script,
    Stylesheet,
    Tag,
    TemplateString,
)

from scrapers.base import BaseScraper
from schemas import JobPostingCreate
from services.normalizer import JobNormalizer

logger = logging.getLogger("JobNotifier.Scrapers.Muisz")


class MuiszScraper(BaseScraper):
    source_code = "muisz"
    source_name = "MŰISZ Iskolaszövetkezet"
    base_url = "https://muisz.hu"
    jobs_url = "https://muisz.hu/hu/diakmunkaink"
    max_pages = 25
    page_delay_seconds = 0.2

    _LIST_STRUCTURE_SELECTORS = (
        "app-job-list",
        "app-jobs-list",
        "app-job-search",
        "app-job-filter",
        "app-paginator",
        "app-pagination",
        "[class*='job-list']",
        "[class*='JobList']",
        "[class*='no-result']",
        "[class*='empty-list']",
        "[data-job-list]",
    )
    _EMPTY_RESULT_MARKERS = (
        "nincs talalat",
        "nem talalhato",
        "jelenleg nincs elerheto",
        "jelenleg nincs meghirdetett",
        "jelenleg nincs nyitott",
        "jelenleg nincs allas",
        "jelenleg nincs munka",
        "jelenleg nincs hirdetes",
        "nincs elerheto",
        "nincs megjelenitheto",
    )
    _EXCLUDED_EMPTY_STATE_TAGS = frozenset(
        {
            "form",
            "select",
            "option",
            "label",
            "nav",
            "header",
            "footer",
            "app-job-filter",
        }
    )
    _EXCLUDED_EMPTY_STATE_ATTR_KEYWORDS = (
        "filter",
        "szuro",
        "search",
        "kereso",
    )

    @staticmethod
    def _normalize_text(text: str) -> str:
        """Szöveg ékezetmentesített, kisbetűsített, összevont szóközű normalizálása."""
        if not text:
            return ""
        decomposed = unicodedata.normalize("NFKD", text)
        without_accents = "".join(
            ch for ch in decomposed if not unicodedata.combining(ch)
        )
        return re.sub(r"\s+", " ", without_accents).strip().casefold()

    @staticmethod
    def _is_excluded_empty_state_tag(tag: Tag) -> bool:
        if (tag.name or "").lower() in MuiszScraper._EXCLUDED_EMPTY_STATE_TAGS:
            return True
        for attr_name in ("id", "class"):
            attr_val = tag.get(attr_name)
            if isinstance(attr_val, str):
                raw_attr = attr_val
            elif isinstance(attr_val, (list, tuple)):
                raw_attr = " ".join(str(item) for item in attr_val)
            else:
                continue
            normalized_attr = MuiszScraper._normalize_text(raw_attr)
            if normalized_attr and any(
                keyword in normalized_attr
                for keyword in MuiszScraper._EXCLUDED_EMPTY_STATE_ATTR_KEYWORDS
            ):
                return True
        return False

    @staticmethod
    def _has_excluded_empty_state_ancestor(tag: Tag) -> bool:
        for parent in tag.parents:
            if isinstance(parent, Tag) and MuiszScraper._is_excluded_empty_state_tag(parent):
                return True
        return False

    @staticmethod
    def _extract_visible_list_text(root: BeautifulSoup | Tag) -> str:
        """Látható szöveg kinyerése szűrő-, űrlap- és navigációs elemek nélkül, DOM-mutáció nélkül."""
        if (
            BaseScraper._has_hidden_or_ignored_ancestor(root)
            or MuiszScraper._has_excluded_empty_state_ancestor(root)
        ):
            return ""

        parts: list[str] = []
        stack: list[Any] = [root]
        while stack:
            node = stack.pop()
            if isinstance(
                node,
                (
                    Comment,
                    Declaration,
                    Doctype,
                    ProcessingInstruction,
                    Script,
                    Stylesheet,
                    TemplateString,
                ),
            ):
                continue
            if isinstance(node, Tag):
                if (
                    BaseScraper._is_hidden_or_ignored_tag(node)
                    or MuiszScraper._is_excluded_empty_state_tag(node)
                ):
                    continue
                for child in reversed(list(node.children)):
                    stack.append(child)
            elif isinstance(node, NavigableString):
                chunk = str(node).strip()
                if chunk:
                    parts.append(chunk)

        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    @staticmethod
    def _normalize_visible_list_text(root: BeautifulSoup | Tag) -> str:
        """Szűrőmentes látható szöveg ékezetmentesített, kisbetűsített normalizálása."""
        return MuiszScraper._normalize_text(
            MuiszScraper._extract_visible_list_text(root)
        )

    @staticmethod
    def _has_explicit_empty_state(soup: BeautifulSoup) -> bool:
        if BaseScraper.has_maintenance_or_error_text(soup):
            return False
        visible_text = MuiszScraper._normalize_visible_list_text(soup)
        return any(
            marker in visible_text for marker in MuiszScraper._EMPTY_RESULT_MARKERS
        )

    @staticmethod
    def _has_expected_list_structure(soup: BeautifulSoup) -> bool:
        if BaseScraper.has_maintenance_or_error_text(soup):
            return False
        if any(
            soup.select_one(selector) is not None
            for selector in MuiszScraper._LIST_STRUCTURE_SELECTORS
        ):
            return True
        app_root = soup.find("app-root")
        if app_root is not None:
            if app_root.select_one(
                "a[href*='/hu/diakmunkaink?page='], [class*='pagination'], [class*='filter']"
            ):
                return True
            root_text = MuiszScraper._normalize_visible_list_text(app_root)
            if any(marker in root_text for marker in MuiszScraper._EMPTY_RESULT_MARKERS):
                return True
        return False

    def fetch_jobs(self) -> List[JobPostingCreate]:
        self.last_scrape_complete = False
        print(f"[SCRAPER] {self.source_name} bejárása indul: {self.jobs_url} ...")
        jobs: List[JobPostingCreate] = []
        seen_ids = set()
        completed = False
        had_errors = False

        with self.get_http_client() as client:
            for page in range(1, self.max_pages + 1):
                url = self.jobs_url if page == 1 else f"{self.jobs_url}?page={page}"
                try:
                    response = client.get(url)
                    if response.status_code != 200:
                        had_errors = True
                        logger.warning(
                            "Nem várt HTTP státusz (%s) a MŰISZ %s. oldalán.",
                            response.status_code,
                            page,
                        )
                        break
                except Exception as exc:
                    had_errors = True
                    logger.error(
                        "Hiba a MŰISZ %s. oldal letöltésekor: %s", page, exc, exc_info=True
                    )
                    break

                soup = BeautifulSoup(response.text, "lxml")
                cards = soup.select("app-job-list-item")
                if not cards:
                    # 1. oldalon csak kifejezett üresállapot-jelzéssel teljes (SPA shell / betöltés kizárása),
                    # további oldalakon az elvárt listastruktúra jelzi a lapozás végét
                    is_valid_empty = (
                        self._has_explicit_empty_state(soup)
                        if page == 1
                        else self._has_expected_list_structure(soup)
                    )
                    if is_valid_empty:
                        completed = True
                    else:
                        had_errors = True
                        logger.warning(
                            "Váratlan MŰISZ oldal struktúra a(z) %s. oldalon (0 hirdetéskártya).",
                            page,
                        )
                    break

                if BaseScraper.has_alert_or_error_banner(soup):
                    had_errors = True
                    logger.warning(
                        "Részleges betöltési vagy hibaüzenet banner a MŰISZ %s. oldalán (%s).",
                        page,
                        url,
                    )

                page_job_count = 0
                for card in cards:
                    try:
                        job = self._parse_card(card)
                        if job is None:
                            had_errors = True
                            logger.warning(
                                "Nem feldolgozható vagy azonosító nélküli MŰISZ kártya (%s. oldal).",
                                page,
                            )
                            continue
                        if job.external_id not in seen_ids:
                            seen_ids.add(job.external_id)
                            jobs.append(job)
                            page_job_count += 1
                    except Exception as e:
                        had_errors = True
                        logger.warning("Hiba egy MŰISZ kártya feldolgozásakor: %s", e)

                if page_job_count == 0 and page > 1:
                    logger.warning(
                        "A MŰISZ %s. oldalán nem volt új hirdetés, lapozás megszakítása.",
                        page,
                    )
                    break

                if self.page_delay_seconds > 0:
                    time.sleep(self.page_delay_seconds)
            else:
                logger.warning(
                    "A MŰISZ lapozása elérte a maximális oldalszámot (%s oldal).",
                    self.max_pages,
                )

        if completed and not had_errors:
            self.last_scrape_complete = True

        print(f"[SCRAPER OK] {self.source_name}: {len(jobs)} db hirdetés kinyerve.")
        return jobs

    def _parse_card(self, card: Any) -> JobPostingCreate | None:
        title_elem = card.select_one("h6")
        title = (title_elem.get_text(" ", strip=True) if title_elem else "Diákmunka")[:300]

        wage_elem = card.select_one(".WageBox")
        raw_wage = wage_elem.get_text(" ", strip=True) if wage_elem else None
        if raw_wage:
            raw_wage = raw_wage[:150]
        wage_min, wage_max = JobNormalizer.parse_wage(raw_wage)

        link_elem = card.select_one("a.link-button, a[href*='/hu/diakmunkaink/']")
        rel_url = link_elem["href"].strip() if link_elem and link_elem.get("href") else "/hu/diakmunkaink"
        job_url = urljoin(self.base_url, rel_url)

        # Azonosító kinyerése a link végéből (--XXXXX) vagy a kártya szövegéből (#XXXXX)
        id_match = re.search(r"--(\d+)$", rel_url)
        card_id_elem = card.find(string=re.compile(r"^#\d+"))

        if id_match:
            clean_id = id_match.group(1)
        elif card_id_elem:
            clean_id = card_id_elem.strip().lstrip("#")
        else:
            return None

        external_id = f"MUISZ-{clean_id}"

        # Tulajdonságok kinyerése a JobInfoRow sorokból
        props: dict[str, Any] = {}
        for row in card.select(".JobInfoRow"):
            k_elem = row.select_one(".JobPropertyTitle")
            v_elem = row.select_one(".JobPropertyValue")
            if k_elem and v_elem:
                key = k_elem.get_text(strip=True).rstrip(":")
                val = v_elem.get_text(strip=True)
                props[key] = val

        raw_city = props.get("Helyszín") or ""
        city = JobNormalizer.clean_city(raw_city)
        if city:
            city = city[:100]

        is_remote = "home office" in raw_city.lower() or JobNormalizer.detect_remote(
            title=title, city=raw_city
        )

        desc_parts = []
        for k, v in props.items():
            if k != "Azonosító":
                desc_parts.append(f"{k}: {v}")
        description = ". ".join(desc_parts)

        return JobPostingCreate(
            source_code=self.source_code,
            external_id=external_id,
            title=title,
            category=None,
            city=city,
            is_remote=is_remote,
            hourly_wage_min=wage_min,
            hourly_wage_max=wage_max,
            wage_raw_text=raw_wage,
            description=description,
            url=job_url,
            raw_metadata=props,
        )
