"""
Entry point for fed-scraper.

Usage:
    python main.py all
    python main.py speeches [--start YEAR] [--end YEAR] [--delay SECONDS]
    python main.py press-conferences [--delay SECONDS]
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

# Make `src/` importable when running `python main.py ...`
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from scrape_speeches import run as run_speeches  # noqa: E402
from scrape_press_conferences import run as run_press_conferences  # noqa: E402


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )


def main() -> None:
    setup_logging()

    parser = argparse.ArgumentParser(
        description="Scrape Federal Reserve speeches and FOMC press-conference transcripts."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sp_s = sub.add_parser("speeches", help="Scrape Fed speeches (2006+).")
    sp_s.add_argument("--output", default="data/speeches")
    sp_s.add_argument("--start", type=int, default=2006)
    sp_s.add_argument("--end", type=int, default=None,
                      help="Inclusive end year. Defaults to current year.")
    sp_s.add_argument("--delay", type=float, default=1.0,
                      help="Seconds to sleep between requests (default 1.0).")

    sp_p = sub.add_parser("press-conferences",
                          help="Scrape FOMC press-conference transcripts (2011+).")
    sp_p.add_argument("--output", default="data/press_conferences")
    sp_p.add_argument("--delay", type=float, default=1.5)

    sp_a = sub.add_parser("all", help="Run both scrapers.")
    sp_a.add_argument("--delay", type=float, default=1.0)

    args = parser.parse_args()

    if args.cmd == "speeches":
        run_speeches(args.output, args.start, args.end, args.delay)
    elif args.cmd == "press-conferences":
        run_press_conferences(args.output, args.delay)
    elif args.cmd == "all":
        run_speeches("data/speeches", 2006, datetime.utcnow().year, args.delay)
        run_press_conferences("data/press_conferences", max(args.delay, 1.5))


if __name__ == "__main__":
    main()
