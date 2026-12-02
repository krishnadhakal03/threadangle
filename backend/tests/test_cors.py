"""Gate 6 — CORS behaviour (readiness §5 test_cors.py).

Local mode (localhost origins) works, the frozen-site origins behave
correctly, and no wildcard credentials leak. The tests exercise the
real app object (main.py's CORSMiddleware config) — but WITHOUT
entering the TestClient context manager, so the startup lifespan
(migrations + recovery) never runs and the live DB is never touched.

Covered by this file (not by Gate 2, which only asserted the origin
LIST in source): the live preflight responses the browser actually
sees — allow-origin echo, allow-credentials, and the rejection of
unknown origins.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so tests that import app modules set dummies.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o="
)

from fastapi.testclient import TestClient  # noqa: E402

from main import app  # noqa: E402

# NOTE: no `with TestClient(app)` anywhere in this file — entering the
# context manager would run the startup lifespan (migrations) against
# the live DB. Plain requests still pass through CORSMiddleware.
LOCAL_ORIGINS = [
    "http://localhost:5173",
    "https://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
]
FROZEN_SITE_ORIGINS = [
    "https://kriangle.com",
    "https://www.kriangle.com",
]
UNKNOWN_ORIGIN = "https://evil.example.test"


def _preflight(origin: str):
    client = TestClient(app, raise_server_exceptions=False)
    return client.options(
        "/api/health",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )


def test_localhost_origins_are_allowed():
    for origin in LOCAL_ORIGINS:
        resp = _preflight(origin)
        assert resp.headers.get("access-control-allow-origin") == origin, origin
        assert resp.headers.get("access-control-allow-credentials") == "true"


def test_frozen_site_origins_are_allowed():
    for origin in FROZEN_SITE_ORIGINS:
        resp = _preflight(origin)
        assert resp.headers.get("access-control-allow-origin") == origin, origin
        assert resp.headers.get("access-control-allow-credentials") == "true"


def test_unknown_origin_is_not_allowed():
    resp = _preflight(UNKNOWN_ORIGIN)
    # No allow-origin echo at all — the browser will block the call.
    assert "access-control-allow-origin" not in resp.headers


def test_no_wildcard_origin_with_credentials():
    """With allow_credentials=True a wildcard origin would leak
    credentials to any site — the allow-origin must always be the
    exact requesting origin, never '*'."""
    for origin in LOCAL_ORIGINS + FROZEN_SITE_ORIGINS:
        resp = _preflight(origin)
        assert resp.headers.get("access-control-allow-origin") != "*"
        assert resp.headers.get("access-control-allow-origin") == origin


def test_plain_get_with_localhost_origin_gets_allow_origin():
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"
