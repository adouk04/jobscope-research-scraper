"""Repair job rows saved with known scraper value bugs (Oct 2026 scrape).

Fixes, in place:
  - salary "PKR. 0 - 0 /Month" (hidden salary) -> NULL
  - job_type "Full Time///Permanent" -> "Full Time / Permanent"
  - shift values ("First Shift (Day)") stored in job_type -> moved to job_shift
  - category "Female" (the gender channel page, not an industry) -> the job's
    first real category, when it has one. "Female" stays in categories[] so
    the channel signal is not lost.

Preview by default; pass --apply to write.
"""

from __future__ import annotations

import argparse

from dotenv import load_dotenv

from storage.supabase_sync import _get_connection


FIXES = [
    (
        "zero salary -> NULL",
        r"salary ~* '^\s*PKR\.?\s*0\s*-\s*0\M'",
        "salary = NULL",
    ),
    (
        "job_type slashes",
        "job_type ~ '//'",
        r"job_type = regexp_replace(job_type, '\s*/+\s*', ' / ', 'g')",
    ),
    (
        "shift in job_type -> job_shift",
        r"job_type ~* '\mshift\M'",
        "job_shift = COALESCE(NULLIF(job_shift, ''), job_type), job_type = NULL",
    ),
    (
        "category 'Female' -> first real category",
        "category = 'Female' AND cardinality(array_remove(categories, 'Female')) > 0",
        "category = (array_remove(categories, 'Female'))[1], "
        "industry = CASE WHEN industry = 'Female' "
        "THEN (array_remove(categories, 'Female'))[1] ELSE industry END",
    ),
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Apply instead of preview")
    args = parser.parse_args()

    load_dotenv()
    conn = _get_connection()
    try:
        with conn, conn.cursor() as cur:
            for label, where, set_clause in FIXES:
                cur.execute(f"SELECT count(*) FROM jobs WHERE {where}")
                print(f"{label}: {cur.fetchone()[0]} rows")
                if args.apply:
                    cur.execute(f"UPDATE jobs SET {set_clause} WHERE {where}")
                    print(f"  updated {cur.rowcount}")
        if not args.apply:
            print("Preview only; pass --apply to write the fixes.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
