"""
Scrape Federal Reserve Board speeches from 2006-01-18 onward.
HARDENED VERSION — drop-in replacement for src/scrape_speeches.py.

What changed vs. the original (and WHY the 2011-2017 gap happened)
-----------------------------------------------------------------
The original `find_year_index()` returned the FIRST candidate index URL
that simply loaded (HTTP 200), without checking whether that page
actually contained any speech links. If a run ever picked a page that
loaded but listed zero speeches for a year, that year was silently
recorded as "done" with nothing in it — and there was no completeness
check to catch the hole afterwards. Combined with a piecemeal / interrupted
run, that is how 2011-2017 ended up missing while 2006-2010 and
2018-2026 were present.

Fixes here:
1. Index selection now fetches ALL candidate URLs for a year and keeps
   the one that yields the MOST speech links — never an empty page over
   a full one.
2. Added a 4th fallback pattern (/newsevents/speech/{year}-speeches.htm).
3. A year that yields 0 speeches is logged as a LOUD WARNING, not info.
4. After the run, a completeness summary prints per-year counts and
   flags any year in [start, end] that is suspiciously empty.
5. The per-speech URL regex now allows an OPTIONAL trailing letter, so
   speeches like raskin20130322.htm (no a/b suffix) are no longer dropped.

Everything else (CSV schema, resume behaviour, parsing) is unchanged.
"""
from __future__ import annotations

import csv
import logging
import re
import time
from collections import Counter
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

LANDING_PAGES = (
    f"{BASE}/newsevents/speeches.htm",
    f"{BASE}/newsevents/speeches-archive.htm",
)

ANNUAL_INDEX_RE = re.compile(
    r"/newsevents/(?:speech/)?(\d{4})-?speeches?\.htm\b",
    re.IGNORECASE,
)

# Fallback patterns, tried when discovery misses or returns an empty page.
# NOTE: pattern #4 (speech/{year}-speeches.htm) was added in the hardened
# version — the Fed has used it for some mid-decade years.
FALLBACK_PATTERNS = (
    "/newsevents/{year}speech.htm",         # 2006-2010: no dash, singular
    "/newsevents/{year}-speeches.htm",      # 2011+: dash, plural
    "/newsevents/speech/{year}speech.htm",  # pre-2006 archive style
    "/newsevents/speech/{year}-speeches.htm",  # speech/ + dash + plural
)

# Individual speech URL pattern. The trailing letter is OPTIONAL: most
# speeches are e.g. powell20240131a.htm, but a handful (raskin20130322.htm,
# fischer20150521.htm, ...) have no letter suffix. The original `[a-z]`
# (required) silently dropped those ~5 speeches.
SPEECH_HREF_RE = re.compile(
    r"/newsevents/speech/([a-z]+)(\d{8})([a-z]?)\.(htm|pdf)$",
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
    """Scan the Fed's master landing pages to build a {year: index_url} map."""
    found: dict[int, str] = {}
    for url in LANDING_PAGES:
        r = fetch(session, url)
        if r is None:
            continue
        for m in ANNUAL_INDEX_RE.finditer(r.text):
            year = int(m.group(1))
            abs_url = urljoin(BASE, m.group(0))
            found.setdefault(year, abs_url)
    log.info("discovered annual indexes for %d years: %s",
             len(found), sorted(found.keys()))
    return found


def candidate_index_urls(year: int, discovered: dict[int, str]) -> list[str]:
    """Ordered, de-duplicated list of index URLs to try for a year."""
    urls: list[str] = []
    if discovered.get(year):
        urls.append(discovered[year])
    for pattern in FALLBACK_PATTERNS:
        u = urljoin(BASE, pattern.format(year=year))
        if u not in urls:
            urls.append(u)
    return urls


def best_year_index(
    session: requests.Session,
    year: int,
    discovered: dict[int, str],
) -> tuple[Optional[str], list[str]]:
    """
    Try every candidate index URL for `year` and return the (url, speech_urls)
    pair that yields the MOST speech links. This is the key robustness fix:
    we never accept an empty index page just because it returned HTTP 200.
    """
    best_url: Optional[str] = None
    best_urls: list[str] = []
    for u in candidate_index_urls(year, discovered):
        r = fetch(session, u)
        if r is None or not r.text:
            continue
        speech_urls = extract_speech_urls(r.text, u)
        if len(speech_urls) > len(best_urls):
            best_url, best_urls = u, speech_urls
    return best_url, best_urls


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
    m = SPEECH_HREF_RE.search(url)
    if not m:
        raise ValueError(f"URL does not match speech pattern: {url}")
    speaker, yyyymmdd, letter, _ext = m.groups()
    d = datetime.strptime(yyyymmdd, "%Y%m%d").date()
    return speaker.lower(), d, letter.lower()


def _first_text(soup: BeautifulSoup, *selectors: str) -> str:
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            t = el.get_text(" ", strip=True)
            if t:
                return t
    return ""


def parse_speech_html(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    title = _first_text(
        soup, "h3.title", "h1.title", "h2.title", "#article h1", "#article h3",
    )
    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            title = og["content"].strip()
    if not title:
        if soup.title and soup.title.string:
            title = soup.title.string.strip()

    location = _first_text(soup, "p.location", ".location", ".article__location")

    body = None
    for sel in (
        "div#article",
        "div.col-xs-12.col-sm-8.col-md-8",
        "div.article",
        "#content",
        "main",
    ):
        body = soup.select_one(sel)
        if body:
            break
    if body is None:
        body = soup.body or soup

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
# Completeness verification
# ---------------------------------------------------------------------------

def verify(csv_path: str | Path, start_year: int = 2006,
           end_year: Optional[int] = None) -> dict[int, int]:
    """Print per-year speech counts and flag empty years in [start, end]."""
    csv_path = Path(csv_path)
    if end_year is None:
        end_year = datetime.utcnow().year
    counts: Counter[int] = Counter()
    if csv_path.exists():
        with csv_path.open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    counts[int(row["date"][:4])] += 1
                except (ValueError, KeyError):
                    pass
    log.info("==== completeness check: %s ====", csv_path)
    total = 0
    missing: list[int] = []
    for y in range(start_year, end_year + 1):
        n = counts.get(y, 0)
        total += n
        flag = "  <-- EMPTY / SUSPICIOUS" if n == 0 else ""
        log.info("  %d: %4d speeches%s", y, n, flag)
        if n == 0:
            missing.append(y)
    log.info("  TOTAL: %d speeches across %d years", total, end_year - start_year + 1)
    if missing:
        log.warning("  YEARS WITH ZERO SPEECHES: %s — re-run for these.", missing)
    else:
        log.info("  no empty years — corpus looks complete.")
    return dict(counts)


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
    discovered = discover_annual_indexes(session)

    new_rows: list[SpeechRow] = []
    empty_years: list[int] = []

    for year in range(start_year, end_year + 1):
        log.info("---- year %d ----", year)
        idx_url, urls = best_year_index(session, year, discovered)

        if not urls:
            # LOUD warning — this is exactly the failure mode that created
            # the original 2011-2017 hole.
            log.warning("!! NO speech links found for %d "
                        "(tried discovered + %d fallback patterns). "
                        "This year will be EMPTY.",
                        year, len(FALLBACK_PATTERNS))
            empty_years.append(year)
            continue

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
            except Exception as e:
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

        if new_rows:
            _append_rows(csv_path, new_rows)
            new_rows.clear()

    log.info("speeches scrape complete — metadata at %s", csv_path)
    if empty_years:
        log.warning("years that produced NO speeches: %s", empty_years)

    # Always run a completeness check at the end.
    verify(csv_path, start_year, end_year)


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
    p.add_argument("--verify-only", action="store_true",
                   help="Only run the completeness check, don't scrape.")
    ns = p.parse_args()
    if ns.verify_only:
        run_csv = Path(ns.output) / "speeches_metadata.csv"
        verify(run_csv, ns.start, ns.end)
    else:
        run(ns.output, ns.start, ns.end, ns.delay)