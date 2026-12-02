"""Versioned plain-SQL migrations (Phase 1, Gate 3).

See :mod:`migrations.runner` for the runner and
``0001_baseline.sql`` for the baseline migration. The legacy
``add_*.py`` scripts in this directory are superseded one-off scripts;
only ``add_video_thumbnail.py`` was removed (Gate 3 — it imported
Alembic, which is not installed, and its column already exists in
``models.py`` and in the database). The other legacy scripts are kept
untouched; the runner only reads ``NNNN_*.sql`` files.
"""
