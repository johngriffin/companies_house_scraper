"""Database setup for SIC scanner."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from sic_scanner import config
from sic_scanner.models import Base

engine = create_engine(config.DATABASE_URL, echo=False)
SessionLocal = sessionmaker(bind=engine)


def init_db():
    """Create all tables."""
    Base.metadata.create_all(engine)


def get_session() -> Session:
    return SessionLocal()
