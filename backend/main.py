import os
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from database import engine, Base
from routes import auth, generate, free, contact, admin, cms, blog

# ── Stripe is quarantined from the local path (Phase 1, Gate 1) ─────────────
# The payments router imports `stripe` at module top level, so loading it
# unconditionally ties every local boot to Stripe. Instead the router is
# loaded ONLY when a real Stripe secret key is configured:
#   * no STRIPE_SECRET_KEY (or a placeholder) -> the app still boots and
#     serves everything except /api/payments. Local runs never need Stripe.
#   * STRIPE_SECRET_KEY set (live site) -> the router loads exactly as
#     before; nothing about the live code path changes.
# A missing `stripe` package is also non-fatal: the app boots without
# payments rather than crashing at import time.
def _stripe_configured():
    key = os.getenv("STRIPE_SECRET_KEY") or ""
    return bool(key) and "your-" not in key.lower()

_payments_router = None
if _stripe_configured():
    try:
        from routes import payments as _payments_router
    except ImportError:
        print("[WARN] STRIPE_SECRET_KEY is set but the `stripe` package could not be imported — /api/payments routes disabled.")
else:
    print("[INFO] STRIPE_SECRET_KEY not set — /api/payments routes disabled (local mode; see docs/LOCAL_SETUP.md).")
from routes.newsletter import router as newsletter_router
from routes.calendar import router as calendar_router
from routes.social_auth import router as social_auth_router
from routes.viral_video import router as viral_video_router
from routes.advanced_video import router as advanced_video_router
from routes.voice_gen import router as voice_gen_router
from routes.batch_generation import router as batch_router
from routes.jobs import router as jobs_router
from routes.creative import router as creative_router
from routes.analytics import router as analytics_router
from routes.ab_testing import router as ab_testing_router
from routes.gpu import router as gpu_router
from routes.costs import router as costs_router

import asyncio

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

limiter = Limiter(key_func=get_remote_address)
app = FastAPI(title="Threadangle API")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ── Startup env verification ───────────────────────────────────────────────
def verify_env_variables():
    required_vars = [
        'ANTHROPIC_API_KEY', 'STRIPE_SECRET_KEY', 'STRIPE_WEBHOOK_SECRET',
        'STRIPE_STARTER_PRICE_ID', 'STRIPE_PRO_PRICE_ID',
        'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'JWT_SECRET',
    ]
    smtp_user_present = bool(os.getenv("SMTP_USER") or os.getenv("ZOHO_EMAIL") or os.getenv("SMTP_FROM_EMAIL"))
    smtp_password_present = bool(os.getenv("SMTP_PASSWORD") or os.getenv("ZOHO_PASSWORD"))
    missing, present = [], []
    for var in required_vars:
        value = os.getenv(var)
        if not value or 'your-' in value.lower():
            missing.append(var)
        else:
            present.append(f"  [OK] {var} is set")
    if smtp_user_present:
        present.append("  [OK] SMTP user is set")
    else:
        missing.append("SMTP_USER or ZOHO_EMAIL")
    if smtp_password_present:
        present.append("  [OK] SMTP password is set")
    else:
        missing.append("SMTP_PASSWORD or ZOHO_PASSWORD")
    print("\n=== THREADANGLE ENV CHECK ===")
    for p in present:
        print(p)
    if missing:
        print(f"\n  [WARN] MISSING OR PLACEHOLDER VALUES:")
        for m in missing:
            print(f"  [!!] {m}")
    else:
        print("\n  [PASS] All environment variables present")
    print("==============================\n")

verify_env_variables()

# CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "https://localhost:5173",
        "http://localhost:5174",
        "https://localhost:5174",
        "http://localhost:5175",
        "http://localhost:3000",
        "https://kriangle.com",
        "https://www.kriangle.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include Routes
app.include_router(auth.router, prefix="/api/auth", tags=["Authentication"])
app.include_router(generate.router, prefix="/api/generate", tags=["Generation"])
if _payments_router is not None:
    app.include_router(_payments_router.router, prefix="/api/payments", tags=["Payments"])
app.include_router(free.router, prefix="/api/free", tags=["Public SEO Tools"])
app.include_router(contact.router, prefix="/api/contact", tags=["Contact"])
app.include_router(admin.router, prefix="/api/admin", tags=["Admin"])
app.include_router(cms.router, prefix="/api/cms", tags=["CMS"])
app.include_router(blog.router, prefix="/api/blog", tags=["Blog"])
app.include_router(newsletter_router, prefix="/api")
app.include_router(calendar_router, prefix="/api")
app.include_router(social_auth_router, prefix="", tags=["Social Auth"])
app.include_router(viral_video_router)
app.include_router(advanced_video_router)
app.include_router(voice_gen_router)
app.include_router(batch_router)
app.include_router(jobs_router)
app.include_router(creative_router)
app.include_router(analytics_router)
app.include_router(ab_testing_router)
app.include_router(gpu_router)
app.include_router(costs_router)

@app.get("/")
async def root():
    return {"message": "Threadangle API is running"}


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.on_event("startup")
async def run_migrations():
    """Apply versioned SQL migrations BEFORE create_all (Phase 1, Gate 3).

    Delegates to backend/migrations/runner.py, which applies the ordered
    NNNN_*.sql files from backend/migrations/ and records the applied
    version in PRAGMA user_version. The runner only ADDs columns that are
    genuinely missing (checked via PRAGMA table_info); re-running is a
    no-op. A migration error raises here and FAILS THE BOOT loudly — the
    app never starts on a half-migrated DB. This replaces the old inline
    list of 22 bare ALTERs (plus the 2 users ALTERs in startup()), which
    silently swallowed every error and had no version tracking.
    """
    from database import DATABASE_URL
    from migrations.runner import run_migrations_for_url

    run_migrations_for_url(DATABASE_URL)

ORPHANED_ERROR_MESSAGE = "Orphaned: server restarted during generation. Please re-submit."


async def recover_orphaned_jobs() -> dict:
    """Mark jobs orphaned by a restart as failed — honestly, never resumed.

    Gate 4 (Phase 1, task 1.4) extends the pre-existing recovery (which
    only flipped Generation rows in status "processing") to:
      * Generation rows in status "queued" (accepted but never started —
        the background task died with the server, so the row would
        otherwise sit "queued" forever);
      * BatchJob rows in any non-terminal state ("queued" / "processing").
    Every orphaned row becomes "failed" with the same honest error
    message — "failed", not "cancelled", because the work did not
    complete and the user did not cancel it. NOTHING auto-resumes in
    Phase 1 (resume is a later phase); the user re-submits. Partial
    results are untouched: a batch's completed videos stay "success",
    and only its un-attempted remainder is lost. Terminal rows
    (done/failed/cancelled) are never touched.

    Runs at startup, before the app serves requests, so there is no race
    with a live background task. Returns the ids it marked, by kind.
    """
    from database import AsyncSessionLocal as _Session
    from models import Generation as _Gen, BatchJob as _Batch
    from sqlalchemy import update as _update
    from datetime import datetime as _datetime
    import logging as _logging
    _log = _logging.getLogger(__name__)
    async with _Session() as _sess:
        result = await _sess.execute(
            _update(_Gen)
            .where(_Gen.status.in_(["processing", "queued"]))
            .values(status="failed", error_message=ORPHANED_ERROR_MESSAGE)
            .returning(_Gen.id)
        )
        orphan_gens = [row[0] for row in result.fetchall()]
        result = await _sess.execute(
            _update(_Batch)
            .where(_Batch.status.in_(["queued", "processing"]))
            .values(
                status="failed",
                error_message=ORPHANED_ERROR_MESSAGE,
                completed_at=_datetime.utcnow(),
            )
            .returning(_Batch.id)
        )
        orphan_batches = [row[0] for row in result.fetchall()]
        await _sess.commit()
    if orphan_gens:
        _log.warning(f"[startup] Marked {len(orphan_gens)} orphaned video(s) as failed: ids={orphan_gens}")
    if orphan_batches:
        _log.warning(f"[startup] Marked {len(orphan_batches)} orphaned batch(es) as failed: ids={orphan_batches}")
    return {"generations": orphan_gens, "batch_jobs": orphan_batches}


@app.on_event("startup")
async def startup():
    import logging as _logging
    _log = _logging.getLogger(__name__)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Recovery: mark any orphaned 'processing'/'queued' video rows and
    # non-terminal batch rows as 'failed' (see recover_orphaned_jobs).
    await recover_orphaned_jobs()

    no_spend_flags = {
        "video_generation_dry_run": os.getenv("VIDEO_GENERATION_DRY_RUN", "1"),
        "server_rendering_enabled": os.getenv("ENABLE_SERVER_VIDEO_RENDERING", "0"),
        "hybrid_motion_renderer_enabled": os.getenv("ENABLE_HYBRID_MOTION_RENDERER", "0"),
        "runway_max_scenes": os.getenv("RUNWAYML_MAX_SCENES", "unset"),
        "free_paid_providers_enabled": os.getenv("FREE_VIDEO_ALLOW_PAID_PROVIDERS", "0"),
        "allow_paid_providers": os.getenv("ALLOW_PAID_PROVIDERS", "0"),
        "allow_runwayml": os.getenv("ALLOW_RUNWAYML", "0"),
        "allow_elevenlabs": os.getenv("ALLOW_ELEVENLABS", "0"),
        "allow_openai": os.getenv("ALLOW_OPENAI", "0"),
        "allow_anthropic": os.getenv("ALLOW_ANTHROPIC", "0"),
        "allow_gemini": os.getenv("ALLOW_GEMINI", "0"),
        "silent_fallback_enabled": os.getenv("VIDEO_ALLOW_SILENT_FALLBACK", "0"),
    }
    _log.warning("[startup.no_spend] %s", " ".join(f"{key}={value}" for key, value in no_spend_flags.items()))


# ── Development-only test endpoints ───────────────────────────────────────────
# Remove or gate these before going to production.

@app.get("/api/test/generate", tags=["Dev Tests"])
def test_generate():
    """Test endpoint — remove before production"""
    if os.getenv('ENVIRONMENT') == 'production':
        raise HTTPException(status_code=404)

    from utils.ai import generate_content
    try:
        result = generate_content(
            input_text="OpenAI released GPT-5 today. It scores 90% on bar exam, beats humans at coding, costs 50% less than GPT-4. Available to all users immediately. This changes everything for developers and businesses.",
            platforms=['twitter', 'linkedin', 'tiktok'],
            tone='bold'
        )
        return {
            "status": "success",
            "platforms_generated": list(result.keys()),
            "twitter_preview": result.get('twitter', '')[:300],
            "linkedin_preview": result.get('linkedin', '')[:300],
            "tiktok_preview": result.get('tiktok', '')[:300],
            "total_chars": sum(len(v) for v in result.values())
        }
    except Exception as e:
        return {"status": "error", "detail": str(e)}


async def test_email_endpoint():
    if os.getenv("ENVIRONMENT") == "production":
        raise HTTPException(status_code=404)
    from email_service import send_welcome_email
    try:
        result = await send_welcome_email("krishna.dhakal03@gmail.com")
        return {"status": "success" if result else "failed"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@app.get("/api/test/anthropic", tags=["Dev Tests"])
async def test_anthropic_endpoint():
    if os.getenv("ENVIRONMENT") == "production":
        raise HTTPException(status_code=404)
    try:
        from anthropic import AsyncAnthropic
        client = AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        msg = await client.messages.create(
            model="claude-3-5-haiku-20241022",
            max_tokens=50,
            messages=[{"role": "user", "content": "Say 'Threadangle API working!' and nothing else."}],
        )
        return {"status": "success", "response": msg.content[0].text}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@app.get("/api/test/stripe", tags=["Dev Tests"])
async def test_stripe_endpoint():
    if os.getenv("ENVIRONMENT") == "production":
        raise HTTPException(status_code=404)
    try:
        import stripe
        stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
        products = stripe.Product.list(limit=3)
        return {"status": "success", "products": [p.name for p in products.data]}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

