import os
from pathlib import Path

from dotenv import load_dotenv

# Look for .env in multiple locations (standalone or within parent project)
_package_dir = Path(__file__).resolve().parent
_project_root = _package_dir.parent

for env_path in [_package_dir / ".env", _project_root / ".env"]:
    if env_path.exists():
        load_dotenv(env_path)
        break

COMPANIES_HOUSE_API_KEY = os.getenv("COMPANIES_HOUSE_API_KEY", "")
OPENAI_KEY = os.getenv("OPENAI_KEY", "")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

DATA_DIR = _package_dir / "data"
DATA_DIR.mkdir(exist_ok=True)

DATABASE_URL = os.getenv("SIC_SCANNER_DATABASE_URL", f"sqlite:///{_package_dir / 'sic_scanner.db'}")
