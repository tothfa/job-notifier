import logging
import re
from typing import List, Set
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from scrapers.base import BaseScraper
from schemas import JobPostingCreate
from services.normalizer import JobNormalizer

logger = logging.getLogger("JobNotifier.Scrapers.Schonherz")


class SchonherzScraper(BaseScraper):
    source_code = "schonherz"
    source_name = "Schönherz Iskolaszövetkezet"
    base_url = "https://schonherz.hu"

    TARGET_CITIES = [
        ("debrecen", "Debrecen"),
        ("budapest", "Budapest"),
    ]

    _CATEGORY_STRUCTURE_SELECTORS = (
        "[class*='job-list']",
        "[class*='jobs-list']",
        "#job-list",
        "#jobs-list",
        "[data-job-list]",
        "[class*='no-result']",
        "[class*='empty-result']",
        "[class*='empty-state']",
        "[class*='job-empty']",
    )
    _EMPTY_RESULT_MARKERS = (
        "nincs találat",
        "jelenleg nincs elérhető",
        "jelenleg nincs aktív",
        "nem található diákmunka",
        "nincs aktív diákmunka",
        "nincs megjeleníthető",
    )

    @staticmethod
    def _has_expected_category_structure(soup: BeautifulSoup) -> bool:
        if BaseScraper.has_maintenance_or_error_text(soup):
            return False
        if any(
            soup.select_one(selector) is not None
            for selector in SchonherzScraper._CATEGORY_STRUCTURE_SELECTORS
        ):
            return True
        page_text = BaseScraper.extract_visible_text(soup).lower()
        return any(marker in page_text for marker in SchonherzScraper._EMPTY_RESULT_MARKERS)

    def _get_category_urls(self, client, city_slug: str) -> Set[str]:
        city_url = f"{self.base_url}/diakmunkak/{city_slug}"
        response = client.get(city_url)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "lxml")
        pattern = re.compile(rf"^/?diakmunkak/{re.escape(city_slug)}/([a-z0-9-]+)$", re.IGNORECASE)
        category_urls: Set[str] = set()

        for link in soup.find_all("a", href=True):
            href = link["href"].strip().split("?")[0].rstrip("/")
            parts = urlsplit(href)
            rel_href = parts.path if parts.scheme else href
            if pattern.match(rel_href):
                category_urls.add(urljoin(self.base_url, rel_href))

        return category_urls

    def _parse_category_page(
        self, html_text: str, city_name: str, category_url: str, seen_ids: Set[str]
    ) -> tuple[List[JobPostingCreate], bool]:
        soup = BeautifulSoup(html_text, "lxml")
        category_slug = category_url.rstrip("/").split("/")[-1]
        category_name = category_slug.replace("-", " ").title()
        job_pattern = re.compile(
            r"^/?diakmunka/[^/]+/[^/]+/(\d+)-([a-z0-9-]+)$",
            re.IGNORECASE,
        )
        links_by_id: dict[str, list[Tag]] = {}

        for link in soup.find_all("a", href=True):
            href = link["href"].strip()
            parts = urlsplit(href)
            rel_href = (parts.path if parts.scheme else href).split("?")[0].rstrip("/")
            match = job_pattern.match(rel_href)
            if match:
                links_by_id.setdefault(match.group(1), []).append(link)

        if not links_by_id:
            if not self._has_expected_category_structure(soup):
                raise ValueError(
                    f"Váratlan Schönherz kategória oldal struktúra ({category_url})."
                )
            return [], False

        has_error_banner = BaseScraper.has_alert_or_error_banner(soup)

        jobs: List[JobPostingCreate] = []
        for job_id, links in links_by_id.items():
            external_id = f"SCH-{job_id}"
            if external_id in seen_ids:
                continue

            first_link = links[0]
            href = first_link["href"].strip()
            parts = urlsplit(href)
            rel_href = (parts.path if parts.scheme else href).split("?")[0].rstrip("/")
            match = job_pattern.match(rel_href)
            if match is None:
                continue

            slug = match.group(2)
            full_url = urljoin(self.base_url, rel_href)
            card = first_link.find_parent("div", class_="col-md-8")
            if card is None:
                card = first_link.find_parent(["article", "div", "li"]) or first_link

            title_element = card.find(["h1", "h2", "h3", "h4"])
            title = title_element.get_text(" ", strip=True) if title_element else ""
            if not title or len(title) < 4:
                title = slug.replace("-", " ").capitalize()

            description_element = card.select_one(".text span")
            description = (
                description_element.get_text(" ", strip=True)
                if description_element
                else card.get_text(" ", strip=True)
            )
            card_text = card.get_text(" ", strip=True)
            wage_text = " ".join(link.get_text(" ", strip=True) for link in links)
            wage_match = re.search(
                r"((?:br\.?|bruttó|gross)?\s*\d[\d\s\.,-]*\s*ft"
                r"(?:\s*/\s*(?:óra|ó|hour))?)",
                wage_text or card_text,
                re.IGNORECASE,
            )
            raw_wage = wage_match.group(1).strip() if wage_match else None
            wage_min, wage_max = JobNormalizer.parse_wage(raw_wage)
            if description_element is None:
                description = description.replace(title, "", 1).strip(" |")
            if raw_wage:
                description = description.replace(raw_wage, "", 1).strip(" |")

            is_remote = JobNormalizer.detect_remote(
                title=title,
                city=city_name,
                description=description,
            )
            seen_ids.add(external_id)
            jobs.append(
                JobPostingCreate(
                    source_code=self.source_code,
                    external_id=external_id,
                    title=title,
                    category=category_name,
                    city=JobNormalizer.clean_city(city_name),
                    is_remote=is_remote,
                    hourly_wage_min=wage_min,
                    hourly_wage_max=wage_max,
                    wage_raw_text=raw_wage,
                    description=description[:300] or None,
                    url=full_url,
                )
            )

        return jobs, has_error_banner

    def fetch_jobs(self) -> List[JobPostingCreate]:
        self.last_scrape_complete = False
        print(f"[SCRAPER] {self.source_name} bejárása indul...")
        all_jobs: List[JobPostingCreate] = []
        seen_ids: Set[str] = set()
        had_errors = False

        with self.get_http_client() as client:
            for city_slug, city_name in self.TARGET_CITIES:
                try:
                    category_urls = self._get_category_urls(client, city_slug)
                except Exception as exc:
                    had_errors = True
                    logger.warning(
                        "Schönherz város oldal nem érhető el (%s): %s", city_slug, exc
                    )
                    print(f"[SCHÖNHERZ HIBA] Város oldal nem érhető el ({city_slug}): {exc}")
                    continue

                if not category_urls:
                    had_errors = True
                    logger.warning(
                        "Schönherz város oldal nem tartalmazott kategória linket (%s).",
                        city_slug,
                    )
                    continue

                for category_url in sorted(category_urls):
                    try:
                        response = client.get(category_url)
                        response.raise_for_status()
                        category_jobs, has_error_banner = self._parse_category_page(
                            response.text,
                            city_name,
                            category_url,
                            seen_ids,
                        )
                        all_jobs.extend(category_jobs)
                        if has_error_banner:
                            had_errors = True
                            logger.warning(
                                "Részleges betöltési vagy hibaüzenet banner a Schönherz kategória oldalon (%s).",
                                category_url,
                            )
                    except Exception as exc:
                        had_errors = True
                        logger.warning(
                            "Schönherz kategória oldal hiba (%s): %s", category_url, exc
                        )
                        print(f"[SCHÖNHERZ HIBA] ({category_url}): {exc}")

        if not had_errors:
            self.last_scrape_complete = True
        print(f"[SCRAPER OK] {self.source_name}: {len(all_jobs)} db hirdetés kinyerve.")
        return all_jobs
