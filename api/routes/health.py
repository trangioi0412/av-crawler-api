import threading
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from core.config import settings
from core.logging import get_logger
from services.admin_sheets import open_admin_spreadsheet

router = APIRouter(tags=["health"])
logger = get_logger(__name__)

# /health/ready is open without a key, and every real check is an OAuth
# exchange plus a Sheets read against the same per-minute quota the sync
# jobs use -- so one result is reused for this long, however often it's polled.
_READY_CACHE_SECONDS = 60.0
_ready_lock = threading.Lock()
_ready_cache: tuple[float, str | None] | None = None  # (checked_at, failure reason or None)


def _check_sheets() -> str | None:
    """Return None when ready, else the not-ready reason."""
    if not settings.google_sheets_configured:
        return "google_sheets_not_configured"
    try:
        # Same helper the /api routes use, so "ready" means their path works.
        open_admin_spreadsheet(settings.google_sheets_credentials_path, settings.google_spreadsheet_id)
    except Exception:
        logger.exception("Readiness check could not open the Google spreadsheet")
        return "google_sheets_unreachable"
    return None


@router.get("/health")
def health() -> dict:
    """Liveness: the process is up. Says nothing about Google Sheets."""
    return {"status": "ok"}


@router.get("/health/ready")
def ready() -> JSONResponse:
    """Readiness: the spreadsheet (this service's only storage) can be opened.

    503 when it can't. The reason is logged, not returned -- this route is
    open without an API key, and the error can contain local file paths.
    Cached for _READY_CACHE_SECONDS.
    """
    global _ready_cache
    with _ready_lock:
        now = time.monotonic()
        if _ready_cache is None or now - _ready_cache[0] >= _READY_CACHE_SECONDS:
            _ready_cache = (now, _check_sheets())
        reason = _ready_cache[1]
    if reason:
        return JSONResponse({"status": "not_ready", "reason": reason}, status_code=503)
    return JSONResponse({"status": "ready"})
