"""Companies House accounts document parser.

Downloads annual accounts filings from the CH Document API and extracts
financial data from iXBRL (machine-readable) documents. Falls back to
PDF + LLM extraction for paper-filed accounts.
"""

import json
import logging
import re
import time
from datetime import date
from io import StringIO

import httpx

from sic_scanner import config


class _CHDataProtocol:
    """Type stub for objects passed to AccountsParser methods.

    Any object with these attributes works (duck typing).
    """
    raw_filing_history_response: dict | None
    registered_name: str | None
    company_number: str | None
    revenue: int | None


# Alias for backward compatibility with type hints in method signatures
CompaniesHouseData = _CHDataProtocol

logger = logging.getLogger(__name__)

# ---------- XBRL concept mappings ----------

# Map our field names to lists of XBRL concept names (priority order).
# All concept names are lowercased for matching.
XBRL_FIELD_MAP: dict[str, list[str]] = {
    "revenue": [
        "turnoverrevenue", "turnover", "revenue",
    ],
    "gross_profit": [
        "grossprofitloss", "grossprofit",
    ],
    "operating_profit": [
        "operatingprofitloss", "operatingprofit",
    ],
    "net_profit": [
        "profitlossforperiod", "profitlossforfinancialyear",
        "profitlossonordinaryactivitiesbeforetax",
        "profitloss",
    ],
    "total_assets": [
        "totalassets",
    ],
    "net_assets": [
        "netassetsliabilities", "netassets", "shareholderfunds",
        "equity",
        "netcurrentassetsliabilities",
    ],
    "cash": [
        "cashbankonhand", "cashbankinhand", "cashandcashequivalents",
    ],
    "total_debt": [
        "creditorsamountsfailingdueaftermorethanoneyear",
        "creditorsamountsfallingdueaftermorethanoneyear",
        "bankloansoverdrafts",
    ],
    "debtors": [
        "debtors",
        "debtorsduewithinoneyear",
        "tradedebtors",
        "tradeanotherreceivables",
        "tradeandotherreceivablescurrent",
    ],
    "creditors": [
        "creditorsduewithinoneyear",
        "creditorsfallingduewithinoneyear",
        "creditorsamountsfallingduewithinoneyear",
        "tradeandotherpayablescurrent",
        "tradecreditors",
        "creditors",  # FRS taxonomy: unsegmented = current creditors
    ],
    "employee_count": [
        "averagenumberemployeesduringperiod",
        "entityaveragenumberofemployeesduringtheperiod",
        "employeenumbers",
        "averagenumberofemployees",
    ],
}

# Concepts that can be summed to get total_assets if not directly available
TOTAL_ASSETS_COMPONENTS = ["fixedassets", "currentassets"]
# Some filings use different names for fixed assets
FIXED_ASSETS_ALIASES = ["fixedassets", "noncurrentassets", "tangibleassets", "propertyplantequipment"]

# Fields where we need to match on segment dimension values (not skip them).
# Maps our field name to {concept: [allowed_segment_values]}.
# Segment values are lowercased for matching.
SEGMENT_FIELD_MAP: dict[str, dict[str, list[str]]] = {
    "creditors": {
        # UK-GAAP taxonomy uses core:WithinOneYear dimension
        "creditors": [
            "core:withinoneyear",
            "frs-core:currentfinancialinstruments",
        ],
        "creditorsfallingduewithinoneyear": [],
        "creditorsduewithinoneyear": [],
        "creditorsamountsfallingduewithinoneyear": [],
    },
    "total_debt": {
        # UK-GAAP: core:AfterOneYear, FRS: frs-core:Non-currentFinancialInstruments
        "creditors": [
            "core:afteroneyear",
            "frs-core:non-currentfinancialinstruments",
        ],
        "creditorsfallingdueaftermorethanoneyear": [],
        "creditorsamountsfallingdueaftermorethanoneyear": [],
        "creditorsamountsfailingdueaftermorethanoneyear": [],
        "bankborrowings": [
            "core:afteroneyear",
            "frs-core:non-currentfinancialinstruments",
        ],
        "bankloansoverdrafts": [
            "core:afteroneyear",
            "frs-core:non-currentfinancialinstruments",
        ],
    },
}

# Dormant filing descriptions to skip
_DORMANT_PATTERNS = re.compile(
    r"dormant|no trading|non-trading",
    re.IGNORECASE,
)

# CH Document API base URL
DOCUMENT_API_URL = "https://document-api.company-information.service.gov.uk"


def _normalize_concept(name: str) -> str:
    """Normalize an XBRL concept name for matching.

    Strips namespace prefixes, converts to lowercase, removes hyphens/underscores.
    e.g. 'uk-gaap:TurnoverRevenue' -> 'turnoverrevenue'
    """
    # Remove namespace prefix (e.g., "uk-gaap:", "ns5:", "uk-bus:")
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    return re.sub(r"[-_]", "", name).lower()


def _parse_date(date_str: str | None) -> date | None:
    """Parse YYYY-MM-DD date string."""
    if not date_str:
        return None
    try:
        return date.fromisoformat(date_str[:10])
    except (ValueError, TypeError):
        return None


class AccountsParser:
    """Parses UK Companies House annual accounts filings.

    For each company with CH data, finds the best accounts filing,
    downloads the iXBRL document, and extracts financial data.
    Falls back to PDF + LLM for paper-filed accounts.
    """

    def __init__(self):
        self.api_key = config.COMPANIES_HOUSE_API_KEY
        self._client: httpx.AsyncClient | None = None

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

    def find_filings(self, ch_data: CompaniesHouseData, years: int = 1) -> list[dict]:
        """Find the most recent accounts filings from stored filing history.

        Filters to type "AA" (annual accounts), skips dormant filings,
        prefers non-paper-filed (iXBRL available), returns up to `years` filings
        sorted most recent first.
        """
        raw_filings = ch_data.raw_filing_history_response
        if not raw_filings:
            return []

        items = raw_filings.get("items", [])
        if not items:
            return []

        # Filter to annual accounts (type "AA" only).
        # Exclude AA01 (change accounting reference date) and other admin forms.
        accounts_filings = []
        for item in items:
            filing_type = item.get("type", "")
            if filing_type != "AA":
                continue

            # Skip dormant filings
            desc = item.get("description", "")
            if _DORMANT_PATTERNS.search(desc):
                logger.debug(f"  Skipping dormant filing: {desc}")
                continue

            accounts_filings.append(item)

        if not accounts_filings:
            return []

        # Sort by date descending, prefer non-paper-filed within same date
        def sort_key(filing: dict):
            is_paper = filing.get("paper_filed", False)
            action_date = filing.get("action_date", "") or filing.get("date", "")
            return (action_date, not is_paper)

        accounts_filings.sort(key=sort_key, reverse=True)

        return accounts_filings[:years]

    def find_best_filing(self, ch_data: CompaniesHouseData) -> dict | None:
        """Find the most recent accounts filing. Convenience wrapper."""
        filings = self.find_filings(ch_data, years=1)
        return filings[0] if filings else None

    async def download_document(self, filing: dict) -> tuple[str | None, str | None, bytes | None]:
        """Download the accounts document via the CH Document API.

        3-step process:
        1. GET document_metadata_url → available formats + content link
        2. GET content_url with Accept header (no redirect follow) → S3 redirect
        3. GET s3_url (no auth) → document bytes

        Returns (format, content_type, document_bytes) or (None, None, None) on failure.
        Prefers iXBRL (application/xhtml+xml), falls back to PDF.
        """
        # Step 0: Get the document metadata URL from the filing's links
        links = filing.get("links", {})
        doc_metadata_path = links.get("document_metadata")
        if not doc_metadata_path:
            logger.debug("  No document_metadata link in filing")
            return None, None, None

        # Build full URL - the path is relative to the document API
        if doc_metadata_path.startswith("http"):
            metadata_url = doc_metadata_path
        else:
            metadata_url = f"{DOCUMENT_API_URL}{doc_metadata_path}"

        client = await self._get_client()

        # Step 1: Get document metadata
        try:
            resp = await client.get(metadata_url)
            if resp.status_code == 429:
                logger.warning("  Rate limited on document metadata")
                return None, None, None
            resp.raise_for_status()
            metadata = resp.json()
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            logger.warning(f"  Document metadata error: {e}")
            return None, None, None

        resources = metadata.get("resources", {})
        if not resources:
            logger.debug("  No resources in document metadata")
            return None, None, None

        # Determine which format to download (prefer iXBRL)
        preferred_formats = [
            ("application/xhtml+xml", "ixbrl"),
            ("application/pdf", "pdf"),
        ]

        content_url = None
        chosen_format = None
        chosen_content_type = None

        links = metadata.get("links", {})
        document_url = links.get("document")
        if not document_url:
            logger.debug("  No document link in metadata")
            return None, None, None

        if document_url.startswith("/"):
            document_url = f"{DOCUMENT_API_URL}{document_url}"

        for content_type, fmt in preferred_formats:
            if content_type in resources:
                content_url = document_url
                chosen_format = fmt
                chosen_content_type = content_type
                break

        if not content_url:
            logger.debug(f"  No suitable format found. Available: {list(resources.keys())}")
            return None, None, None

        # Step 2: Request document with Accept header, don't follow redirects
        try:
            resp = await client.get(
                content_url,
                headers={"Accept": chosen_content_type},
                follow_redirects=False,
            )

            if resp.status_code in (301, 302, 303, 307, 308):
                s3_url = resp.headers.get("location")
                if not s3_url:
                    logger.warning("  Redirect without Location header")
                    return None, None, None
            else:
                # Some documents return content directly
                if resp.status_code == 200:
                    return chosen_format, chosen_content_type, resp.content
                logger.warning(f"  Unexpected status {resp.status_code} from content URL")
                return None, None, None

        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            logger.warning(f"  Document content URL error: {e}")
            return None, None, None

        # Step 3: Download from S3 (no auth needed)
        try:
            async with httpx.AsyncClient(timeout=30.0) as s3_client:
                resp = await s3_client.get(s3_url)
                resp.raise_for_status()
                return chosen_format, chosen_content_type, resp.content

        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            logger.warning(f"  S3 download error: {e}")
            return None, None, None

    def parse_ixbrl(self, content: bytes) -> dict:
        """Parse an iXBRL document and extract financial data.

        Returns dict with keys matching CompaniesHouseData financial fields,
        plus metadata like accounts_year_end, prior_year_end, prior_year_revenue,
        and _raw_items for debugging.
        """
        try:
            from ixbrlparse import IXBRL
        except ImportError:
            logger.error("ixbrlparse not installed. Run: uv add ixbrlparse")
            return {}

        try:
            text = content.decode("utf-8", errors="replace")
            doc = IXBRL(StringIO(text))
        except Exception as e:
            logger.warning(f"  iXBRL parse error: {e}")
            return {}

        # Collect all numeric items, grouped by normalized concept name.
        # items_by_concept: unsegmented items (no dimension qualifiers)
        # segmented_items: items WITH segment dimensions, keyed by (concept, segment_value)
        items_by_concept: dict[str, list[dict]] = {}
        segmented_items: dict[tuple[str, str], list[dict]] = {}
        raw_items = []

        for item in doc.numeric:
            try:
                name = _normalize_concept(item.name or "")
                value = item.value
                if value is None:
                    continue

                # Convert to int (GBP amounts)
                try:
                    value = int(round(float(value)))
                except (ValueError, TypeError):
                    continue

                # Extract context info
                context = {}
                segments_list = None
                if hasattr(item, "context") and item.context:
                    ctx = item.context
                    # Get dates from context
                    if hasattr(ctx, "enddate") and ctx.enddate:
                        context["enddate"] = str(ctx.enddate)
                    if hasattr(ctx, "startdate") and ctx.startdate:
                        context["startdate"] = str(ctx.startdate)
                    if hasattr(ctx, "instant") and ctx.instant:
                        context["instant"] = str(ctx.instant)

                    # Extract segment info
                    if hasattr(ctx, "segments") and ctx.segments:
                        segments_list = ctx.segments
                    elif hasattr(ctx, "segment") and ctx.segment:
                        segments_list = ctx.segment

                entry = {
                    "name": item.name,
                    "normalized": name,
                    "value": value,
                    "context": context,
                }
                raw_items.append(entry)

                if segments_list:
                    # Store in segmented index with each segment value
                    for seg in segments_list:
                        seg_value = seg.get("value", "") if isinstance(seg, dict) else str(seg)
                        seg_key = (name, seg_value.lower())
                        if seg_key not in segmented_items:
                            segmented_items[seg_key] = []
                        segmented_items[seg_key].append(entry)
                else:
                    # Unsegmented — goes into the main index
                    if name not in items_by_concept:
                        items_by_concept[name] = []
                    items_by_concept[name].append(entry)

            except Exception as e:
                logger.debug(f"  Skipping item {getattr(item, 'name', '?')}: {e}")
                continue

        if not items_by_concept:
            logger.debug("  No numeric items found in iXBRL")
            return {"_raw_items": raw_items}

        # Determine the current and prior year-end dates
        current_year_end, prior_year_end = self._resolve_periods(items_by_concept)

        # Extract financial fields
        result = {}

        for our_field, concept_names in XBRL_FIELD_MAP.items():
            value = self._extract_value(
                items_by_concept, concept_names, current_year_end
            )
            if value is not None:
                result[our_field] = value

        # Extract segment-qualified fields (creditors within/after one year, etc.)
        for our_field, concept_segment_map in SEGMENT_FIELD_MAP.items():
            if our_field in result:
                continue  # already found from unsegmented data
            value = self._extract_segmented_value(
                segmented_items, concept_segment_map, current_year_end
            )
            if value is not None:
                result[our_field] = value

        # Special case: total_assets from components (fixed + current)
        if "total_assets" not in result:
            # Try fixed assets under various names
            fixed = None
            for alias in FIXED_ASSETS_ALIASES:
                fixed = self._extract_value(items_by_concept, [alias], current_year_end)
                if fixed is not None:
                    break
            current = self._extract_value(items_by_concept, ["currentassets"], current_year_end)
            if fixed is not None and current is not None:
                result["total_assets"] = fixed + current
            elif current is not None:
                # Some micro-entities have no fixed assets
                result["total_assets"] = current

        # Prior year revenue
        if prior_year_end:
            prior_revenue = self._extract_value(
                items_by_concept,
                XBRL_FIELD_MAP["revenue"],
                prior_year_end,
            )
            if prior_revenue is not None:
                result["prior_year_revenue"] = prior_revenue
                result["prior_year_end"] = _parse_date(prior_year_end)

        # Set year-end date
        if current_year_end:
            result["accounts_year_end"] = _parse_date(current_year_end)

        result["_raw_items"] = raw_items
        return result

    def _resolve_periods(
        self, items_by_concept: dict[str, list[dict]]
    ) -> tuple[str | None, str | None]:
        """Determine current and prior year-end dates from context dates.

        Returns (current_year_end, prior_year_end) as date strings.
        """
        enddates: set[str] = set()
        instants: set[str] = set()

        for entries in items_by_concept.values():
            for entry in entries:
                ctx = entry.get("context", {})
                if ctx.get("enddate"):
                    enddates.add(ctx["enddate"])
                if ctx.get("instant"):
                    instants.add(ctx["instant"])

        # Combine all candidate dates
        all_dates = sorted(enddates | instants, reverse=True)

        if not all_dates:
            return None, None

        # Current year-end is the most recent date
        current = all_dates[0]

        # Prior year-end is typically ~1 year before
        prior = None
        current_parsed = _parse_date(current)
        if current_parsed:
            for d in all_dates[1:]:
                d_parsed = _parse_date(d)
                if d_parsed:
                    diff = (current_parsed - d_parsed).days
                    if 300 < diff < 450:  # roughly 1 year
                        prior = d
                        break

        return current, prior

    def _extract_value(
        self,
        items_by_concept: dict[str, list[dict]],
        concept_names: list[str],
        target_date: str | None,
    ) -> int | None:
        """Extract a single value for a field, trying concept names in priority order.

        Matches on enddate or instant equal to target_date.
        If no target_date, picks the entry with the most recent date.
        """
        for concept in concept_names:
            entries = items_by_concept.get(concept, [])
            if not entries:
                continue

            if target_date:
                # Find entry matching target date
                for entry in entries:
                    ctx = entry.get("context", {})
                    if ctx.get("enddate") == target_date or ctx.get("instant") == target_date:
                        return entry["value"]
            else:
                # No target date — pick entry with most recent date
                best = None
                best_date = ""
                for entry in entries:
                    ctx = entry.get("context", {})
                    d = ctx.get("enddate") or ctx.get("instant") or ""
                    if d >= best_date:
                        best_date = d
                        best = entry
                if best:
                    return best["value"]

        return None

    def _extract_segmented_value(
        self,
        segmented_items: dict[tuple[str, str], list[dict]],
        concept_segment_map: dict[str, list[str]],
        target_date: str | None,
    ) -> int | None:
        """Extract a value from segment-qualified items.

        concept_segment_map: {concept_name: [allowed_segment_values]}
        If allowed_segment_values is empty, match any segment for that concept.
        Tries concepts in definition order (priority).
        """
        for concept, allowed_segments in concept_segment_map.items():
            if allowed_segments:
                # Look for specific segment values
                for seg_val in allowed_segments:
                    key = (concept, seg_val)
                    entries = segmented_items.get(key, [])
                    if not entries:
                        continue

                    if target_date:
                        for entry in entries:
                            ctx = entry.get("context", {})
                            if ctx.get("enddate") == target_date or ctx.get("instant") == target_date:
                                return entry["value"]
                    else:
                        best = max(
                            entries,
                            key=lambda e: e.get("context", {}).get("enddate") or e.get("context", {}).get("instant") or "",
                        )
                        return best["value"]
            else:
                # Match any segment for this concept
                for key, entries in segmented_items.items():
                    if key[0] != concept or not entries:
                        continue
                    if target_date:
                        for entry in entries:
                            ctx = entry.get("context", {})
                            if ctx.get("enddate") == target_date or ctx.get("instant") == target_date:
                                return entry["value"]
                    else:
                        best = max(
                            entries,
                            key=lambda e: e.get("context", {}).get("enddate") or e.get("context", {}).get("instant") or "",
                        )
                        return best["value"]

        return None

    def _sum_components(
        self,
        items_by_concept: dict[str, list[dict]],
        component_names: list[str],
        target_date: str | None,
    ) -> int | None:
        """Sum multiple concept values to derive a composite field."""
        total = 0
        found_any = False

        for concept in component_names:
            value = self._extract_value(items_by_concept, [concept], target_date)
            if value is not None:
                total += value
                found_any = True

        return total if found_any else None

    _EXTRACTION_PROMPT = """Extract financial data from these UK company accounts for {company_name}.

Return a JSON object with these fields (use null if not found, values in GBP as integers):
- revenue: annual turnover/revenue
- gross_profit: gross profit
- operating_profit: operating profit
- net_profit: profit/loss for the period (or before tax)
- total_assets: total assets
- net_assets: net assets / shareholder funds
- cash: cash at bank and in hand
- total_debt: long-term creditors / amounts falling due after more than one year
- debtors: debtors / trade debtors (current assets, amounts due within one year)
- creditors: creditors falling due within one year / trade creditors
- employee_count: average number of employees during the period (integer, look in notes/directors report)
- accounts_year_end: the accounting period end date (YYYY-MM-DD)
- prior_year_revenue: previous year's revenue if shown
- prior_year_end: previous year end date (YYYY-MM-DD)

IMPORTANT: Return ONLY valid JSON, no other text."""

    async def parse_pdf_with_llm(self, content: bytes, company_name: str) -> dict:
        """Extract financial data from a PDF using LLM.

        Tries text extraction first (cheapest). If the PDF is image-based
        (no extractable text), falls back to sending page images to
        gpt-5.4 vision for OCR + extraction in one step.
        """
        if not config.OPENAI_KEY:
            logger.warning("  No OPENAI_KEY configured for PDF extraction")
            return {}

        try:
            import pymupdf
        except ImportError:
            logger.error("pymupdf not installed. Run: uv add pymupdf")
            return {}

        # Extract text from PDF
        try:
            doc = pymupdf.Document(stream=content, filetype="pdf")
            text_parts = []
            page_count = len(doc)
            for page in doc:
                text_parts.append(page.get_text())
            text = "\n".join(text_parts)
        except Exception as e:
            logger.warning(f"  PDF text extraction error: {e}")
            return {}

        # If we got text, use the text-based path
        if text.strip():
            doc.close()
            if len(text) > 15000:
                text = text[:15000]

            prompt = self._EXTRACTION_PROMPT.format(company_name=company_name)
            prompt += f"\n\nAccounts text:\n{text}"
            messages = [{"role": "user", "content": prompt}]
            return await self._call_openai_extraction(messages)

        # No text — use vision: render pages as images and send to GPT
        logger.info(f"  PDF has no extractable text ({page_count} pages), using vision OCR")
        try:
            import base64

            image_contents = []
            image_contents.append({
                "type": "text",
                "text": self._EXTRACTION_PROMPT.format(company_name=company_name)
                    + "\n\nThe accounts pages are shown as images below. Read all pages carefully.",
            })

            # Render each page as PNG (cap at 15 pages to stay within token limits)
            for i, page in enumerate(doc):
                if i >= 15:
                    break
                pix = page.get_pixmap(dpi=200)
                img_bytes = pix.tobytes("png")
                b64 = base64.b64encode(img_bytes).decode("ascii")
                image_contents.append({
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/png;base64,{b64}",
                        "detail": "high",
                    },
                })

            doc.close()
            messages = [{"role": "user", "content": image_contents}]
            result = await self._call_openai_extraction(messages)
            if result:
                result["_extraction_method"] = "pdf_vision"
            return result

        except Exception as e:
            logger.warning(f"  Vision OCR error: {e}")
            doc.close()
            return {}

    async def _call_openai_extraction(self, messages: list) -> dict:
        """Send messages to OpenAI and parse the structured financial data response."""
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {config.OPENAI_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "gpt-5.4",
                        "messages": messages,
                        "response_format": {"type": "json_object"},
                        "temperature": 0,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            content_str = data["choices"][0]["message"]["content"]
            extracted = json.loads(content_str)

            # Parse fields
            result = {}
            for field in [
                "revenue", "gross_profit", "operating_profit", "net_profit",
                "total_assets", "net_assets", "cash", "total_debt",
                "debtors", "creditors", "employee_count",
                "prior_year_revenue",
            ]:
                val = extracted.get(field)
                if val is not None:
                    try:
                        result[field] = int(val)
                    except (ValueError, TypeError):
                        pass

            if extracted.get("accounts_year_end"):
                result["accounts_year_end"] = _parse_date(extracted["accounts_year_end"])
            if extracted.get("prior_year_end"):
                result["prior_year_end"] = _parse_date(extracted["prior_year_end"])
            if extracted.get("prior_year_revenue") is not None:
                result["prior_year_revenue"] = extracted["prior_year_revenue"]

            result["_extraction_method"] = "pdf_llm"
            result["_llm_model"] = "gpt-5.4"

            cost = data.get("usage", {})
            prompt_tokens = cost.get("prompt_tokens", 0)
            completion_tokens = cost.get("completion_tokens", 0)
            # gpt-5.4 pricing: $2/1M input, $8/1M output
            result["_cost_usd"] = (prompt_tokens * 2.0 + completion_tokens * 8.0) / 1_000_000

            return result

        except Exception as e:
            logger.warning(f"  LLM extraction error: {e}")
            return {}

    async def parse_accounts_multiyear(
        self, ch_data: CompaniesHouseData, years: int = 1, force: bool = False
    ) -> list[dict]:
        """Parse multiple years of accounts filings.

        Returns a list of result dicts (one per year), most recent first.
        """
        filings = self.find_filings(ch_data, years=years)
        if not filings:
            return [{
                "success": False,
                "error": "no_accounts_filing",
                "data": {},
                "duration_ms": 0,
            }]

        results = []
        for filing in filings:
            result = await self._parse_single_filing(ch_data, filing, force=force)
            results.append(result)

        return results

    async def _parse_single_filing(
        self, ch_data: CompaniesHouseData, filing: dict, force: bool = False
    ) -> dict:
        """Parse a single filing. Internal method used by both parse_accounts and multiyear."""
        start = time.monotonic()
        company_name = ch_data.registered_name or "Unknown"

        # Step 1: Download document
        fmt, content_type, doc_bytes = await self.download_document(filing)
        if not doc_bytes:
            return {
                "success": False,
                "error": "download_failed",
                "data": {},
                "filing": {
                    "date": filing.get("date"),
                    "type": filing.get("type"),
                    "description": filing.get("description"),
                },
                "duration_ms": int((time.monotonic() - start) * 1000),
            }

        # Step 2: Parse based on format
        cost_usd = 0.0

        if fmt == "ixbrl":
            extracted = self.parse_ixbrl(doc_bytes)
        elif fmt == "pdf":
            extracted = await self.parse_pdf_with_llm(doc_bytes, company_name)
            cost_usd = extracted.pop("_cost_usd", 0.0)
        else:
            extracted = {}

        # Clean up internal keys
        raw_items = extracted.pop("_raw_items", [])
        extraction_method = extracted.pop("_extraction_method", fmt)
        llm_model = extracted.pop("_llm_model", None)

        # Check if we actually got any financial data
        financial_fields = {
            k: v for k, v in extracted.items()
            if k in XBRL_FIELD_MAP and v is not None
        }

        success = len(financial_fields) > 0

        return {
            "success": success,
            "data": extracted,
            "filing": {
                "date": filing.get("date"),
                "type": filing.get("type"),
                "description": filing.get("description"),
                "paper_filed": filing.get("paper_filed", False),
            },
            "format": fmt,
            "extraction_method": extraction_method,
            "llm_model": llm_model,
            "fields_extracted": list(financial_fields.keys()),
            "error": None if success else "no_financial_data",
            "raw_items_count": len(raw_items),
            "cost_usd": cost_usd,
            "duration_ms": int((time.monotonic() - start) * 1000),
        }

    async def parse_accounts(
        self, ch_data: CompaniesHouseData, force: bool = False
    ) -> dict:
        """Full pipeline: find filing → download → parse → return results.

        Returns dict with:
        - success: bool
        - data: dict of extracted financial fields
        - filing: the selected filing metadata
        - format: 'ixbrl' or 'pdf'
        - error: error message if failed
        - raw_items: list of all parsed XBRL items (for debugging)
        - cost_usd: cost of LLM extraction (PDF only)
        - duration_ms: elapsed time
        """
        start = time.monotonic()
        company_name = ch_data.registered_name or "Unknown"

        # Skip if already has financial data (unless force)
        if not force and ch_data.revenue is not None:
            return {
                "success": False,
                "error": "already_parsed",
                "data": {},
                "duration_ms": 0,
            }

        # Find best filing
        filing = self.find_best_filing(ch_data)
        if not filing:
            return {
                "success": False,
                "error": "no_accounts_filing",
                "data": {},
                "duration_ms": int((time.monotonic() - start) * 1000),
            }

        return await self._parse_single_filing(ch_data, filing, force=force)
