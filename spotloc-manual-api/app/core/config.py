from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if not value:
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize PostgreSQL URLs (Supabase/Render postgres://) or fallback to separate SQLite DB."""
    if not raw_url or not raw_url.strip():
        return f"sqlite:///{(ROOT_DIR / 'spotloc_manual.db').resolve()}"

    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+psycopg" not in url and "+psycopg2" not in url:
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings:
    """Runtime configuration for SpotLoc Early Access / Manual Launch Edition."""

    def __init__(self) -> None:
        self.env: str = os.getenv("SPOTLOC_ENV", "development").strip().lower()
        self.is_production: bool = self.env == "production"

        # Strict manual mode flag (defaults true; Apify & automatic extraction are always disabled in this edition)
        self.manual_mode: bool = _parse_bool(os.getenv("SPOTLOC_MANUAL_MODE"), default=True)
        self.apify_enabled: bool = False  # Hard-disabled in Manual Launch Edition

        self.database_url: str = normalize_database_url(os.getenv("DATABASE_URL"))
        self.is_sqlite: bool = self.database_url.startswith("sqlite:")

        configured_secret = (os.getenv("SPOTLOC_SECRET_KEY") or "").strip()
        if not configured_secret:
            if self.is_production:
                raise RuntimeError(
                    "SPOTLOC_SECRET_KEY must be configured when SPOTLOC_ENV=production."
                )
            configured_secret = secrets.token_urlsafe(48)
        self.secret_key: str = configured_secret
        self.secret_key_configured: bool = bool((os.getenv("SPOTLOC_SECRET_KEY") or "").strip())

        self.access_token_ttl_seconds: int = int(os.getenv("ACCESS_TOKEN_TTL_SECONDS", "900"))
        self.refresh_token_ttl_days: int = int(os.getenv("REFRESH_TOKEN_TTL_DAYS", "30"))

        # Manual Launch Edition Free Explorer allowance = 20 Reel credits
        self.free_reel_limit: int = int(os.getenv("FREE_REEL_LIMIT", "20"))

        self.cors_origins: list[str] = _parse_csv(
            os.getenv("SPOTLOC_CORS_ORIGINS"),
            [
                "http://localhost:5173",
                "http://localhost:8081",
                "https://localhost",
                "capacitor://localhost",
                "https://spotloc-manual-api.onrender.com",
            ],
        )
        self.trust_proxy: bool = _parse_bool(os.getenv("SPOTLOC_TRUST_PROXY"), default=True)

        # Gemini Flash (manual user-supplied details ONLY)
        self.gemini_api_key: str = (os.getenv("GEMINI_API_KEY") or "").strip()
        self.gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
        self.gemini_timeout_seconds: int = int(os.getenv("GEMINI_TIMEOUT_SECONDS", "90"))
        self.gemini_max_retries: int = int(os.getenv("GEMINI_MAX_RETRIES", "2"))
        self.gemini_input_cost_per_1m_usd: float = float(os.getenv("GEMINI_INPUT_COST_PER_1M_USD", "0.075"))
        self.gemini_output_cost_per_1m_usd: float = float(os.getenv("GEMINI_OUTPUT_COST_PER_1M_USD", "0.30"))
        self.prompt_version: str = os.getenv("SPOTLOC_MANUAL_PROMPT_VERSION", "manual-2.0.0")

        # Geocoding (OpenStreetMap Nominatim)
        self.nominatim_timeout_seconds: int = int(os.getenv("NOMINATIM_TIMEOUT_SECONDS", "30"))
        self.nominatim_min_interval_seconds: float = float(
            os.getenv("NOMINATIM_MIN_INTERVAL_SECONDS", "1.1")
        )

        # SMTP
        self.smtp_host: str = (os.getenv("SPOTLOC_SMTP_HOST") or "").strip()
        self.smtp_port: int = int(os.getenv("SPOTLOC_SMTP_PORT", "587"))
        self.smtp_user: str = (os.getenv("SPOTLOC_SMTP_USER") or "").strip()
        self.smtp_password: str = os.getenv("SPOTLOC_SMTP_PASSWORD") or ""
        self.smtp_from: str = (os.getenv("SPOTLOC_SMTP_FROM") or "").strip()
        self.smtp_use_ssl: bool = _parse_bool(os.getenv("SPOTLOC_SMTP_USE_SSL"), default=False)
        self.web_url: str = (os.getenv("SPOTLOC_WEB_URL") or "").strip()

        # Admin emails bootstrap
        self.admin_emails: set[str] = {
            e.lower() for e in _parse_csv(os.getenv("SPOTLOC_ADMIN_EMAILS"), [])
        }

    def safe_summary(self) -> dict[str, Any]:
        return {
            "edition": "manual_launch",
            "env": self.env,
            "manual_mode": self.manual_mode,
            "apify_enabled": False,
            "automatic_extraction_enabled": False,
            "payments_enabled": False,
            "default_free_reel_limit": self.free_reel_limit,
            "database_dialect": "sqlite" if self.is_sqlite else "postgresql",
            "secret_key_configured": self.secret_key_configured,
            "gemini_model": self.gemini_model,
            "gemini_configured": bool(self.gemini_api_key),
            "smtp_configured": bool(self.smtp_host and self.smtp_from and self.web_url),
            "prompt_version": self.prompt_version,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
