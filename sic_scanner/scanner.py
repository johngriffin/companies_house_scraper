"""Core scanning pipeline: search → enrich → parse accounts."""

import asyncio
import logging
from datetime import date, datetime, timezone

from sqlalchemy import func

from sic_scanner.ch_client import CHClient
from sic_scanner.db import get_session, init_db
from sic_scanner.models import Company, ScanJob

from sic_scanner.accounts_parser import AccountsParser

logger = logging.getLogger(__name__)


class SICScanner:
    """Scans Companies House for all companies in a SIC code and parses their accounts."""

    def __init__(self, sic_code: str, company_type: str | None = None):
        self.sic_code = sic_code
        self.company_type = company_type
        self.client = CHClient()
        self.accounts_parser = AccountsParser()

    async def close(self):
        await self.client.close()
        await self.accounts_parser.close()

    # --- Phase 1: Search ---

    async def search(self):
        """Find all active companies for the SIC code and store in DB."""
        init_db()
        session = get_session()

        # Create/update scan job
        job = session.query(ScanJob).filter_by(sic_code=self.sic_code).first()
        if not job:
            job = ScanJob(sic_code=self.sic_code, status="searching")
            session.add(job)
            session.commit()
        else:
            job.status = "searching"
            session.commit()

        logger.info(f"Searching for all active companies with SIC {self.sic_code}...")
        companies = await self.client.get_all_companies_for_sic(self.sic_code, company_type=self.company_type)

        job.total_companies = len(companies)
        session.commit()

        # Upsert companies
        existing = {c.company_number for c in session.query(Company.company_number).all()}
        new_count = 0

        for item in companies:
            cn = item.get("company_number", "")
            if not cn or cn in existing:
                continue

            address = item.get("registered_office_address", {})
            address_str = ", ".join(
                filter(None, [
                    address.get("address_line_1"),
                    address.get("address_line_2"),
                    address.get("locality"),
                    address.get("region"),
                ])
            )

            inc_date = None
            if item.get("date_of_creation"):
                try:
                    inc_date = date.fromisoformat(item["date_of_creation"])
                except (ValueError, TypeError):
                    pass

            company = Company(
                company_number=cn,
                sic_code=self.sic_code,
                company_name=item.get("company_name"),
                company_status=item.get("company_status"),
                company_type=item.get("company_type"),
                incorporation_date=inc_date,
                registered_address=address_str,
                registered_postcode=address.get("postal_code"),
                sic_codes=item.get("sic_codes"),
            )
            session.add(company)
            existing.add(cn)
            new_count += 1

            if new_count % 500 == 0:
                session.commit()
                logger.info(f"  Stored {new_count:,} new companies")

        session.commit()
        job.companies_fetched = new_count
        job.status = "searched"
        session.commit()
        session.close()

        logger.info(f"Search complete: {new_count:,} new companies stored ({len(companies):,} total found)")
        logger.info(f"API requests used: {self.client.request_count}")

    # --- Phase 2: Enrich (profile + filing history) ---

    async def enrich(self, limit: int | None = None, concurrency: int = 5):
        """Fetch profile + filing history for companies that haven't been enriched yet."""
        session = get_session()

        query = session.query(Company).filter(
            Company.sic_code == self.sic_code,
            Company.profile_fetched == False,
        )
        if limit:
            query = query.limit(limit)
        companies = query.all()

        if not companies:
            logger.info("No companies pending enrichment")
            session.close()
            return

        logger.info(f"Enriching {len(companies):,} companies (concurrency={concurrency})...")

        sem = asyncio.Semaphore(concurrency)
        enriched = 0
        errors = 0

        async def enrich_one(company: Company):
            nonlocal enriched, errors
            async with sem:
                try:
                    # Get profile
                    profile = await self.client.get_profile(company.company_number)
                    if profile:
                        company.raw_profile = profile
                        company.company_name = profile.get("company_name", company.company_name)
                        company.company_status = profile.get("company_status")
                        company.company_type = profile.get("company_type")
                        company.sic_codes = profile.get("sic_codes")

                        acc = profile.get("accounts", {})
                        if acc.get("last_accounts", {}).get("made_up_to"):
                            try:
                                company.last_accounts_date = date.fromisoformat(
                                    acc["last_accounts"]["made_up_to"]
                                )
                            except (ValueError, TypeError):
                                pass
                        company.last_accounts_type = acc.get("last_accounts", {}).get("type")
                        company.accounts_overdue = acc.get("overdue", False)

                        addr = profile.get("registered_office_address", {})
                        company.registered_postcode = addr.get("postal_code")

                    # Get filing history
                    filings = await self.client.get_filing_history(company.company_number)
                    if filings:
                        company.raw_filing_history = filings

                    company.profile_fetched = True
                    company.filing_fetched = filings is not None
                    enriched += 1

                except Exception as e:
                    errors += 1
                    logger.error(f"Error enriching {company.company_number}: {e}")

        # Process in batches to allow periodic commits
        batch_size = 100
        for i in range(0, len(companies), batch_size):
            batch = companies[i : i + batch_size]
            tasks = [enrich_one(c) for c in batch]
            await asyncio.gather(*tasks)
            session.commit()
            logger.info(
                f"  Enriched {enriched:,}/{len(companies):,} "
                f"(errors: {errors}, API calls: {self.client.request_count})"
            )

        # Update job
        job = session.query(ScanJob).filter_by(sic_code=self.sic_code).first()
        if job:
            job.companies_enriched = enriched
            job.status = "enriched"
            session.commit()

        session.close()
        logger.info(f"Enrichment complete: {enriched:,} enriched, {errors} errors")

    # --- Phase 3: Parse accounts ---

    async def parse_accounts(self, limit: int | None = None):
        """Parse accounts for enriched companies using the existing AccountsParser."""
        session = get_session()

        query = session.query(Company).filter(
            Company.sic_code == self.sic_code,
            Company.filing_fetched == True,
            Company.accounts_parsed == False,
        )
        if limit:
            query = query.limit(limit)
        companies = query.all()

        if not companies:
            logger.info("No companies pending accounts parsing")
            session.close()
            return

        logger.info(f"Parsing accounts for {len(companies):,} companies...")
        parsed = 0
        skipped = 0
        errors = 0

        for i, company in enumerate(companies):
            try:
                # Build a minimal CompaniesHouseData-like object for the accounts parser
                # The parser expects .raw_filing_history_response
                ch_data = _CHDataShim(company)

                filing = self.accounts_parser.find_best_filing(ch_data)
                if not filing:
                    company.accounts_parsed = True
                    company.accounts_parse_error = "no_filing"
                    skipped += 1
                    continue

                result = await self.accounts_parser.parse_accounts(ch_data, filing)

                if result and result.get("success"):
                    data = result.get("data", {})
                    aye = data.get("accounts_year_end")
                    if isinstance(aye, str):
                        company.accounts_year_end = date.fromisoformat(aye)
                    elif isinstance(aye, date):
                        company.accounts_year_end = aye
                    else:
                        company.accounts_year_end = None
                    company.revenue = data.get("revenue")
                    company.gross_profit = data.get("gross_profit")
                    company.operating_profit = data.get("operating_profit")
                    company.net_profit = data.get("net_profit")
                    company.total_assets = data.get("total_assets")
                    company.net_assets = data.get("net_assets")
                    company.cash = data.get("cash")
                    company.total_debt = data.get("total_debt")
                    company.debtors = data.get("debtors")
                    company.creditors = data.get("creditors")
                    company.employee_count = data.get("employee_count")
                    pye = data.get("prior_year_end")
                    if isinstance(pye, str):
                        company.prior_year_end = date.fromisoformat(pye)
                    elif isinstance(pye, date):
                        company.prior_year_end = pye
                    else:
                        company.prior_year_end = None
                    company.prior_year_revenue = data.get("prior_year_revenue")
                    # Don't store raw result — it contains date objects that can't be JSON-serialized
                    company.raw_accounts = {"success": True, "format": result.get("format")}
                    parsed += 1
                else:
                    company.accounts_parse_error = result.get("error", "unknown") if result else "no_result"
                    errors += 1

                company.accounts_parsed = True

                if (i + 1) % 50 == 0:
                    session.commit()
                    logger.info(
                        f"  {i + 1}/{len(companies)}: parsed={parsed} skipped={skipped} errors={errors}"
                    )

            except Exception as e:
                company.accounts_parsed = True
                company.accounts_parse_error = str(e)[:500]
                errors += 1
                logger.error(f"Error parsing {company.company_number}: {e}")

        session.commit()

        # Update job
        job = session.query(ScanJob).filter_by(sic_code=self.sic_code).first()
        if job:
            job.accounts_parsed = parsed
            job.status = "complete"
            job.completed_at = datetime.now(timezone.utc)
            session.commit()

        session.close()
        logger.info(f"Accounts parsing complete: {parsed} parsed, {skipped} skipped, {errors} errors")

    # --- Stats ---

    def stats(self):
        """Print stats for current SIC code."""
        session = get_session()

        total = session.query(func.count(Company.id)).filter_by(sic_code=self.sic_code).scalar()
        enriched = session.query(func.count(Company.id)).filter(
            Company.sic_code == self.sic_code, Company.profile_fetched == True
        ).scalar()
        with_accounts = session.query(func.count(Company.id)).filter(
            Company.sic_code == self.sic_code, Company.accounts_parsed == True
        ).scalar()
        with_revenue = session.query(func.count(Company.id)).filter(
            Company.sic_code == self.sic_code, Company.revenue.isnot(None)
        ).scalar()
        with_employees = session.query(func.count(Company.id)).filter(
            Company.sic_code == self.sic_code, Company.employee_count.isnot(None)
        ).scalar()

        print(f"SIC {self.sic_code}")
        print(f"  Companies stored:    {total:,}")
        print(f"  Profiles fetched:    {enriched:,}")
        print(f"  Accounts parsed:     {with_accounts:,}")
        print(f"  With revenue data:   {with_revenue:,}")
        print(f"  With employee count: {with_employees:,}")

        if with_revenue:
            avg_rev = session.query(func.avg(Company.revenue)).filter(
                Company.sic_code == self.sic_code, Company.revenue.isnot(None)
            ).scalar()
            max_rev = session.query(func.max(Company.revenue)).filter(
                Company.sic_code == self.sic_code
            ).scalar()
            print(f"  Avg revenue:  £{avg_rev:,.0f}")
            print(f"  Max revenue:  £{max_rev:,.0f}")

        session.close()


class _CHDataShim:
    """Minimal shim to make Company objects compatible with AccountsParser.

    AccountsParser expects objects with raw_filing_history_response and other attributes.
    """

    def __init__(self, company: Company):
        self.raw_filing_history_response = company.raw_filing_history
        self.company_number = company.company_number
        self.registered_name = company.company_name
        self.company_name = company.company_name
