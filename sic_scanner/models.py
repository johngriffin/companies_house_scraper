"""Database models for SIC scanner."""

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Integer,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ScanJob(Base):
    """Tracks a SIC code scanning job."""

    __tablename__ = "scan_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sic_code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending, searching, enriching, complete
    total_companies: Mapped[int | None] = mapped_column(Integer)
    companies_fetched: Mapped[int] = mapped_column(Integer, default=0)
    companies_enriched: Mapped[int] = mapped_column(Integer, default=0)
    accounts_parsed: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Company(Base):
    """A company found via SIC code search."""

    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_number: Mapped[str] = mapped_column(String(8), nullable=False, unique=True, index=True)
    sic_code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)

    # -- From search / profile --
    company_name: Mapped[str | None] = mapped_column(String)
    company_status: Mapped[str | None] = mapped_column(String(20))
    company_type: Mapped[str | None] = mapped_column(String(50))
    incorporation_date: Mapped[date | None] = mapped_column(DateTime)
    registered_address: Mapped[str | None] = mapped_column(Text)
    registered_postcode: Mapped[str | None] = mapped_column(String(10))
    sic_codes: Mapped[list | None] = mapped_column(JSON)

    # -- Enrichment status --
    profile_fetched: Mapped[bool] = mapped_column(Boolean, default=False)
    filing_fetched: Mapped[bool] = mapped_column(Boolean, default=False)
    accounts_parsed: Mapped[bool] = mapped_column(Boolean, default=False)
    accounts_parse_error: Mapped[str | None] = mapped_column(Text)

    # -- Filing metadata --
    last_accounts_date: Mapped[date | None] = mapped_column(DateTime)
    last_accounts_type: Mapped[str | None] = mapped_column(String(50))
    accounts_overdue: Mapped[bool | None] = mapped_column(Boolean)

    # -- Financials (latest year) --
    accounts_year_end: Mapped[date | None] = mapped_column(DateTime)
    revenue: Mapped[int | None] = mapped_column(Integer)
    gross_profit: Mapped[int | None] = mapped_column(Integer)
    operating_profit: Mapped[int | None] = mapped_column(Integer)
    net_profit: Mapped[int | None] = mapped_column(Integer)
    total_assets: Mapped[int | None] = mapped_column(Integer)
    net_assets: Mapped[int | None] = mapped_column(Integer)
    cash: Mapped[int | None] = mapped_column(Integer)
    total_debt: Mapped[int | None] = mapped_column(Integer)
    debtors: Mapped[int | None] = mapped_column(Integer)
    creditors: Mapped[int | None] = mapped_column(Integer)
    employee_count: Mapped[int | None] = mapped_column(Integer)

    # -- Prior year --
    prior_year_end: Mapped[date | None] = mapped_column(DateTime)
    prior_year_revenue: Mapped[int | None] = mapped_column(Integer)

    # -- Raw API responses --
    raw_profile: Mapped[dict | None] = mapped_column(JSON)
    raw_filing_history: Mapped[dict | None] = mapped_column(JSON)
    raw_accounts: Mapped[dict | None] = mapped_column(JSON)

    # -- Timestamps --
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), onupdate=func.now())
