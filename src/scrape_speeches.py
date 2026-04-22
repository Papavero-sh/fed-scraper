"""
Scrape Federal Reserve Board speeches from 2006-01-18 onward.

Strategy
--------
1. Discover every annual-index URL by scraping the Fed's own master
   landing pages:
       /newsevents/speeches.htm
       /newsevents/speeches-archive.htm
   A tolerant regex catches the naming conventions the Fed has used:
       /newsevents/2006speech.htm        (2006-2010, no dash, singular)
       /newsevents/2011-speeches.htm     (2011+, dash, plural)
       /newsevents/speech/2005speech.htm (pre-2006, in archive page)
   If discovery fails for any year, fall back to trying those patterns
   directly.
2. From each annual index page, extract every link matching the
   individual-speech URL pattern:
       /newsevents/speech/{surname}{YYYYMMDD}{letter}.(htm|pdf)
3. For each speech URL: skip if already scraped, download, extract
   title/location/text, save HTML + .txt, append row to CSV.

This design means that even when the Fed invents a new URL pattern,
the scraper still works — it just reads links off the landing pages.
"""
from __future__ import annotations

import csv
import logging
import re
import time
from dataclasses import dataclass, asdict
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from http_utils import make_session, fetch

log = logging.getLogger(__name__)

BASE = "https://www.federalreserve.gov"

# Master landing pages that list annual speech archives.
LANDING_PAGES = (
    f"{BASE}/newsevents/speeches.htm",
    f"{BASE}/newsevents/speeches-archive.htm",
)

# Tolerant regex that matches annual-index URLs from both landing pages:
#   /newsevents/2006speech.htm        (2006-2010, no dash, singular)
#   /newsevents/2011-speeches.htm     (2011+,     dash, plural)
#   /newsevents/speech/2005speech.htm (pre-2006,  in archive page)
ANNUAL_INDEX_RE = re.compile(
    r"/newsevents/(?:speech/)?(\d{4})-?speeches?\.htm\b",
    re.IGNORECASE,
)

# Fallback patterns, tried in order when a year isn't found via discovery.
FALLBACK_PATTERNS = (
    "/newsevents/{year}speech.htm",       # 2006-2010: no dash, singular
    "/newsevents/{year}-speeches.htm",    # 2011+: dash, plural
    "/newsevents/speech/{year}speech.htm", # pre-2006 archive style
)

# Individual speech URL pattern:
#   /newsevents/speech/bernanke20060320a.htm
#   /newsevents/speech/powell20240131a.htm
# Older speeches occasionally ship as PDFs instead of HTML.
SPEECH_HREF_RE = re.compile(
    r"/newsevents/speech/([a-z]+)(\d{8})([a-z])\.(htm|pdf)$",
    re.IGNORECASE,
)

START_DATE = date(2006, 1, 18)

CSV_FIELDS = [
    "url", "date", "speaker", "title", "location",
    "html_path", "text_path",
]


@dataclass
class SpeechRow:
    url: str
    date: str
    speaker: str
    title: str
    location: str
    html_path: str
    text_path: str


# ---------------------------------------------------------------------------
# Index-page discovery
# ---------------------------------------------------------------------------

def discover_annual_indexes(session: requests.Session) -> dict[int, str]:
    """
    Scan the Fed's master landing pages to build a {year: index_url} map.

    This is robust against any URL naming convention — we read the hrefs
    the Fed itself publishes, instead of guessing.
    """
    found: dict[int, str] = {}
    for url in LANDING_PAGES:
        r = fetch(session, url)
        if r is None:
            continue
        for m in ANNUAL_INDEX_RE.finditer(r.text):
            year = int(m.group(1))
            abs_url = urljoin(BASE, m.group(0))
            # First hit per year wins (prefer the main landing page).
            found.setdefault(year, abs_url)
    log.info("discovered annual indexes for %d years: %s",
             len(found), sorted(found.keys()))
    return found


def find_year_index(
    session: requests.Session,
    year: int,
    discovered: dict[int, str],
) -> tuple[Optional[str], Optional[str]]:
    """Return (url, html) for this year's annual index, using discovered
    map first and falling back to known URL patterns."""
    # 1. Discovered URL (most reliable)
    url = discovered.get(year)
    if url:
        r = fetch(session, url)
        if r is not None and r.text:
            return url, r.text

    # 2. Fallback: try every known pattern until one 200s.
    for pattern in FALLBACK_PATTERNS:
        fallback_url = urljoin(BASE, pattern.format(year=year))
        r = fetch(session, fallback_url)
        if r is not None and r.text:
            log.info("  using fallback pattern for %d: %s", year, fallback_url)
            return fallback_url, r.text

    return None, None


def extract_speech_urls(index_html: str, base_url: str) -> list[str]:
    """Return every distinct speech URL linked from this index page."""
    soup = BeautifulSoup(index_html, "html.parser")
    found: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if SPEECH_HREF_RE.search(href):
            abs_url = urljoin(base_url, href)
            if abs_url not in seen:
                seen.add(abs_url)
                found.append(abs_url)
    return found


# ---------------------------------------------------------------------------
# Per-speech parsing
# ---------------------------------------------------------------------------

def _speech_parts_from_url(url: str) -> tuple[str, date, str]:
    """Return (speaker, date, letter) parsed from the URL."""
    m = SPEECH_HREF_RE.search(url)
    if not m:
        raise ValueError(f"URL does not match speech pattern: {url}")
    speaker, yyyymmdd, letter, _ext = m.groups()
    d = datetime.strptime(yyyymmdd, "%Y%m%d").date()
    return speaker.lower(), d, letter.lower()


def _first_text(soup: BeautifulSoup, *selectors: str) -> str:
    """Return the stripped text of the first selector that matches, else ''."""
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            t = el.get_text(" ", strip=True)
            if t:
                return t
    return ""


def parse_speech_html(html: str) -> dict:
    """Extract title, location and body text from a speech HTML page."""
    soup = BeautifulSoup(html, "html.parser")

    # --- Title ---------------------------------------------------------
    title = _first_text(
        soup,
        "h3.title",          # newer layouts
        "h1.title",
        "h2.title",
        "#article h1",
        "#article h3",
    )
    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            title = og["content"].strip()
    if not title:
        if soup.title and soup.title.string:
            # Fed titles often look like "Speech by ... on ..."
            title = soup.title.string.strip()

    # --- Location / venue ---------------------------------------------
    location = _first_text(
        soup,
        "p.location",
        ".location",
        ".article__location",
    )

    # --- Body ----------------------------------------------------------
    body = None
    for sel in (
        "div#article",
        "div.col-xs-12.col-sm-8.col-md-8",  # old Bootstrap 3 grid
        "div.article",
        "#content",
        "main",
    ):
        body = soup.select_one(sel)
        if body:
            break
    if body is None:
        body = soup.body or soup

    # Strip noise
    for tag in body.find_all(["script", "style", "nav", "header", "footer",
                              "aside", "form", "button"]):
        tag.decompose()
    for el in body.find_all(class_=re.compile(r"lastUpdate|share", re.I)):
        el.decompose()

    text = body.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = "\n".join(line.rstrip() for line in text.splitlines())

    return {"title": title, "location": location, "text": text}


def parse_speech_pdf(pdf_bytes: bytes) -> dict:
    """Extract text from a PDF speech. Title/location left blank."""
    import pdfplumber
    parts: list[str] = []
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    return {"title": "", "location": "", "text": "\n".join(parts)}


# ---------------------------------------------------------------------------
# CSV persistence
# ---------------------------------------------------------------------------

def _load_existing_urls(csv_path: Path) -> set[str]:
    if not csv_path.exists():
        return set()
    urls: set[str] = set()
    with csv_path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            urls.add(row["url"])
    return urls


def _append_rows(csv_path: Path, rows: Iterable[SpeechRow]) -> None:
    write_header = not csv_path.exists()
    with csv_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if write_header:
            writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run(
    output_dir: str | Path,
    start_year: int = 2006,
    end_year: Optional[int] = None,
    delay: float = 1.0,
) -> None:
    if end_year is None:
        end_year = datetime.utcnow().year

    output_dir = Path(output_dir)
    html_dir = output_dir / "html"
    text_dir = output_dir / "text"
    html_dir.mkdir(parents=True, exist_ok=True)
    text_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "speeches_metadata.csv"

    existing_urls = _load_existing_urls(csv_path)
    log.info("already have %d speeches in metadata", len(existing_urls))

    session = make_session()

    # Discover all annual index URLs once, up front.
    discovered = discover_annual_indexes(session)

    new_rows: list[SpeechRow] = []

    for year in range(start_year, end_year + 1):
        log.info("---- year %d ----", year)
        idx_url, idx_html = find_year_index(session, year, discovered)
        if not idx_html:
            log.warning("no index page found for %d (tried discovered + %d fallback patterns)",
                        year, len(FALLBACK_PATTERNS))
            continue
        urls = extract_speech_urls(idx_html, idx_url or BASE)
        log.info("found %d speech links for %d (%s)", len(urls), year, idx_url)

        for url in urls:
            if url in existing_urls:
                continue
            try:
                speaker, d, letter = _speech_parts_from_url(url)
            except ValueError:
                log.warning("skipping un-parseable url: %s", url)
                continue
            if d < START_DATE:
                continue

            r = fetch(session, url)
            if r is None:
                continue

            stem = f"{d.isoformat()}_{speaker}{letter}"
            is_pdf = url.lower().endswith(".pdf")

            raw_path = html_dir / (f"{stem}.pdf" if is_pdf else f"{stem}.html")
            raw_path.write_bytes(r.content)

            try:
                if is_pdf:
                    parsed = parse_speech_pdf(r.content)
                else:
                    parsed = parse_speech_html(r.text)
            except Exception as e:  # pragma: no cover
                log.exception("parse failed for %s: %s", url, e)
                parsed = {"title": "", "location": "", "text": ""}

            text_path = text_dir / f"{stem}.txt"
            text_path.write_text(parsed["text"], encoding="utf-8")

            row = SpeechRow(
                url=url,
                date=d.isoformat(),
                speaker=speaker,
                title=parsed["title"],
                location=parsed["location"],
                html_path=str(raw_path.relative_to(output_dir)),
                text_path=str(text_path.relative_to(output_dir)),
            )
            new_rows.append(row)
            existing_urls.add(url)

            log.info("  + %s  %s", d.isoformat(), speaker)
            time.sleep(delay)

        # Persist progress at the end of each year.
        if new_rows:
            _append_rows(csv_path, new_rows)
            new_rows.clear()

    log.info("speeches scrape complete — metadata at %s", csv_path)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--output", default="data/speeches")
    p.add_argument("--start", type=int, default=2006)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--delay", type=float, default=1.0)
    ns = p.parse_args()
    run(ns.output, ns.start, ns.end, ns.delay)
