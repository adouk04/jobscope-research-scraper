"""
Supabase storage layer — upserts jobs to PostgreSQL via direct connection.

On URL conflict (duplicate job):
  - increments times_seen
  - updates last_seen_at
  - appends the new category to the categories array (if not already present)
  - leaves all other job content unchanged (first scrape wins)

Category tracking:
  - Every job has a `category` column (first category it was scraped from)
  - Every job has a `categories` TEXT[] column (all categories it appeared in)
  - Use batch_update_categories() to append new categories for already-seen URLs
"""

import logging
import os
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

logger = logging.getLogger("jobscope.storage.supabase")

# All columns in the jobs table, in insertion order.
# `categories` is managed separately (derived from `category`) — not in this list.
COLUMNS = [
    "url",
    "title",
    "company",
    "company_url",
    "location",
    "category",
    "industry",
    "functional_area",
    "total_positions",
    "job_shift",
    "job_type",
    "career_level",
    "gender_preference",
    "salary",
    "experience_required",
    "education_required",
    "skills",
    "description",
    "posted_date",
    "apply_before",
    "is_verified",
    "scraped_at",
]


def _get_connection():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise EnvironmentError("DATABASE_URL not set in environment / .env")
    return psycopg2.connect(
        db_url,
        connect_timeout=int(os.environ.get("DATABASE_CONNECT_TIMEOUT", "15")),
        application_name="jobscope",
        options="-c statement_timeout=120000",
    )


def load_seen_urls(strict: bool = False) -> set:
    """
    Fetch all job URLs already in the database.
    Used at session start to build the in-memory dedup set.

    strict=True re-raises connection errors instead of silently returning an
    empty set — parallel workers use this so a paused/unreachable Supabase
    aborts the worker rather than re-scraping the whole site without dedup.
    """
    seen: set = set()
    try:
        conn = _get_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT url FROM jobs;")
                for (url,) in cur:
                    if url:
                        seen.add(url)
        conn.close()
        logger.info("Loaded %d seen URLs from Supabase", len(seen))
    except Exception as exc:
        if strict:
            raise
        logger.warning("Could not load seen URLs from Supabase (%s) — starting with empty set", exc)
    return seen


def upsert_jobs(jobs: list[dict], batch_size: int = 10) -> tuple[int, int]:
    """
    Upsert a list of job dicts to Supabase.

    - New jobs: inserted with categories = ARRAY[category]
    - Existing jobs (same URL): times_seen++, last_seen_at updated,
      category appended to categories array if not already present.

    Returns (inserted, updated) counts.
    """
    if not jobs:
        return 0, 0

    inserted = 0
    updated = 0

    col_list     = ", ".join(COLUMNS)
    # On insert: set categories = ARRAY[category] (single-element array)
    # On conflict: append the new category to the array if not already in it
    sql = f"""
        INSERT INTO jobs ({col_list}, categories, first_seen_at)
        VALUES %s
        ON CONFLICT (url) DO UPDATE
            SET times_seen   = COALESCE(jobs.times_seen, 0) + 1,
                last_seen_at = NOW(),
                categories   = CASE
                    WHEN EXCLUDED.category IS NOT NULL
                         AND EXCLUDED.category != ''
                         AND NOT (EXCLUDED.category = ANY(COALESCE(jobs.categories, ARRAY[]::text[])))
                    THEN array_append(COALESCE(jobs.categories, ARRAY[]::text[]), EXCLUDED.category)
                    ELSE COALESCE(jobs.categories, ARRAY[]::text[])
                END
        RETURNING (xmax = 0) AS was_inserted;
    """

    try:
        conn = _get_connection()
        with conn:
            with conn.cursor() as cur:
                for i in range(0, len(jobs), batch_size):
                    batch = jobs[i : i + batch_size]
                    values = [
                        (*_to_row(job), [job.get("category")])
                        if job.get("category")
                        else (*_to_row(job), [])
                        for job in batch
                    ]
                    template = (
                        "(" + ", ".join(["%s"] * len(COLUMNS))
                        + ", %s::text[], NOW())"
                    )
                    psycopg2.extras.execute_values(
                        cur, sql, values, template=template, page_size=len(values)
                    )
                    flags = cur.fetchall()
                    inserted += sum(1 for row in flags if row and row[0])
                    updated += len(flags) - sum(1 for row in flags if row and row[0])

                    logger.info(
                        "Upserted batch %d–%d (%d inserted, %d updated so far)",
                        i + 1,
                        min(i + batch_size, len(jobs)),
                        inserted,
                        updated,
                    )
        conn.close()
    except Exception as exc:
        logger.exception("Supabase upsert failed: %s", exc)
        raise

    logger.info("Upsert complete — %d inserted, %d updated", inserted, updated)
    return inserted, updated


def batch_update_categories(updates: list[tuple[str, str]]) -> None:
    """
    For a list of (url, category) pairs — jobs that were skipped because
    their URL was already in seen_urls — append the new category to each
    job's categories array in Supabase (if not already there).

    Uses a single SQL statement for the whole batch.
    """
    if not updates:
        return

    urls       = [url      for url, _   in updates]
    categories = [category for _,   category in updates]

    try:
        conn = _get_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE jobs
                    SET categories = CASE
                        WHEN NOT (u.cat = ANY(COALESCE(jobs.categories, ARRAY[]::text[])))
                        THEN array_append(COALESCE(jobs.categories, ARRAY[]::text[]), u.cat)
                        ELSE COALESCE(jobs.categories, ARRAY[]::text[])
                    END
                    FROM (
                        SELECT
                            unnest(%s::text[]) AS job_url,
                            unnest(%s::text[]) AS cat
                    ) u
                    WHERE jobs.url = u.job_url
                      AND u.cat IS NOT NULL
                      AND u.cat != ''
                """, (urls, categories))
        conn.close()
        logger.info("batch_update_categories: updated %d URLs", len(updates))
    except Exception as exc:
        logger.exception("batch_update_categories failed: %s", exc)
        raise


def _to_row(job: dict) -> tuple:
    """Convert a job dict to a tuple matching COLUMNS order."""
    scraped_at = job.get("scraped_at") or datetime.now(timezone.utc).isoformat()
    return tuple(
        job.get(col, None) if col != "scraped_at" else scraped_at
        for col in COLUMNS
    )
