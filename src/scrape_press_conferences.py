"""
Scrape FOMC press-conference transcripts (PDFs) from 2011-04-27 onward.

Strategy
--------
1. Discover press-conference meeting dates by:
     a) scraping the active FOMC calendar page
     b) scraping per-year historical archive pages
     c) as a belt-and-suspenders fallback, scanning the full page HTML
        for any URL matching the known PDF pattern
2. For each candidate date, try downloading the transcript PDF under
   both known filename casings:
        FOMCpresconf{YYYYMMDD}.pdf
        fomcpresconf{YYYYMMDD}.pdf
3. Extract plain text via pdfplumber.
4. Append rows to data/press_conferences/press_conferences_metadata.csv.

As with the speech scraper, errors on one file do not abort the run,
and already-scraped URLs are skipped on re-run.
"""
from __future__ import annotations

import csv
import logging
import re
import time
from dataclasses import dataclass, asdict
from datetime import datetime, date
from io import BytesIO
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from http_utils import make_session, fetch

log = logging.getLogger(__name__)

BASE = "https://www.federalreserve.gov"

# Pages that list past press conferences.
# The current meeting calendar lives here:
CALENDAR_PAGES = [
    f"{BASE}/monetarypolicy/fomccalendars.htm",
    f"{BASE}/monetarypolicy/fomc_historical_year.htm",
]

# URL pattern for the press-conference transcript PDFs. Both casings
# have been used by the Fed at different times, so we try both.
PDF_CASINGS = ("FOMCpresconf", "fomcpresconf")
PDF_URL_RE = re.compile(
    r"/mediacenter/files/(?:FOMCpresconf|fomcpresconf)(\d{8})\.pdf",
    re.IGNORECASE,
)

# Per-conference landing page pattern (useful for date discovery even
# when the PDF link is not directly on the index page).
LANDING_RE = re.compile(r"fomcpresconf(\d{8})", re.IGNORECASE)

START_DATE = date(2011, 4, 27)

CSV_FIELDS = ["url", "date", "pdf_path", "text_path"]


@dataclass
class ConfRow:
    url: str
    date: str
    pdf_path: str
    text_path: str


# ---------------------------------------------------------------------------
# Date discovery
# ---------------------------------------------------------------------------

def discover_dates(session: requests.Session) -> list[date]:
    """Return the union of press-conference dates found across all index pages."""
    urls_to_scan: list[str] = list(CALENDAR_PAGES)
    # Add per-year historical archive pages.
    for y in range(2011, datetime.utcnow().year + 1):
        urls_to_scan.append(f"{BASE}/monetarypolicy/fomchistorical{y}.htm")

    dates: set[date] = set()
    for url in urls_to_scan:
        r = fetch(session, url)
        if r is None:
            continue
        # (a) direct PDF links
        for m in PDF_URL_RE.finditer(r.text):
            yyyymmdd = m.group(1)
            dates.add(datetime.strptime(yyyymmdd, "%Y%m%d").date())
        # (b) per-conference landing-page links (just for the date)
        for m in LANDING_RE.finditer(r.text):
            yyyymmdd = m.group(1)
            try:
                dates.add(datetime.strptime(yyyymmdd, "%Y%m%d").date())
            except ValueError:
                pass

    return sorted(d for d in dates if d >= START_DATE)


# ---------------------------------------------------------------------------
# Per-transcript download + parse
# ---------------------------------------------------------------------------

def pdf_url_for(d: date, casing: str) -> str:
    return f"{BASE}/mediacenter/files/{casing}{d.strftime('%Y%m%d')}.pdf"


def download_transcript(
    session: requests.Session, d: date
) -> tuple[Optional[str], Optional[bytes]]:
    """Return (url, bytes) for the first casing that works, or (None, None)."""
    for casing in PDF_CASINGS:
        url = pdf_url_for(d, casing)
        r = fetch(session, url)
        if r is not None and r.content:
            return url, r.content
    return None, None


def pdf_to_text(pdf_bytes: bytes) -> str:
    import pdfplumber
    parts: list[str] = []
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    text = "\n".join(parts)
    # Collapse excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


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


def _append_rows(csv_path: Path, rows: Iterable[ConfRow]) -> None:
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

def run(output_dir: str | Path, delay: float = 1.5) -> None:
    output_dir = Path(output_dir)
    pdf_dir = output_dir / "pdf"
    text_dir = output_dir / "text"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    text_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "press_conferences_metadata.csv"

    existing_urls = _load_existing_urls(csv_path)
    log.info("already have %d transcripts in metadata", len(existing_urls))

    session = make_session()
    dates = discover_dates(session)
    log.info("discovered %d candidate press-conference dates", len(dates))

    new_rows: list[ConfRow] = []
    for d in dates:
        # Skip if we've already saved either casing for this date.
        already = any(
            pdf_url_for(d, c) in existing_urls for c in PDF_CASINGS
        )
        if already:
            continue

        url, content = download_transcript(session, d)
        if url is None or content is None:
            log.warning("no PDF found for %s (tried both casings)", d)
            continue

        stem = f"FOMCpresconf{d.strftime('%Y%m%d')}"
        pdf_path = pdf_dir / f"{stem}.pdf"
        pdf_path.write_bytes(content)

        try:
            text = pdf_to_text(content)
        except Exception as e:  # pragma: no cover
            log.exception("PDF parse failed for %s: %s", url, e)
            text = ""

        text_path = text_dir / f"{stem}.txt"
        text_path.write_text(text, encoding="utf-8")

        row = ConfRow(
            url=url,
            date=d.isoformat(),
            pdf_path=str(pdf_path.relative_to(output_dir)),
            text_path=str(text_path.relative_to(output_dir)),
        )
        new_rows.append(row)
        existing_urls.add(url)

        log.info("  + %s", d.isoformat())
        time.sleep(delay)

    if new_rows:
        _append_rows(csv_path, new_rows)
    log.info("press-conference scrape complete — metadata at %s", csv_path)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--output", default="data/press_conferences")
    p.add_argument("--delay", type=float, default=1.5)
    ns = p.parse_args()
    run(ns.output, ns.delay)
