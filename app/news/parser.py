"""Leitura do feed RSS do Portal 93 (WordPress) e normalização de títulos."""

from __future__ import annotations

import calendar
import html
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urljoin

import feedparser
from bs4 import BeautifulSoup

_SKIP_IMAGE_HINTS = ("s.w.org/images/core/emoji", "gravatar.com", "feeds.feedburner", "pixel", "1x1")


@dataclass
class FeedEntry:
    guid: str
    title: str
    link: str
    published_at: datetime | None
    description: str = ""
    content_html: str = ""
    image_url: str = ""
    categories: list[str] = field(default_factory=list)


def _to_datetime(struct) -> datetime | None:  # noqa: ANN001
    if not struct:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(struct), tz=UTC)
    except (OverflowError, ValueError, TypeError):
        return None


def parse_feed(content: bytes | str, base_url: str = "") -> list[FeedEntry]:
    # sanitize_html=False: o sanitizador do feedparser apaga o `srcset` (e com ele a foto grande).
    # O HTML do feed nunca é exibido; só extraímos a URL da imagem e o texto puro.
    parsed = feedparser.parse(content, sanitize_html=False)
    if not parsed.get("version"):  # página de manutenção ou de bloqueio, resposta vazia...
        raise ValueError("o endereço respondeu, mas não é um feed de notícias (RSS)")
    entries: list[FeedEntry] = []
    for item in parsed.entries:
        title = html.unescape(item.get("title", "") or "").strip()
        link = item.get("link", "") or ""
        guid = item.get("id") or item.get("guid") or link or title
        if not title or not guid:
            continue
        description = item.get("summary", "") or ""
        content_html = ""
        if item.get("content"):
            content_html = item["content"][0].get("value", "") or ""
        image = extract_image(content_html, link or base_url) or extract_image(description, link or base_url)
        if not image:
            for media in item.get("media_content", []) or []:
                if media.get("url"):
                    image = media["url"]
                    break
        if not image:
            for enclosure in item.get("enclosures", []) or []:
                if str(enclosure.get("type", "")).startswith("image") and enclosure.get("href"):
                    image = enclosure["href"]
                    break
        categories = [t.get("term", "") for t in item.get("tags", []) or [] if t.get("term")]
        entries.append(
            FeedEntry(
                guid=str(guid)[:500],
                title=title[:500],
                link=link[:1000],
                published_at=_to_datetime(item.get("published_parsed") or item.get("updated_parsed")),
                description=_strip_html(description)[:2000],
                content_html=content_html,
                image_url=image[:1000],
                categories=categories,
            )
        )
    return entries


def _strip_html(value: str) -> str:
    if not value:
        return ""
    text = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)


def _best_from_srcset(srcset: str) -> str:
    best_url, best_score = "", -1.0
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        url = bits[0]
        score = 0.0
        if len(bits) > 1:
            descriptor = bits[1].lower()
            try:
                if descriptor.endswith("w"):
                    score = float(descriptor[:-1])
                elif descriptor.endswith("x"):
                    score = float(descriptor[:-1]) * 1000
            except ValueError:
                score = 0.0
        if score > best_score:
            best_url, best_score = url, score
    return best_url


def extract_image(markup: str, base_url: str = "") -> str:
    """Primeira imagem útil do HTML, preferindo a maior resolução do `srcset`."""
    if not markup or "<img" not in markup.lower():
        return ""
    soup = BeautifulSoup(markup, "html.parser")
    for img in soup.find_all("img"):
        width, height = img.get("width"), img.get("height")
        if (width and str(width).isdigit() and int(width) <= 2) or (height and str(height).isdigit() and int(height) <= 2):
            continue
        candidates = [
            _best_from_srcset(img.get("srcset") or ""),
            _best_from_srcset(img.get("data-srcset") or ""),
            img.get("data-lazy-src") or "",
            img.get("data-src") or "",
            img.get("src") or "",
        ]
        for candidate in candidates:
            candidate = (candidate or "").strip()
            if not candidate or candidate.startswith("data:"):
                continue
            if any(hint in candidate for hint in _SKIP_IMAGE_HINTS):
                continue
            return urljoin(base_url, candidate)
    return ""


def extract_og_image(page_html: str | bytes, base_url: str = "") -> str:
    soup = BeautifulSoup(page_html, "html.parser")
    for attrs in ({"property": "og:image"}, {"name": "twitter:image"}, {"property": "og:image:url"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            return urljoin(base_url, tag["content"].strip())
    return extract_image(str(soup.find("article") or ""), base_url)


_TRAILING_ELLIPSIS = re.compile(r"\s*(\[\s*(…|\.\.\.)\s*\]|…|\.{3,})\s*$")


def normalize_title(title: str, max_chars: int = 90, ellipsis: str = "...") -> str:
    """CAIXA ALTA, espaços normalizados e corte no limite de palavra."""
    text = html.unescape(title or "")
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = _TRAILING_ELLIPSIS.sub("", text).strip()
    text = text.upper()
    if len(text) <= max_chars:
        return text
    limit = max_chars - len(ellipsis)
    cut = text[: limit + 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    else:
        cut = text[:limit]
    cut = cut.rstrip(" ,;:-–—.")
    return cut + ellipsis


def fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in normalized if not unicodedata.combining(c)).casefold().strip()
