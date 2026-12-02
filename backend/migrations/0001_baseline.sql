-- 0001_baseline.sql — ThreadAngle baseline migration (Phase 1, Gate 3).
--
-- Generated 2026-12-02 from models.py (baseline 43e3269 + Gates 1-2) and
-- the verbatim CREATE TABLE / CREATE INDEX DDL of the Phase 0 snapshot
-- (backend/threadangle.db, SHA 1eb381c3...; PRAGMA user_version = 0).
--
-- On the Phase 0 snapshot the schema ALREADY exactly matches models.py
-- (re-verified by AST-diffing models.py against PRAGMA table_info:
-- 11 tables, 0 missing columns, 0 extra columns), so on that DB every
-- ALTER below is skipped by the runner and this file only stamps
-- user_version = 1. On a DB that genuinely lacks model columns (the
-- laptop DB state is UNVERIFIED and may be such a DB), the same file
-- adds exactly the missing columns — and nothing else.
--
-- Rules the runner enforces for this file:
--   * idempotent: CREATE TABLE / CREATE INDEX use IF NOT EXISTS; every
--     ALTER TABLE ... ADD COLUMN is checked against PRAGMA table_info
--     first and skipped when the column already exists; re-running
--     the runner after user_version = 1 applies nothing.
--   * additive only: no DROP, no data deletion, no constraint removal.
--   * ORDER MATTERS inside this file: CREATE TABLEs first, then the ADD
--     COLUMNs, then CREATE INDEXes last. An index on a column that is still
--     missing fails the whole file, so indexes must come after the ALTERs
--     that (re-)create their columns.
--   * ADD COLUMN forms are deliberately nullable even where models.py
--     says nullable=False: SQLite rejects adding a NOT NULL column
--     without a constant default. The CREATE TABLE forms below carry
--     the full constraints, so a DB built from scratch matches
--     create_all exactly. A column added to an existing table stays
--     nullable in SQL; Python-side validation still applies.
--   * PRIMARY KEY columns are NOT in the ALTER list: SQLite cannot add
--     a primary-key column to an existing table. 0001 assumes a table
--     either does not exist yet (created whole, with its PK) or already
--     has its PK. A table missing its PK is outside baseline repair
--     and the runner must fail loudly instead of guessing.

-- ── Section 1: create every model table if it does not exist ─────────
-- (verbatim DDL from the Phase 0 snapshot, i.e. what Base.metadata
-- create_all produces; only IF NOT EXISTS was added).

CREATE TABLE IF NOT EXISTS users (
	id INTEGER NOT NULL, 
	email VARCHAR, 
	password_hash VARCHAR, 
	"plan" VARCHAR, 
	usage_count INTEGER, 
	usage_reset_date DATETIME, 
	stripe_customer_id VARCHAR, 
	onboarding_completed INTEGER, 
	reset_token VARCHAR, 
	reset_token_expiry DATETIME, 
	google_id VARCHAR, 
	name VARCHAR, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	voice_profile TEXT, 
	voice_learned BOOLEAN, 
	successful_generations_count INTEGER, 
	voice_learned_at DATETIME, 
	niche_tags TEXT, 
	voice_samples_submitted BOOLEAN, 
	custom_limit INTEGER, 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ab_tests (
	id VARCHAR NOT NULL, 
	user_id INTEGER NOT NULL, 
	topic VARCHAR NOT NULL, 
	niche VARCHAR, 
	variants_json TEXT, 
	winner_variant_id VARCHAR, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS batch_jobs (
	id VARCHAR NOT NULL, 
	user_id INTEGER NOT NULL, 
	total_videos INTEGER, 
	completed_videos INTEGER, 
	failed_videos INTEGER, 
	status VARCHAR, 
	niche VARCHAR, 
	topics_json TEXT, 
	error_message TEXT, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	completed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS blog_categories (
	id INTEGER NOT NULL, 
	name VARCHAR, 
	slug VARCHAR, 
	description VARCHAR, 
	post_count INTEGER, 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS blog_posts (
	id INTEGER NOT NULL, 
	title VARCHAR, 
	slug VARCHAR, 
	excerpt TEXT, 
	content TEXT, 
	author_name VARCHAR, 
	author_avatar_initials VARCHAR, 
	category VARCHAR, 
	tags VARCHAR, 
	featured_image_url VARCHAR, 
	status VARCHAR, 
	meta_title VARCHAR, 
	meta_description VARCHAR, 
	og_image_url VARCHAR, 
	read_time_minutes INTEGER, 
	views INTEGER, 
	published_at DATETIME, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	updated_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS cms_content (
	id INTEGER NOT NULL, 
	page VARCHAR, 
	section VARCHAR, 
	content_key VARCHAR, 
	content_value TEXT, 
	content_type VARCHAR, 
	label VARCHAR, 
	updated_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS contacts (
	id INTEGER NOT NULL, 
	name VARCHAR, 
	email VARCHAR, 
	subject VARCHAR, 
	message VARCHAR, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS generations (
	id INTEGER NOT NULL, 
	user_id INTEGER, 
	input_type VARCHAR, 
	input_content VARCHAR, 
	twitter_output JSON, 
	linkedin_output JSON, 
	tiktok_output JSON, 
	hashtags JSON, 
	status VARCHAR, 
	error_message TEXT, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	twitter_content_edited TEXT, 
	linkedin_content_edited TEXT, 
	tiktok_content_edited TEXT, 
	has_edits BOOLEAN, 
	last_edited_at DATETIME, 
	reels_title TEXT, 
	reels_description TEXT, 
	reels_hashtags TEXT, 
	reels_title_edited TEXT, 
	reels_description_edited TEXT, 
	reels_hashtags_edited TEXT, 
	shorts_title TEXT, 
	shorts_description TEXT, 
	shorts_tags TEXT, 
	shorts_title_edited TEXT, 
	shorts_description_edited TEXT, 
	shorts_tags_edited TEXT, 
	hook_variations TEXT, 
	hook_variations_generated BOOLEAN, 
	scheduled_date DATE, 
	scheduled_time TIME, 
	posted BOOLEAN, 
	posted_at DATETIME, 
	scheduled_platforms TEXT, 
	auto_post_enabled BOOLEAN, 
	auto_post_platforms TEXT, 
	auto_post_time DATETIME, 
	auto_posted BOOLEAN, 
	auto_posted_at DATETIME, 
	auto_post_results TEXT, 
	video_run_id VARCHAR, 
	video_file VARCHAR, 
	video_duration_seconds INTEGER, 
	video_thumbnail VARCHAR, 
	video_scenes_json TEXT, 
	video_plan_json TEXT, 
	video_platform_meta_json TEXT, 
	seo_title VARCHAR(100), 
	seo_description TEXT, 
	seo_tags TEXT, 
	seo_hashtags TEXT, 
	thumbnail_text VARCHAR(50), 
	runway_credits_used FLOAT, 
	elevenlabs_credits_used INTEGER, 
	total_cost_usd FLOAT, 
	youtube_views INTEGER, 
	youtube_retention FLOAT, 
	youtube_ctr FLOAT, 
	batch_id VARCHAR, 
	topic VARCHAR, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS oauth_states (
	id INTEGER NOT NULL, 
	state VARCHAR NOT NULL, 
	user_id INTEGER NOT NULL, 
	platform VARCHAR NOT NULL, 
	code_verifier VARCHAR, 
	expires_at DATETIME NOT NULL, 
	created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS social_accounts (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	platform VARCHAR NOT NULL, 
	access_token TEXT NOT NULL, 
	refresh_token TEXT, 
	token_expires_at DATETIME, 
	platform_user_id VARCHAR, 
	platform_username VARCHAR, 
	platform_profile_pic VARCHAR, 
	is_active BOOLEAN, 
	connected_at DATETIME DEFAULT (CURRENT_TIMESTAMP), 
	last_used_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS subscriptions (
	id INTEGER NOT NULL, 
	user_id INTEGER, 
	stripe_subscription_id VARCHAR, 
	"plan" VARCHAR, 
	status VARCHAR, 
	current_period_end DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	UNIQUE (stripe_subscription_id)
);

-- ── Section 2: add every non-PK model column if missing ───────────────
-- (the runner skips each line whose column already exists).

-- users
ALTER TABLE "users" ADD COLUMN "email" VARCHAR;
ALTER TABLE "users" ADD COLUMN "password_hash" VARCHAR;
ALTER TABLE "users" ADD COLUMN "plan" VARCHAR;
ALTER TABLE "users" ADD COLUMN "usage_count" INTEGER;
ALTER TABLE "users" ADD COLUMN "usage_reset_date" DATETIME;
ALTER TABLE "users" ADD COLUMN "stripe_customer_id" VARCHAR;
ALTER TABLE "users" ADD COLUMN "onboarding_completed" INTEGER;
ALTER TABLE "users" ADD COLUMN "reset_token" VARCHAR;
ALTER TABLE "users" ADD COLUMN "reset_token_expiry" DATETIME;
ALTER TABLE "users" ADD COLUMN "google_id" VARCHAR;
ALTER TABLE "users" ADD COLUMN "name" VARCHAR;
ALTER TABLE "users" ADD COLUMN "created_at" DATETIME;
ALTER TABLE "users" ADD COLUMN "voice_profile" TEXT;
ALTER TABLE "users" ADD COLUMN "voice_learned" BOOLEAN;
ALTER TABLE "users" ADD COLUMN "successful_generations_count" INTEGER;
ALTER TABLE "users" ADD COLUMN "voice_learned_at" DATETIME;
ALTER TABLE "users" ADD COLUMN "niche_tags" TEXT;
ALTER TABLE "users" ADD COLUMN "voice_samples_submitted" BOOLEAN;
ALTER TABLE "users" ADD COLUMN "custom_limit" INTEGER;

-- ab_tests
ALTER TABLE "ab_tests" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "ab_tests" ADD COLUMN "topic" VARCHAR;
ALTER TABLE "ab_tests" ADD COLUMN "niche" VARCHAR;
ALTER TABLE "ab_tests" ADD COLUMN "variants_json" TEXT;
ALTER TABLE "ab_tests" ADD COLUMN "winner_variant_id" VARCHAR;
ALTER TABLE "ab_tests" ADD COLUMN "created_at" DATETIME;

-- batch_jobs
ALTER TABLE "batch_jobs" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "batch_jobs" ADD COLUMN "total_videos" INTEGER;
ALTER TABLE "batch_jobs" ADD COLUMN "completed_videos" INTEGER;
ALTER TABLE "batch_jobs" ADD COLUMN "failed_videos" INTEGER;
ALTER TABLE "batch_jobs" ADD COLUMN "status" VARCHAR;
ALTER TABLE "batch_jobs" ADD COLUMN "niche" VARCHAR;
ALTER TABLE "batch_jobs" ADD COLUMN "topics_json" TEXT;
ALTER TABLE "batch_jobs" ADD COLUMN "error_message" TEXT;
ALTER TABLE "batch_jobs" ADD COLUMN "created_at" DATETIME;
ALTER TABLE "batch_jobs" ADD COLUMN "completed_at" DATETIME;

-- blog_categories
ALTER TABLE "blog_categories" ADD COLUMN "name" VARCHAR;
ALTER TABLE "blog_categories" ADD COLUMN "slug" VARCHAR;
ALTER TABLE "blog_categories" ADD COLUMN "description" VARCHAR;
ALTER TABLE "blog_categories" ADD COLUMN "post_count" INTEGER;

-- blog_posts
ALTER TABLE "blog_posts" ADD COLUMN "title" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "slug" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "excerpt" TEXT;
ALTER TABLE "blog_posts" ADD COLUMN "content" TEXT;
ALTER TABLE "blog_posts" ADD COLUMN "author_name" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "author_avatar_initials" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "category" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "tags" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "featured_image_url" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "status" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "meta_title" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "meta_description" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "og_image_url" VARCHAR;
ALTER TABLE "blog_posts" ADD COLUMN "read_time_minutes" INTEGER;
ALTER TABLE "blog_posts" ADD COLUMN "views" INTEGER;
ALTER TABLE "blog_posts" ADD COLUMN "published_at" DATETIME;
ALTER TABLE "blog_posts" ADD COLUMN "created_at" DATETIME;
ALTER TABLE "blog_posts" ADD COLUMN "updated_at" DATETIME;

-- cms_content
ALTER TABLE "cms_content" ADD COLUMN "page" VARCHAR;
ALTER TABLE "cms_content" ADD COLUMN "section" VARCHAR;
ALTER TABLE "cms_content" ADD COLUMN "content_key" VARCHAR;
ALTER TABLE "cms_content" ADD COLUMN "content_value" TEXT;
ALTER TABLE "cms_content" ADD COLUMN "content_type" VARCHAR;
ALTER TABLE "cms_content" ADD COLUMN "label" VARCHAR;
ALTER TABLE "cms_content" ADD COLUMN "updated_at" DATETIME;

-- contacts
ALTER TABLE "contacts" ADD COLUMN "name" VARCHAR;
ALTER TABLE "contacts" ADD COLUMN "email" VARCHAR;
ALTER TABLE "contacts" ADD COLUMN "subject" VARCHAR;
ALTER TABLE "contacts" ADD COLUMN "message" VARCHAR;
ALTER TABLE "contacts" ADD COLUMN "created_at" DATETIME;

-- generations
ALTER TABLE "generations" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "generations" ADD COLUMN "input_type" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "input_content" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "twitter_output" JSON;
ALTER TABLE "generations" ADD COLUMN "linkedin_output" JSON;
ALTER TABLE "generations" ADD COLUMN "tiktok_output" JSON;
ALTER TABLE "generations" ADD COLUMN "hashtags" JSON;
ALTER TABLE "generations" ADD COLUMN "status" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "error_message" TEXT;
ALTER TABLE "generations" ADD COLUMN "created_at" DATETIME;
ALTER TABLE "generations" ADD COLUMN "twitter_content_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "linkedin_content_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "tiktok_content_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "has_edits" BOOLEAN;
ALTER TABLE "generations" ADD COLUMN "last_edited_at" DATETIME;
ALTER TABLE "generations" ADD COLUMN "reels_title" TEXT;
ALTER TABLE "generations" ADD COLUMN "reels_description" TEXT;
ALTER TABLE "generations" ADD COLUMN "reels_hashtags" TEXT;
ALTER TABLE "generations" ADD COLUMN "reels_title_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "reels_description_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "reels_hashtags_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_title" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_description" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_tags" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_title_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_description_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "shorts_tags_edited" TEXT;
ALTER TABLE "generations" ADD COLUMN "hook_variations" TEXT;
ALTER TABLE "generations" ADD COLUMN "hook_variations_generated" BOOLEAN;
ALTER TABLE "generations" ADD COLUMN "scheduled_date" DATE;
ALTER TABLE "generations" ADD COLUMN "scheduled_time" TIME;
ALTER TABLE "generations" ADD COLUMN "posted" BOOLEAN;
ALTER TABLE "generations" ADD COLUMN "posted_at" DATETIME;
ALTER TABLE "generations" ADD COLUMN "scheduled_platforms" TEXT;
ALTER TABLE "generations" ADD COLUMN "auto_post_enabled" BOOLEAN;
ALTER TABLE "generations" ADD COLUMN "auto_post_platforms" TEXT;
ALTER TABLE "generations" ADD COLUMN "auto_post_time" DATETIME;
ALTER TABLE "generations" ADD COLUMN "auto_posted" BOOLEAN;
ALTER TABLE "generations" ADD COLUMN "auto_posted_at" DATETIME;
ALTER TABLE "generations" ADD COLUMN "auto_post_results" TEXT;
ALTER TABLE "generations" ADD COLUMN "video_run_id" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "video_file" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "video_duration_seconds" INTEGER;
ALTER TABLE "generations" ADD COLUMN "video_thumbnail" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "video_scenes_json" TEXT;
ALTER TABLE "generations" ADD COLUMN "video_plan_json" TEXT;
ALTER TABLE "generations" ADD COLUMN "video_platform_meta_json" TEXT;
ALTER TABLE "generations" ADD COLUMN "seo_title" VARCHAR(100);
ALTER TABLE "generations" ADD COLUMN "seo_description" TEXT;
ALTER TABLE "generations" ADD COLUMN "seo_tags" TEXT;
ALTER TABLE "generations" ADD COLUMN "seo_hashtags" TEXT;
ALTER TABLE "generations" ADD COLUMN "thumbnail_text" VARCHAR(50);
ALTER TABLE "generations" ADD COLUMN "runway_credits_used" FLOAT;
ALTER TABLE "generations" ADD COLUMN "elevenlabs_credits_used" INTEGER;
ALTER TABLE "generations" ADD COLUMN "total_cost_usd" FLOAT;
ALTER TABLE "generations" ADD COLUMN "youtube_views" INTEGER;
ALTER TABLE "generations" ADD COLUMN "youtube_retention" FLOAT;
ALTER TABLE "generations" ADD COLUMN "youtube_ctr" FLOAT;
ALTER TABLE "generations" ADD COLUMN "batch_id" VARCHAR;
ALTER TABLE "generations" ADD COLUMN "topic" VARCHAR;

-- oauth_states
ALTER TABLE "oauth_states" ADD COLUMN "state" VARCHAR;
ALTER TABLE "oauth_states" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "oauth_states" ADD COLUMN "platform" VARCHAR;
ALTER TABLE "oauth_states" ADD COLUMN "code_verifier" VARCHAR;
ALTER TABLE "oauth_states" ADD COLUMN "expires_at" DATETIME;
ALTER TABLE "oauth_states" ADD COLUMN "created_at" DATETIME;

-- social_accounts
ALTER TABLE "social_accounts" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "social_accounts" ADD COLUMN "platform" VARCHAR;
ALTER TABLE "social_accounts" ADD COLUMN "access_token" TEXT;
ALTER TABLE "social_accounts" ADD COLUMN "refresh_token" TEXT;
ALTER TABLE "social_accounts" ADD COLUMN "token_expires_at" DATETIME;
ALTER TABLE "social_accounts" ADD COLUMN "platform_user_id" VARCHAR;
ALTER TABLE "social_accounts" ADD COLUMN "platform_username" VARCHAR;
ALTER TABLE "social_accounts" ADD COLUMN "platform_profile_pic" VARCHAR;
ALTER TABLE "social_accounts" ADD COLUMN "is_active" BOOLEAN;
ALTER TABLE "social_accounts" ADD COLUMN "connected_at" DATETIME;
ALTER TABLE "social_accounts" ADD COLUMN "last_used_at" DATETIME;

-- subscriptions
ALTER TABLE "subscriptions" ADD COLUMN "user_id" INTEGER;
ALTER TABLE "subscriptions" ADD COLUMN "stripe_subscription_id" VARCHAR;
ALTER TABLE "subscriptions" ADD COLUMN "plan" VARCHAR;
ALTER TABLE "subscriptions" ADD COLUMN "status" VARCHAR;
ALTER TABLE "subscriptions" ADD COLUMN "current_period_end" DATETIME;

-- ── Section 3: indexes (verbatim, IF NOT EXISTS) ─────────────────────
-- (last on purpose: an index on a still-missing column would fail the
-- whole file — see the ORDER note in the header.)

CREATE INDEX IF NOT EXISTS ix_ab_tests_id ON ab_tests (id);
CREATE INDEX IF NOT EXISTS ix_batch_jobs_id ON batch_jobs (id);
CREATE INDEX IF NOT EXISTS ix_blog_categories_id ON blog_categories (id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_blog_categories_slug ON blog_categories (slug);
CREATE INDEX IF NOT EXISTS ix_blog_posts_id ON blog_posts (id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_blog_posts_slug ON blog_posts (slug);
CREATE UNIQUE INDEX IF NOT EXISTS ix_cms_content_content_key ON cms_content (content_key);
CREATE INDEX IF NOT EXISTS ix_cms_content_id ON cms_content (id);
CREATE INDEX IF NOT EXISTS ix_cms_content_page ON cms_content (page);
CREATE INDEX IF NOT EXISTS ix_contacts_id ON contacts (id);
CREATE INDEX IF NOT EXISTS ix_generations_batch_id ON generations (batch_id);
CREATE INDEX IF NOT EXISTS ix_generations_id ON generations (id);
CREATE INDEX IF NOT EXISTS ix_oauth_states_id ON oauth_states (id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_oauth_states_state ON oauth_states (state);
CREATE INDEX IF NOT EXISTS ix_social_accounts_id ON social_accounts (id);
CREATE INDEX IF NOT EXISTS ix_subscriptions_id ON subscriptions (id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email);
CREATE INDEX IF NOT EXISTS ix_users_id ON users (id);

-- Total ALTER statements: 151 (11 tables, 162 model columns, 11 PKs excluded).