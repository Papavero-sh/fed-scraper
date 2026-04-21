# fed-scraper

Scrape Federal Reserve Board **speeches** (from 2006-01-18 onward) and
**FOMC press conference transcripts** (from 2011-04-27 onward).

Built for academic text-analysis work on central-bank communication.
Output is a folder of cleaned `.txt` files plus a metadata CSV, ready to
feed into a tokenizer, a topic model, or a fine-tuning pipeline.

## What you get

```
data/
├── speeches/
│   ├── html/                       # raw HTML of every speech page
│   ├── text/                       # cleaned plain text (one file per speech)
│   └── speeches_metadata.csv       # url, date, speaker, title, location, paths
└── press_conferences/
    ├── pdf/                        # raw PDF transcripts
    ├── text/                       # cleaned plain text (one file per transcript)
    └── press_conferences_metadata.csv
```

Filenames follow the Fed's own convention (`bernanke20060718a`,
`FOMCpresconf20240320`), so they sort chronologically.

## Setup

Requires Python 3.9+.

```bash
git clone <your-repo-url>
cd fed-scraper

# Create a virtual environment (recommended)
python -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

## Usage

Run everything:

```bash
python main.py all
```

Or just one part:

```bash
python main.py speeches                      # all speeches 2006 → current year
python main.py speeches --start 2020         # only from 2020
python main.py speeches --start 2024 --end 2024
python main.py press-conferences             # all press conferences 2011 → now
```

### Resume / incremental updates

Both scrapers are **resumable**. They read the metadata CSV on startup
and skip any URL that is already recorded, so re-running the command
after a new speech is published just downloads the new items.

To force a full re-scrape, delete `data/speeches/speeches_metadata.csv`
(or `press_conferences_metadata.csv`) and re-run.

### Rate limiting

There is a `--delay` flag (default ~1 second) between requests. Please
keep it polite — the Fed publishes this content for public use but you
don't want to hammer their servers.

## Why this is likely to keep working

The Fed's URL layout has changed more than once over the last 20 years.
The scraper accounts for that:

- **Speech index pages** use two different URL patterns (`2006speech.htm`
  for older years, `2021-speeches.htm` for newer ones). The scraper
  tries both.
- **Individual speech URLs** are discovered by parsing the annual index
  pages, not constructed — so if the Fed changes the per-speech URL
  format, only the link-extraction regex needs updating.
- **Press-conference PDFs** use two different casings
  (`FOMCpresconf...pdf` and `fomcpresconf...pdf`). The scraper tries
  both, and also parses the FOMC calendar / historical pages to
  discover meeting dates it might have missed.
- If a page returns 404, the scraper logs and moves on — it does **not**
  crash the whole run.

If the Fed rearranges their site enough that the scraper breaks, the
fix is usually a regex update in the two source files.

## Output columns

**`speeches_metadata.csv`**

| column     | meaning                                          |
|------------|--------------------------------------------------|
| url        | canonical URL of the speech                      |
| date       | ISO date (YYYY-MM-DD) — parsed from URL or page  |
| speaker    | surname (parsed from URL)                        |
| title      | speech title as shown on the page                |
| location   | location / venue if reported                     |
| html_path  | relative path to the saved raw HTML              |
| text_path  | relative path to the extracted plain text        |

**`press_conferences_metadata.csv`**

| column    | meaning                                        |
|-----------|------------------------------------------------|
| url       | PDF URL                                        |
| date      | ISO date of the press conference               |
| pdf_path  | relative path to the saved PDF                 |
| text_path | relative path to the extracted plain text      |

## Legal

Content on federalreserve.gov is a work of the U.S. federal government
and is in the public domain in the United States. You are free to use
it for research, but check the Fed's terms if you plan to redistribute.

## Known quirks

- Very old speeches (2006–2010) occasionally ship as a **PDF** instead
  of an HTML page. The scraper handles both; PDFs get parsed through
  pdfplumber the same way press-conference transcripts do.
- A few press conferences have had their PDFs re-uploaded with a
  different filename casing. The scraper tries both `FOMCpresconf*` and
  `fomcpresconf*`.
- Extracted text from PDFs is usable for text analysis but not
  publishing-perfect — page headers/footers may survive. Strip them in
  a notebook before analysis if needed.
