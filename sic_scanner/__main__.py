"""CLI for SIC Scanner.

Usage:
    uv run python -m sic_scanner search 88100
    uv run python -m sic_scanner enrich 88100 [--limit 100] [--concurrency 5]
    uv run python -m sic_scanner parse-accounts 88100 [--limit 100]
    uv run python -m sic_scanner run 88100 [--limit 100]     # all phases
    uv run python -m sic_scanner stats 88100
"""

import asyncio
import logging
import sys

import typer

from sic_scanner.db import init_db
from sic_scanner.scanner import SICScanner

app = typer.Typer(help="Scan Companies House by SIC code and parse accounts.")


def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Quieten noisy libs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _run_search(sic_code: str, company_type: str | None = None):
    scanner = SICScanner(sic_code, company_type=company_type)
    try:
        await scanner.search()
    finally:
        await scanner.close()


async def _run_enrich(sic_code: str, limit: int | None, concurrency: int):
    scanner = SICScanner(sic_code)
    try:
        await scanner.enrich(limit=limit, concurrency=concurrency)
    finally:
        await scanner.close()


async def _run_parse(sic_code: str, limit: int | None):
    scanner = SICScanner(sic_code)
    try:
        await scanner.parse_accounts(limit=limit)
    finally:
        await scanner.close()


@app.command()
def search(
    sic_code: str,
    company_type: str = typer.Option(None, help="Filter by company type (e.g., 'ltd', 'llp', 'plc')"),
):
    """Phase 1: Search CH for all active companies in a SIC code."""
    _setup_logging()
    init_db()
    asyncio.run(_run_search(sic_code, company_type=company_type))


@app.command()
def enrich(
    sic_code: str,
    limit: int = typer.Option(None, help="Max companies to enrich"),
    concurrency: int = typer.Option(5, help="Concurrent API requests"),
):
    """Phase 2: Fetch profile + filing history for each company."""
    _setup_logging()
    init_db()
    asyncio.run(_run_enrich(sic_code, limit, concurrency))


@app.command("parse-accounts")
def parse_accounts(
    sic_code: str,
    limit: int = typer.Option(None, help="Max companies to parse"),
):
    """Phase 3: Download and parse accounts for each company."""
    _setup_logging()
    init_db()
    asyncio.run(_run_parse(sic_code, limit))


@app.command()
def run(
    sic_code: str,
    limit: int = typer.Option(None, help="Max companies per phase"),
    concurrency: int = typer.Option(5, help="Concurrent API requests for enrichment"),
):
    """Run all phases: search → enrich → parse accounts."""
    _setup_logging()
    init_db()

    async def run_all():
        scanner = SICScanner(sic_code)
        try:
            await scanner.search()
            await scanner.enrich(limit=limit, concurrency=concurrency)
            await scanner.parse_accounts(limit=limit)
        finally:
            await scanner.close()

    asyncio.run(run_all())


@app.command()
def stats(sic_code: str):
    """Show stats for a SIC code scan."""
    _setup_logging()
    init_db()
    scanner = SICScanner(sic_code)
    scanner.stats()


if __name__ == "__main__":
    app()
