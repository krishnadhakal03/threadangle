from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, JSON, Text, Boolean, Date, Time, Float, Index
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from database import Base

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    password_hash = Column(String)
    plan = Column(String, default="free") # free / starter / pro
    usage_count = Column(Integer, default=0)
    usage_reset_date = Column(DateTime)
    stripe_customer_id = Column(String, nullable=True)
    onboarding_completed = Column(Integer, default=0)
    reset_token = Column(String, nullable=True)
    reset_token_expiry = Column(DateTime, nullable=True)
    google_id = Column(String, nullable=True)
    name = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Voice learning fields
    voice_profile = Column(Text, nullable=True)          # JSON string of learned patterns
    voice_learned = Column(Boolean, default=False)
    successful_generations_count = Column(Integer, default=0)
    voice_learned_at = Column(DateTime, nullable=True)
    # Personalization fields
    niche_tags = Column(Text, nullable=True)             # JSON array of selected niches
    voice_samples_submitted = Column(Boolean, default=False)  # True if user submitted samples during onboarding
    # Admin overrides
    custom_limit = Column(Integer, nullable=True)        # Per-user generation limit override (None = use plan default)

class Generation(Base):
    __tablename__ = "generations"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    input_type = Column(String) # url / text
    input_content = Column(String)
    twitter_output = Column(JSON, nullable=True)
    linkedin_output = Column(JSON, nullable=True)
    tiktok_output = Column(JSON, nullable=True)
    hashtags = Column(JSON, nullable=True)
    status = Column(String, default="success")  # success / failed
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Edited versions (user modifications)
    twitter_content_edited = Column(Text, nullable=True)
    linkedin_content_edited = Column(Text, nullable=True)
    tiktok_content_edited = Column(Text, nullable=True)
    has_edits = Column(Boolean, default=False)
    last_edited_at = Column(DateTime, nullable=True)
    # Instagram Reels metadata
    reels_title = Column(Text, nullable=True)
    reels_description = Column(Text, nullable=True)
    reels_hashtags = Column(Text, nullable=True)
    reels_title_edited = Column(Text, nullable=True)
    reels_description_edited = Column(Text, nullable=True)
    reels_hashtags_edited = Column(Text, nullable=True)
    # YouTube Shorts metadata
    shorts_title = Column(Text, nullable=True)
    shorts_description = Column(Text, nullable=True)
    shorts_tags = Column(Text, nullable=True)
    shorts_title_edited = Column(Text, nullable=True)
    shorts_description_edited = Column(Text, nullable=True)
    shorts_tags_edited = Column(Text, nullable=True)
    # Hook variations (JSON string)
    hook_variations = Column(Text, nullable=True)
    hook_variations_generated = Column(Boolean, default=False)
    # Content scheduling fields
    scheduled_date = Column(Date, nullable=True)           # Which day to post
    scheduled_time = Column(Time, nullable=True)           # What time to post
    posted = Column(Boolean, default=False)                # Has user posted this?
    posted_at = Column(DateTime, nullable=True)            # When they marked it posted
    scheduled_platforms = Column(Text, nullable=True)      # JSON array e.g. ["twitter", "linkedin"]
    # Auto-posting fields
    auto_post_enabled = Column(Boolean, default=False)
    auto_post_platforms = Column(Text, nullable=True)      # JSON array: ["twitter", "linkedin"]
    auto_post_time = Column(DateTime, nullable=True)       # When to auto-post
    auto_posted = Column(Boolean, default=False)
    auto_posted_at = Column(DateTime, nullable=True)
    auto_post_results = Column(Text, nullable=True)        # JSON: {platform: {success, post_id, error}}
    # Video generation fields
    video_run_id = Column(String, nullable=True)
    video_file = Column(String, nullable=True)
    video_duration_seconds = Column(Integer, nullable=True)
    video_thumbnail = Column(String, nullable=True)  # Path to generated thumbnail image
    video_scenes_json = Column(Text, nullable=True)
    video_plan_json = Column(Text, nullable=True)
    video_platform_meta_json = Column(Text, nullable=True)
    # SEO metadata
    seo_title = Column(String(100), nullable=True)
    seo_description = Column(Text, nullable=True)
    seo_tags = Column(Text, nullable=True)  # JSON array
    seo_hashtags = Column(Text, nullable=True)  # JSON array
    thumbnail_text = Column(String(50), nullable=True)
    # Cost tracking
    runway_credits_used = Column(Float, default=0.0)
    elevenlabs_credits_used = Column(Integer, default=0)
    total_cost_usd = Column(Float, default=0.0)
    # Performance tracking
    youtube_views = Column(Integer, default=0)
    youtube_retention = Column(Float, default=0.0)
    youtube_ctr = Column(Float, default=0.0)
    # Batch generation metadata
    batch_id = Column(String, nullable=True, index=True)
    topic = Column(String, nullable=True)
    # Durable job progress (Phase 1, Gate 4): the single-video preview
    # worker writes its real progress here so it survives a restart and
    # GET /api/jobs/{id} (and /video/progress/{id}) can report it from the
    # DB instead of the in-memory _task_progress dict. progress_json is a
    # JSON object {"percent": int, "message": str, "step": str,
    # "updated_at": str}; current_stage is the short stage label
    # ("init" | "tts" | "stock" | "render" | "runway" | "saving" |
    # "done" | "error"). Both are NULL until the worker first reports.
    # Never fabricate a value here: NULL means "no progress reported yet".
    progress_json = Column(Text, nullable=True)
    current_stage = Column(String, nullable=True)
    # Phase 4, Gate 5 (migration 0009): the QA report for this
    # generation as JSON (backend/utils/quality_evaluator.py) —
    # technical checks T1–T8, creative checks C1–C8, export_blocked,
    # and any recorded override (overridden_by / override_reason /
    # override_at). NULL until a render writes a report; never
    # fabricated. The plan's decision stands: the report lives on the
    # Generation row, not in a second table.
    qa_report_json = Column(Text, nullable=True)

class Subscription(Base):
    __tablename__ = "subscriptions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    stripe_subscription_id = Column(String, unique=True)
    plan = Column(String)
    status = Column(String)
    current_period_end = Column(DateTime)

class Contact(Base):
    __tablename__ = "contacts"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    email = Column(String)
    subject = Column(String)
    message = Column(String)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class CMSContent(Base):
    __tablename__ = "cms_content"
    id = Column(Integer, primary_key=True, index=True)
    page = Column(String, index=True) # home, pricing, contact, global
    section = Column(String) # hero, features, etc.
    content_key = Column(String, unique=True, index=True)
    content_value = Column(Text)
    content_type = Column(String) # text, textarea, url, boolean, json
    label = Column(String)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class BlogCategory(Base):
    __tablename__ = "blog_categories"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    slug = Column(String, unique=True, index=True)
    description = Column(String)
    post_count = Column(Integer, default=0)

class BlogPost(Base):
    __tablename__ = "blog_posts"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    slug = Column(String, unique=True, index=True)
    excerpt = Column(Text)
    content = Column(Text)
    author_name = Column(String, default="Threadangle Team")
    author_avatar_initials = Column(String, default="TT")
    category = Column(String)
    tags = Column(String) # comma separated
    featured_image_url = Column(String, nullable=True)
    status = Column(String, default="draft") # draft / published
    meta_title = Column(String)
    meta_description = Column(String)
    og_image_url = Column(String, nullable=True)
    read_time_minutes = Column(Integer, default=0)
    views = Column(Integer, default=0)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class OAuthState(Base):
    """Persisted OAuth state tokens — survives backend restarts."""
    __tablename__ = "oauth_states"

    id = Column(Integer, primary_key=True, index=True)
    state = Column(String, unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    platform = Column(String, nullable=False)  # 'twitter', 'linkedin', 'instagram'
    code_verifier = Column(String, nullable=True)  # Twitter PKCE
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class SocialAccount(Base):
    __tablename__ = "social_accounts"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    
    # Which platform
    platform = Column(String, nullable=False)  # 'twitter', 'linkedin', 'instagram'
    
    # OAuth tokens (encrypted)
    access_token = Column(Text, nullable=False)  # Encrypted
    refresh_token = Column(Text, nullable=True)  # Encrypted
    token_expires_at = Column(DateTime, nullable=True)
    
    # Platform-specific user info
    platform_user_id = Column(String, nullable=True)  # Their Twitter/LinkedIn ID
    platform_username = Column(String, nullable=True)  # @username or profile name
    platform_profile_pic = Column(String, nullable=True)  # Profile picture URL
    
    # Status
    is_active = Column(Boolean, default=True)
    connected_at = Column(DateTime(timezone=True), server_default=func.now())
    last_used_at = Column(DateTime, nullable=True)


class BatchJob(Base):
    """Persistent record for multi-video batch generation."""
    __tablename__ = "batch_jobs"

    id = Column(String, primary_key=True, index=True)   # uuid
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    total_videos = Column(Integer, default=0)
    completed_videos = Column(Integer, default=0)
    failed_videos = Column(Integer, default=0)
    status = Column(String, default="queued")            # queued|processing|done|failed|cancelled
    niche = Column(String, nullable=True)
    topics_json = Column(Text, nullable=True)            # JSON list of topic strings
    error_message = Column(Text, nullable=True)
    # Idempotency key (Phase 1, Gate 4): an optional client-supplied key
    # (Idempotency-Key header on POST /api/batch/generate). A second submit
    # with the same key for the same user returns the original batch
    # instead of creating a duplicate job. NULL when the client sends no
    # key; uniqueness is enforced by ix_batch_jobs_user_idempotency
    # (migration 0002). NULLs never collide under SQLite UNIQUE semantics.
    idempotency_key = Column(String, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime, nullable=True)


class ABTest(Base):
    """A/B test variants — scripts and metadata, no auto-generation."""
    __tablename__ = "ab_tests"

    id = Column(String, primary_key=True, index=True)   # uuid
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    topic = Column(String, nullable=False)
    niche = Column(String, nullable=True)
    variants_json = Column(Text, nullable=True)          # JSON list of variant dicts
    winner_variant_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CostLedger(Base):
    """One row per (generation, provider) charge — planned estimate AND
    actual (post-call) figure side by side (Phase 1, Gate 5).

    This is the ONLY place cost is recorded: every code path that used
    to write Generation.runway_credits_used / elevenlabs_credits_used /
    total_cost_usd directly now goes through utils.cost.record_costs(),
    which upserts this row and then syncs those Generation columns as a
    rollup of the ledger. Planned is the pre-call estimate (e.g. scene
    credits_cost, script length for ElevenLabs); actual is what the
    provider really burned (client-reported Runway credits, the TTS
    provider that actually delivered the audio). Actual is NULL until
    the call has happened — a NULL actual means "not yet known", never
    "zero". A dry-run records planned = actual = 0 (nothing was spent).

    Idempotency (same mechanism as Gate 4's BatchJob key, applied to
    costs): a retried/duplicate submission re-records the SAME
    (generation_id, provider, resource) row — record_costs() upserts on
    that key and the unique index below rejects a second row — so one
    job can never produce two sets of cost records.
    """
    __tablename__ = "cost_ledger"

    id = Column(Integer, primary_key=True, index=True)
    generation_id = Column(Integer, ForeignKey("generations.id"), nullable=False)
    provider = Column(String, nullable=False)   # "runway" | "elevenlabs"
    resource = Column(String, nullable=False)   # e.g. "runway video generation (3 scenes, gen4.5)"
    planned_cost_usd = Column(Float, default=0.0)
    actual_cost_usd = Column(Float, nullable=True)
    credits_planned = Column(Float, default=0.0)
    credits_actual = Column(Float, nullable=True)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_cost_ledger_generation_provider", "generation_id", "provider"),
        Index(
            "ix_cost_ledger_generation_provider_resource",
            "generation_id", "provider", "resource",
            unique=True,
        ),
    )


class JobEvents(Base):
    """Durable per-job event log (Phase 1, Gate 5).

    One row per notable job transition (batch done/failed/cancelled,
    generation cancelled, ...). ``job_id`` is stored as text so it can
    name either a BatchJob (uuid string) or a Generation (integer id) —
    there is deliberately no foreign key, because a job is polymorphic
    (see routes/jobs.py). Writers use utils.cost.record_job_event().
    """
    __tablename__ = "job_events"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(String, nullable=False)
    stage = Column(String, nullable=False)      # e.g. "batch", "generation"
    status = Column(String, nullable=False)     # e.g. "done", "failed", "cancelled"
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_job_events_job_created", "job_id", "created_at"),
    )


class BenchmarkRun(Base):
    """One benchmark run (Phase 3, Gate 9; migration 0006).

    One row per run; the 10 runs are 3 pipelines (P1/P2/P3) x 3
    durations (30/60/90s) plus 1 repeat of the 30s local-only (P2)
    run — so there is deliberately NO unique constraint on
    (pipeline, duration_s): the repeat is a second row with the same
    pipeline and duration. ``scripts/bench/report.py`` enforces the
    10-row completeness rule; this table only stores rows.

    ``visual_score`` (1–5) is NULL until the user scores the run on
    the phone; ``manual_correction_min`` is NULL until the review
    records the hand-fix time; ``cost_usd_actual`` is the ledger
    actual, never an estimate (0.0 when the run's generation has no
    ledger rows at all, NULL when ledger rows exist but no actuals
    have been recorded yet). Wall/GPU/CPU/cloud/render times are
    measured with timestamps around each stage by
    ``scripts/bench/run_bench.py``, never estimated afterwards.
    """
    __tablename__ = "benchmark_runs"

    id = Column(Integer, primary_key=True, index=True)
    pipeline = Column(String, nullable=False)  # "P1" | "P2" | "P3"
    duration_s = Column(Integer, nullable=False)  # 30 | 60 | 90
    script_hash = Column(String, nullable=False)  # sha256 of the run's script
    wall_s = Column(Float, nullable=True)
    gpu_s = Column(Float, nullable=True)
    cpu_s = Column(Float, nullable=True)
    cloud_s = Column(Float, nullable=True)
    peak_vram_mb = Column(Integer, nullable=True)
    peak_ram_mb = Column(Integer, nullable=True)
    render_s = Column(Float, nullable=True)
    failures = Column(Integer, nullable=True)
    retries = Column(Integer, nullable=True)
    cost_usd_actual = Column(Float, nullable=True)
    manual_correction_min = Column(Float, nullable=True)
    output_mb = Column(Float, nullable=True)
    visual_score = Column(Integer, nullable=True)  # 1–5, NULL until scored
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_benchmark_runs_pipeline_duration", "pipeline", "duration_s"),
    )


class HookSet(Base):
    """One set of 5 scored hooks for a BodyTruth topic (Phase 2, Gate 1).

    Created by POST /api/creative/hooks. ``hooks_json`` is a JSON list
    of the 5 hook dicts (``type``, ``text``, ``why_it_works``,
    ``scores`` with the per-dimension breakdown + total), in archetype
    order. ``picked_hook_idx`` is NULL until the user picks (or edits
    and picks) one — the pick is recorded here and flows into the
    script planner (Gate 2).

    ``generation_id`` is the minimal Generation row created as the
    cost-ledger anchor for the one Haiku call (``record_costs()``
    needs a Generation); it is NULL for dry-run sets, which spend $0
    and write no ledger row. It is NOT the render's Generation — a
    render creates its own row later (Gate 4), and this column is
    left pointing at the hook call's anchor.
    """
    __tablename__ = "hook_sets"

    id = Column(String, primary_key=True, index=True)   # uuid
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    generation_id = Column(Integer, ForeignKey("generations.id"), nullable=True)
    topic = Column(String, nullable=False)
    hooks_json = Column(Text, nullable=False)  # JSON list of 5 scored hooks
    picked_hook_idx = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_hook_sets_user_id", "user_id"),
        Index("ix_hook_sets_generation_id", "generation_id"),
    )


class ShotPlan(Base):
    """One editable Shot Plan (Phase 2, Gate 4).

    Created by POST /api/creative/plan (the Gate 3 chain) as a draft,
    then edited scene-by-scene through the Shot Plan API / UI and
    approved before any render. ``generation_id`` is NULL until a
    render exists — the render creates its own Generation row (Gate 4)
    and points this column at it. ``hook_id`` is the HookSet the plan
    was built from (NULL when the chain ran with an explicit
    ``hook_text`` and no stored set). ``story_json`` / ``evidence_json``
    are the Gate 3 director outputs, stored so the UI can show each
    layer. ``measured_duration_s`` is NULL until a real TTS pass has
    measured the narration (Gate 6); until then only the planner's
    ``planned_duration_s`` exists.

    Decision (plan §Gate 4): TABLES, not JSON columns on Generation.
    ``Generation.video_plan_json`` / ``video_scenes_json`` stay as
    legacy snapshots; the approved plan is mirrored into them on
    render for backward compatibility.
    """
    __tablename__ = "shot_plans"

    id = Column(String, primary_key=True, index=True)   # uuid
    generation_id = Column(Integer, ForeignKey("generations.id"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    topic = Column(String, nullable=False)
    format = Column(String, nullable=False)  # config name, e.g. bodytruth-test
    status = Column(String, default="draft")  # draft|approved|rendering|done|failed
    hook_id = Column(String, ForeignKey("hook_sets.id"), nullable=True)
    story_json = Column(Text, nullable=True)     # JSON: Gate 3 story object
    evidence_json = Column(Text, nullable=True)  # JSON: Gate 3 evidence list
    planned_duration_s = Column(Float, nullable=True)
    measured_duration_s = Column(Float, nullable=True)
    # Phase 3, Gate 1 (migration 0005): a failed render's reason lives
    # on the plan object itself (nullable text) so the UI can show it
    # without joining Generation / BatchJob / job_events.
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_shot_plans_user_id", "user_id"),
        Index("ix_shot_plans_generation_id", "generation_id"),
        Index("ix_shot_plans_hook_id", "hook_id"),
    )


class ShotScene(Base):
    """One scene of a Shot Plan (Phase 2, Gate 4).

    ``asset_source`` is the Phase 2 enum plus the Phase 3 local
    tiers (``stock`` | ``local-image`` | ``local-video`` |
    ``motion-plate`` | ``runway``) — ``local-image`` lands in
    Phase 3 Gate 5, ``local-video`` in Gate 8 (the enum is extended
    once, here). ``asset_status`` starts at ``unmatched``: no
    asset has been resolved for the scene yet (the Asset Router,
    Gate 5, resolves it; until then the plan cannot be approved).
    ``fallback_reason`` records WHY a fallback was proposed; it is
    kept even after the scene is edited to a matched asset, as the
    scene's history. ``approved`` is the per-scene approval flag
    (set by the plan-level approve); ``user_edited`` is set by any
    PUT on the scene and never cleared by the server.
    """
    __tablename__ = "shot_scenes"

    id = Column(Integer, primary_key=True, index=True)
    shot_plan_id = Column(String, ForeignKey("shot_plans.id"), nullable=False)
    idx = Column(Integer, nullable=False)
    start_s = Column(Float, nullable=False)
    end_s = Column(Float, nullable=False)
    part = Column(String, nullable=False)  # hook|body|cta
    narration_text = Column(Text, nullable=False, default="")
    on_screen_text = Column(Text, nullable=True)
    visual_description = Column(Text, nullable=True)
    keywords = Column(Text, nullable=True)  # JSON list of strings
    energy = Column(String, nullable=True)
    asset_source = Column(String, nullable=True)  # stock|local-image|local-video|motion-plate|runway|user-upload
    asset_ref = Column(Text, nullable=True)  # URL/path, NULL until matched
    asset_status = Column(
        String, nullable=False, default="unmatched"
    )  # matched|unmatched|fallback-proposed|fallback-approved|upload-pending|failed
    fallback_reason = Column(Text, nullable=True)
    visual_score = Column(Integer, nullable=True)
    credits_cost = Column(Float, nullable=True, default=0.0)
    approved = Column(Boolean, default=False)
    user_edited = Column(Boolean, default=False)

    __table_args__ = (
        Index("ix_shot_scenes_shot_plan_id", "shot_plan_id"),
    )
