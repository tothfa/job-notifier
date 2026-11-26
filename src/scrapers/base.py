from abc import ABC, abstractmethod
import html
import re
from typing import Any, List
import unicodedata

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
import httpx

from schemas import JobPostingCreate


class BaseScraper(ABC):
    source_code: str
    source_name: str
    base_url: str

    _IGNORED_VISIBLE_TEXT_TAGS = frozenset({"script", "style", "template"})
    _ALERT_OR_ERROR_CLASSES = frozenset(
        {"alert", "alert-danger", "alert-warning", "error", "error-message"}
    )
    _HTML_MARKUP_RE = re.compile(r"<(?:!--|/?[a-zA-Z!][^>]*>)")
    _MAINTENANCE_OR_ERROR_MARKERS = (
        "karbantartas",
        "maintenance",
        "atmenetileg nem elerheto",
        "hiba tortent",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "gateway time-out",
        "access denied",
        "internal server error",
        "temporarily unavailable",
        "szerverhiba",
        "szerver hiba",
        "szerver-hiba",
        "technikai hiba",
        "betoltese sikertelen",
        "nem sikerult betolteni",
        "sikertelen betoltes",
        "nem toltheto be",
        "probalja kesobb",
        "probalja meg kesobb",
        "probalja ujra",
        "probalja meg ujra",
        "probald kesobb",
        "probald meg kesobb",
        "probald ujra",
        "probald meg ujra",
        "failed to load",
        "unable to load",
        "could not load",
        "error loading",
        "try again later",
        "betoltes folyamatban",
        "toltes folyamatban",
        "loading...",
    )

    def __init__(self, timeout: float = 20.0):
        self.timeout = timeout
        self.last_scrape_complete: bool = False
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "hu-HU,hu;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
            "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }

    @staticmethod
    def _iter_style_declarations(style: str) -> list[tuple[str, str, bool]]:
        """Inline CSS deklarációk kinyerése: (property, value, is_important)."""
        cleaned: list[str] = []
        declarations_raw: list[str] = []
        i = 0
        n = len(style)
        in_quote: str | None = None
        paren_depth = 0

        while i < n:
            ch = style[i]
            if in_quote is not None:
                cleaned.append(ch)
                if ch == "\\" and i + 1 < n:
                    cleaned.append(style[i + 1])
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                i += 1
                continue

            if ch == "/" and i + 1 < n and style[i + 1] == "*":
                end = style.find("*/", i + 2)
                cleaned.append(" ")
                if end == -1:
                    break
                i = end + 2
                continue

            if ch in ('"', "'"):
                in_quote = ch
                cleaned.append(ch)
                i += 1
                continue

            if ch == "(":
                paren_depth += 1
                cleaned.append(ch)
                i += 1
                continue

            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                cleaned.append(ch)
                i += 1
                continue

            if ch == ";" and paren_depth == 0:
                declarations_raw.append("".join(cleaned))
                cleaned = []
                i += 1
                continue

            cleaned.append(ch)
            i += 1

        if cleaned:
            declarations_raw.append("".join(cleaned))

        declarations: list[tuple[str, str, bool]] = []
        for raw_decl in declarations_raw:
            if ":" not in raw_decl:
                continue
            prop, raw_val = raw_decl.split(":", 1)
            prop_name = prop.strip().casefold()
            if not prop_name:
                continue
            val = raw_val.strip()
            important_match = re.search(r"\s*!\s*important\s*$", val, re.IGNORECASE)
            is_important = important_match is not None
            if important_match is not None:
                val = val[: important_match.start()].strip()
            val_norm = re.sub(r"\s+", " ", val).casefold()
            if not val_norm:
                continue
            declarations.append((prop_name, val_norm, is_important))
        return declarations

    @staticmethod
    def _is_hidden_by_style(style: str) -> bool:
        effective: dict[str, tuple[str, bool]] = {}
        for prop_name, val_norm, is_important in BaseScraper._iter_style_declarations(style):
            if prop_name not in ("display", "visibility"):
                continue
            prev = effective.get(prop_name)
            if prev is None or is_important or not prev[1]:
                effective[prop_name] = (val_norm, is_important)

        display_val = effective.get("display", ("", False))[0]
        visibility_val = effective.get("visibility", ("", False))[0]
        return display_val == "none" or visibility_val == "hidden"

    @staticmethod
    def _is_hidden_or_ignored_tag(tag: Tag) -> bool:
        if (tag.name or "").lower() in BaseScraper._IGNORED_VISIBLE_TEXT_TAGS:
            return True
        if tag.has_attr("hidden"):
            return True
        aria_hidden = tag.get("aria-hidden")
        if isinstance(aria_hidden, list):
            aria_hidden = " ".join(str(item) for item in aria_hidden)
        if isinstance(aria_hidden, str) and aria_hidden.strip().casefold() == "true":
            return True
        style = tag.get("style")
        if isinstance(style, list):
            style = " ".join(str(item) for item in style)
        if isinstance(style, str) and style.strip() and BaseScraper._is_hidden_by_style(style):
            return True
        return False

    @staticmethod
    def _has_hidden_or_ignored_ancestor(tag: Tag) -> bool:
        for parent in tag.parents:
            if isinstance(parent, Tag) and BaseScraper._is_hidden_or_ignored_tag(parent):
                return True
        return False

    @staticmethod
    def _is_alert_or_error_tag(tag: Tag) -> bool:
        role = tag.get("role")
        if isinstance(role, list):
            role = " ".join(str(item) for item in role)
        if isinstance(role, str) and role.strip().casefold() == "alert":
            return True

        classes = tag.get("class")
        if isinstance(classes, str):
            class_tokens = classes.split()
        elif isinstance(classes, (list, tuple)):
            class_tokens = [str(item) for item in classes]
        else:
            class_tokens = []
        return any(token in BaseScraper._ALERT_OR_ERROR_CLASSES for token in class_tokens)

    @staticmethod
    def extract_visible_text(soup_or_html: BeautifulSoup | Tag | str) -> str:
        """Látható szöveg kinyerése BeautifulSoup-ból, HTML-ből vagy sima szövegből."""
        if isinstance(soup_or_html, str):
            if not soup_or_html or not soup_or_html.strip():
                return ""
            if not BaseScraper._HTML_MARKUP_RE.search(soup_or_html):
                return re.sub(r"\s+", " ", html.unescape(soup_or_html)).strip()
            root: Tag = BeautifulSoup(soup_or_html, "lxml")
        else:
            root = soup_or_html

        if BaseScraper._has_hidden_or_ignored_ancestor(root):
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
                if BaseScraper._is_hidden_or_ignored_tag(node):
                    continue
                for child in reversed(list(node.children)):
                    stack.append(child)
            elif isinstance(node, NavigableString):
                chunk = str(node).strip()
                if chunk:
                    parts.append(chunk)

        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    @staticmethod
    def normalize_visible_text(html_or_text: BeautifulSoup | Tag | str) -> str:
        """Látható szöveg ékezetmentesített, kisbetűsített normalizálása."""
        visible_text = BaseScraper.extract_visible_text(html_or_text)
        if not visible_text:
            return ""
        decomposed = unicodedata.normalize("NFKD", visible_text)
        without_accents = "".join(
            ch for ch in decomposed if not unicodedata.combining(ch)
        )
        return re.sub(r"\s+", " ", without_accents).strip().casefold()

    @staticmethod
    def has_maintenance_or_error_text(html_or_text: BeautifulSoup | Tag | str) -> bool:
        """Karbantartási vagy szerverhiba-üzenet felismerése ékezet- és kis/nagybetű-függetlenül."""
        normalized = BaseScraper.normalize_visible_text(html_or_text)
        if not normalized:
            return False
        return any(
            marker in normalized
            for marker in BaseScraper._MAINTENANCE_OR_ERROR_MARKERS
        )

    @staticmethod
    def has_alert_or_error_banner(soup_or_tag: BeautifulSoup | Tag | str) -> bool:
        """Látható alert/hiba banner felismerése karbantartási vagy betöltési hibaüzenettel."""
        if isinstance(soup_or_tag, str):
            if not soup_or_tag or not soup_or_tag.strip():
                return False
            root: Tag = BeautifulSoup(soup_or_tag, "lxml")
        else:
            root = soup_or_tag

        if BaseScraper._has_hidden_or_ignored_ancestor(root):
            return False

        stack: list[Any] = [root]
        while stack:
            node = stack.pop()
            if not isinstance(node, Tag):
                continue
            if BaseScraper._is_hidden_or_ignored_tag(node):
                continue
            if BaseScraper._is_alert_or_error_tag(node):
                if BaseScraper.has_maintenance_or_error_text(node):
                    return True
                continue
            for child in reversed(list(node.children)):
                if isinstance(child, Tag):
                    stack.append(child)
        return False

    def get_http_client(self) -> httpx.Client:
        return httpx.Client(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=True,
        )

    @abstractmethod
    def fetch_jobs(self) -> List[JobPostingCreate]:
        pass