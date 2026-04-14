# SIC Scanner

Scan UK Companies House by SIC code. Searches for all active companies, fetches profiles and filing history, parses iXBRL annual accounts to extract financials, and retrieves officer data including director ages.

## What it does

1. **Search** — finds all active companies for a SIC code via the CH Advanced Search API
2. **Enrich** — fetches company profile + filing history for each company
3. **Parse accounts** — downloads annual accounts (iXBRL) and extracts: revenue, profit, assets, cash, debt, employee count
4. **Officers** — fetches director names and dates of birth for age analysis

All data is stored in a local SQLite database.

## Setup

```bash
# Clone and install
git clone https://github.com/johngriffin/companies_house_scraper.git
cd companies_house_scraper
pip install -e .

# Configure your API key
cp .env.example .env
# Edit .env and add your Companies House API key
```

Get a free API key from https://developer.company-information.service.gov.uk/

## Usage

```bash
# Search for all active companies in a SIC code
sic-scanner search 88100

# Filter by company type (e.g., ltd only, no LLPs)
sic-scanner search 69201 --company-type ltd

# Fetch profiles and filing history
sic-scanner enrich 88100 --concurrency 2

# Parse annual accounts (extracts financials from iXBRL)
sic-scanner parse-accounts 88100

# Run all phases in sequence
sic-scanner run 88100

# Show progress stats
sic-scanner stats 88100
```

## Output

Data is stored in `sic_scanner.db` (SQLite). Key tables:

- **companies** — company number, name, status, type, address, SIC codes, financial data, officer data
- **scan_jobs** — tracks scan progress per SIC code

### Export to CSV

```python
from sic_scanner.db import init_db, get_session
from sic_scanner.models import Company
import csv

init_db()
session = get_session()
companies = session.query(Company).filter_by(sic_code="88100").all()

with open("output.csv", "w", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(["company_number", "name", "employees", "revenue", "net_assets"])
    for c in companies:
        writer.writerow([c.company_number, c.company_name, c.employee_count, c.revenue, c.net_assets])
```

## Financial fields extracted

From iXBRL annual accounts:
- Revenue / turnover
- Gross profit
- Operating profit
- Net profit
- Total assets
- Net assets
- Cash
- Total debt
- Debtors
- Creditors
- Employee count
- Prior year revenue (for growth calculation)

Note: micro-entity and total-exemption filings (majority of small companies) do not disclose revenue. Employee count and balance sheet data are available for most filings.

## Rate limits

The Companies House API allows 600 requests per 5 minutes. The scanner handles rate limiting automatically with backoff. For large SIC codes (>5,000 companies), expect:

- **Search**: ~5 minutes for 10,000 companies
- **Enrichment**: ~3 hours for 10,000 companies (2 API calls each)
- **Accounts parsing**: ~5 hours for 10,000 companies (document downloads)

## SIC code reference

Common SIC codes:
- `62012` — Business and domestic software development
- `62020` — IT consultancy activities
- `68320` — Management of real estate on a fee or contract basis
- `69201` — Legal activities (solicitors)
- `69102` — Auditing activities
- `88100` — Social work without accommodation for elderly/disabled

Full list: https://resources.companieshouse.gov.uk/sic/

## Project structure

```
sic_scanner/
├── __init__.py
├── __main__.py          # CLI entry point (typer)
├── accounts_parser.py   # iXBRL/PDF accounts parser
├── ch_client.py         # Companies House API client with rate limiting
├── config.py            # Configuration from .env
├── db.py                # SQLite database setup
├── models.py            # SQLAlchemy models (Company, ScanJob)
├── scanner.py           # Pipeline orchestrator (search → enrich → parse)
├── pyproject.toml       # Package config
├── .env.example         # Example environment variables
└── .gitignore
```

## Requirements

- Python 3.12+
- Companies House API key (free)
- No other API keys needed (OpenAI key optional for paper-filed PDF accounts, most are iXBRL)
