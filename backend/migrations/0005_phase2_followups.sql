-- 0005_phase2_followups.sql — Phase 3, Gate 1 (Phase 2 follow-ups).
--
-- Adds ShotPlan.error_message (nullable text): a failed render's
-- reason lives on the plan object itself, so the UI can show it
-- without joining Generation / BatchJob / job_events. Additive only;
-- the runner applies it like 0001–0004 (and skips the ADD COLUMN on
-- a DB that already has the column, e.g. one built by create_all
-- from the updated models.py — re-running is a no-op).
ALTER TABLE shot_plans ADD COLUMN error_message TEXT;
