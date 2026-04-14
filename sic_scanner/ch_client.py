"""Companies House API client with rate limiting."""

import asyncio
import logging
import time

import httpx

from sic_scanner import config

logger = logging.getLogger(__name__)

BASE_URL = "https://api.company-information.service.gov.uk"
DOCUMENT_API_URL = "https://document-api.company-information.service.gov.uk"

# Rate limit: 600 requests per 5 minutes = 2/sec.
# We'll stay safely under at ~1.5/sec using a token bucket.
RATE_LIMIT_CALLS = 580
RATE_LIMIT_WINDOW = 300  # seconds


class RateLimiter:
    """Simple sliding-window rate limiter."""

    def __init__(self, max_calls: int = RATE_LIMIT_CALLS, window: float = RATE_LIMIT_WINDOW):
        self.max_calls = max_calls
        self.window = window
        self._timestamps: list[float] = []

    async def acquire(self):
        now = time.monotonic()
        # Prune old timestamps
        self._timestamps = [t for t in self._timestamps if now - t < self.window]
        if len(self._timestamps) >= self.max_calls:
            sleep_time = self._timestamps[0] + self.window - now + 0.1
            logger.info(f"Rate limit: sleeping {sleep_time:.1f}s")
            await asyncio.sleep(sleep_time)
        self._timestamps.append(time.monotonic())


class CHClient:
    """Async Companies House API client."""

    def __init__(self):
        self.api_key = config.COMPANIES_HOUSE_API_KEY
        self._client: httpx.AsyncClient | None = None
        self._rate_limiter = RateLimiter()
        self._request_count = 0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=30.0,
                auth=(self.api_key, ""),
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def _get(self, url: str, params: dict | None = None, auth: bool = True) -> httpx.Response:
        """Make a rate-limited GET request."""
        await self._rate_limiter.acquire()
        client = await self._get_client()
        self._request_count += 1

        for attempt in range(3):
            resp = await client.get(url, params=params)
            if resp.status_code == 429:
                wait = 30 * (attempt + 1)
                logger.warning(f"Rate limited (429), waiting {wait}s (attempt {attempt + 1}/3)")
                await asyncio.sleep(wait)
                continue
            return resp

        return resp  # Return last response even if 429

    @property
    def request_count(self) -> int:
        return self._request_count

    # --- Search ---

    async def search_by_sic(
        self,
        sic_code: str,
        *,
        company_status: str = "active",
        company_type: str | None = None,
        size: int = 50,
        start_index: int = 0,
    ) -> dict:
        """Advanced search for companies by SIC code.

        Returns {"items": [...], "total_results": N, ...}
        Max 5000 results per query. For larger sets, combine with date filters.
        """
        params = {
            "sic_codes": sic_code,
            "company_status": company_status,
            "size": min(size, 5000),
            "start_index": start_index,
        }
        if company_type:
            params["company_type"] = company_type
        resp = await self._get(
            f"{BASE_URL}/advanced-search/companies",
            params=params,
        )
        if resp.status_code != 200:
            logger.error(f"Search failed: {resp.status_code} {resp.text[:200]}")
            return {"items": [], "hits": 0}
        data = resp.json()
        # Normalize: CH uses "hits" not "total_results"
        data["total_results"] = data.get("hits", data.get("total_results", 0))
        return data

    async def get_all_companies_for_sic(self, sic_code: str, company_status: str = "active", company_type: str | None = None) -> list[dict]:
        """Paginate through ALL companies for a SIC code.

        Handles the 5000-result cap by chunking with incorporated_from/to date ranges.
        """
        # First, get total count
        result = await self.search_by_sic(sic_code, company_status=company_status, company_type=company_type, size=1)
        total = result.get("total_results", 0)
        logger.info(f"SIC {sic_code}: {total:,} total active companies (type={company_type or 'all'})")

        if total == 0:
            return []

        all_companies = []

        if total <= 5000:
            # Simple pagination
            for start in range(0, total, 50):
                result = await self.search_by_sic(
                    sic_code, company_status=company_status, company_type=company_type, size=50, start_index=start,
                )
                items = result.get("items", [])
                all_companies.extend(items)
                if not items:
                    break
                if len(all_companies) % 500 == 0 or len(all_companies) >= total:
                    logger.info(f"  Fetched {len(all_companies):,}/{total:,}")
        else:
            # Need to chunk by incorporation date to stay under 5000 per query
            # Use yearly chunks, going back from 2026
            from datetime import date

            year_ranges = []
            # Recent years individually
            for y in range(2026, 1999, -1):
                year_ranges.append((f"{y}-01-01", f"{y}-12-31"))
            # Pre-2000 as one chunk
            year_ranges.append(("1800-01-01", "1999-12-31"))

            for inc_from, inc_to in year_ranges:
                start_index = 0
                while True:
                    chunk_params = {
                            "sic_codes": sic_code,
                            "company_status": company_status,
                            "size": 50,
                            "start_index": start_index,
                            "incorporated_from": inc_from,
                            "incorporated_to": inc_to,
                    }
                    if company_type:
                        chunk_params["company_type"] = company_type
                    resp = await self._get(
                        f"{BASE_URL}/advanced-search/companies",
                        params=chunk_params,
                    )
                    if resp.status_code != 200:
                        break
                    data = resp.json()
                    items = data.get("items", [])
                    if not items:
                        break
                    all_companies.extend(items)
                    start_index += len(items)
                    chunk_total = data.get("hits", data.get("total_results", 0))
                    if start_index >= chunk_total or start_index >= 5000:
                        break

                if len(all_companies) % 1000 < 50:
                    logger.info(f"  Fetched {len(all_companies):,}/{total:,}")

        logger.info(f"SIC {sic_code}: collected {len(all_companies):,} companies")
        return all_companies

    # --- Company details ---

    async def get_profile(self, company_number: str) -> dict | None:
        """Get company profile."""
        resp = await self._get(f"{BASE_URL}/company/{company_number}")
        if resp.status_code != 200:
            return None
        return resp.json()

    async def get_filing_history(self, company_number: str, category: str = "accounts") -> dict | None:
        """Get filing history, filtered to accounts by default."""
        resp = await self._get(
            f"{BASE_URL}/company/{company_number}/filing-history",
            params={"category": category, "items_per_page": 10},
        )
        if resp.status_code != 200:
            return None
        return resp.json()
