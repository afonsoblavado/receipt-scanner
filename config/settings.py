"""
config/settings.py

Central configuration for receipt-scanner.
All values are loaded from the .env file automatically.
Every other module imports from here — nothing is hardcoded elsewhere.
"""

import logging
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Google Cloud Vision
    google_application_credentials: str

    # Database
    database_url: str

    # Environment
    env: str


# Instantiate and validate on import.
# If .env is missing or a required key is absent, get a clear error.
try:
    settings = Settings()
except Exception as e:
    logger.error(f"Failed to load settings. Check your .env file. Error: {e}")
    raise