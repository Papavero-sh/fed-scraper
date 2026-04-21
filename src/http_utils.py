"""
Shared HTTP utilities: a session factory and a fetch() helper with
exponential-backoff retries. Kept deliberately tiny — just requests +
stdlib, no extra deps.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import requests

log = logging.getLogger(__name__)

# Identify the scraper politely. Please update the contact email if you
# fork this for your own research.
DEFAULT_USER_AGENT = (
    "fed-scraper/1.0 (academic research; "
    "https://github.com/your-handle/fed-scraper)"
)


def make_session(user_agent: str = DEFAULT_USER_AGENT) -> requests.Session:
    """Create a requests.Session with sensible defaults."""
    s = requests.Session()
    s.headers.update({
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return s


def fetch(
    session: requests.Session,
    url: str,
    max_retries: int = 4,
    timeout: int = 60,
) -> Optional[requests.Response]:
    """
    GET `url` with retries on transient errors.

    Returns the Response on 200, None on 404 (permanent miss), and None
    after all retries are exhausted for other errors. Never raises.
    """
    last_err: Optional[str] = None
    for attempt in range(max_retries):
        try:
            r = session.get(url, timeout=timeout, allow_redirects=True)
            if r.status_code == 200:
                return r
            if r.status_code == 404:
                log.debug("404 %s", url)
                return None
            last_err = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last_err = str(e)

        sleep_s = 2 ** attempt
        log.warning("fetch attempt %d failed (%s) for %s — retrying in %ds",
                    attempt + 1, last_err, url, sleep_s)
        time.sleep(sleep_s)

    log.error("giving up on %s after %d attempts (last: %s)",
              url, max_retries, last_err)
    return None
