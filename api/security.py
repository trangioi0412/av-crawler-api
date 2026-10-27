"""Shared-secret auth for every /api/* route.

The only intended caller is AV_Catalog's server-side proxy
(src/lib/manufacturerSync/api.ts there), which sends the key as
`X-API-Key`. Browsers never call this service directly, so there are no
user sessions here -- AV_Catalog does the per-user role checks before it
forwards a request.

Fails closed: with no API_KEY configured every /api/* request is refused,
unless ALLOW_NO_API_KEY=true (local development only). A forgotten env var
on a deployed instance must not leave sync/approve/download open.

/health and /health/ready stay open so uptime monitors work without the key.
"""
from __future__ import annotations

import secrets

from fastapi import HTTPException, Security
from fastapi.security import APIKeyHeader

from core.config import settings

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(api_key: str | None = Security(_api_key_header)) -> None:
    expected = settings.api_key
    if not expected:
        if settings.allow_no_api_key:
            return
        raise HTTPException(status_code=503, detail="API_KEY is not configured on the sync service.")
    if not api_key or not secrets.compare_digest(api_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header.")
