"""Application configuration loaded from environment variables."""
from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/ directory -- used to resolve relative paths (e.g. the Google
# service-account credentials file) regardless of the process's cwd.
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Google Sheets -- the only persistence layer this service has (no
    # database). Used for the product catalog (services/google_sheets.py)
    # and for the DataCrawler_New_brand / DataCrawler_System_Config / DataCrawler_Sync_logs admin sheets
    # (services/admin_sheets.py). Sync requests fail with a clear error if
    # this isn't configured; see main.py's startup warning too.
    google_sheets_credentials_file: str | None = "credentials/google-service-account.json"
    google_spreadsheet_id: str | None = None

    @property
    def google_sheets_credentials_path(self) -> Path | None:
        if not self.google_sheets_credentials_file:
            return None
        path = Path(self.google_sheets_credentials_file)
        return path if path.is_absolute() else BASE_DIR / path

    @property
    def google_sheets_configured(self) -> bool:
        return bool(self.google_spreadsheet_id and self.google_sheets_credentials_path)

    # AI-assisted generic extraction (optional -- powers "request a new
    # manufacturer" -> AI preview/approve, for manufacturers with no
    # hand-written adapter). Uses a local Ollama server so there's no
    # per-request API cost; point OLLAMA_HOST elsewhere if Ollama runs on
    # another machine.
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:9b"
    # Bearer token for a remote Ollama behind an auth-checking proxy;
    # unset for a local Ollama.
    ollama_api_key: str | None = None
    # Optional cap on products per AI-assisted sync (each costs one LLM
    # call). Unset = sync every product the adapter discovers.
    ai_max_products: int | None = None

    # Where /api/images/download writes Data/<manufacturer>/. On a host with
    # an ephemeral filesystem (e.g. Render) point this at a mounted disk.
    data_dir: Path = BASE_DIR / "Data"

    # API
    # Shared secret every /api/* caller must send as `X-API-Key` (see
    # api/security.py). Unset or empty = every /api/* request is refused,
    # unless ALLOW_NO_API_KEY=true (local development only).
    api_key: str | None = None
    allow_no_api_key: bool = False
    api_prefix: str = "/api"
    cors_origins: list[str] = ["http://localhost:3000"]

    # Crawling defaults (per-manufacturer config can override)
    default_request_delay_seconds: float = 1.0
    default_timeout_seconds: float = 15.0
    default_max_retries: int = 3
    default_user_agent: str = (
        "DataCrawlerSyncBot/1.0 (+https://github.com/; contact: jace.tran@avs-tek.vn)"
    )

    # Logging
    log_level: str = "INFO"


settings = Settings()
